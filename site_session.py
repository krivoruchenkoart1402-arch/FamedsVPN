"""Работа с Playerok через отдельную email-сессию каждого Telegram-пользователя.

Для одной пользовательской сессии используется один клиент: параллельные задачи
не должны продлевать её независимо друг от друга, refresh-cookie одноразовые.
"""
import asyncio
import inspect
import json
import logging
import time
from types import SimpleNamespace

import httpx
from PlayerokAPI import Account, EventType
from PlayerokAPI.exceptions import GraphQLError, PlayerokError, UnauthorizedError
from PlayerokAPI.transport import GraphQLTransport

log = logging.getLogger("playerok-universal.site-session")

SITE_GRAPHQL_URL = "https://playerok.com/graphql"
VIEWER_QUERY = "query Viewer { viewer { id username } }"
CHECK_EVERY = 60
DEALS_POLL_INTERVAL = 30


async def retry_connect(call, attempts=3):
    """Повторить запрос, если соединение не установилось.

    Только в этом случае запрос точно не дошёл до Playerok, поэтому повтор
    безопасен и для списаний, и для отправки сообщений.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except Exception as exc:
            if attempt == attempts or not never_sent(exc):
                raise
            log.warning("Could not connect to Playerok, retrying (%s/%s)", attempt, attempts - 1)
            await asyncio.sleep(attempt)


def never_sent(exc):
    failures = (httpx.ConnectTimeout, httpx.ConnectError)
    return isinstance(exc, failures) or isinstance(exc.__cause__, failures)


class SessionExpired(PlayerokError):
    """Сайт не признаёт сессию, и продлить её не получилось."""


def dump_cookies(acc):
    return sorted(
        (
            {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
            for c in acc.http.client.cookies.jar
            if c.domain.lstrip(".").endswith("playerok.com")
        ),
        key=lambda c: (c["name"], c["domain"], c["path"]),
    )


def _is_unauthenticated(exc):
    if isinstance(exc, UnauthorizedError):
        return True
    return isinstance(exc, GraphQLError) and "UNAUTHENTICATED" in str(getattr(exc, "errors", exc))


class SiteGraphQL(GraphQLTransport):
    def __init__(self, account):
        super().__init__(account.http, url=SITE_GRAPHQL_URL)
        self._account = account
        self._lock = asyncio.Lock()
        self._checked_at = 0.0
        self._generation = 0
        self._dead = False

    async def _raw(self, query, variables=None, **kwargs):
        # Вход по cookie: ключа и заголовка Authorization у этой сессии нет.
        kwargs["auth"] = False
        send = super().execute
        return await retry_connect(lambda: send(query, variables, **kwargs))

    async def viewer(self):
        data = await self._raw(VIEWER_QUERY, operation_name="Viewer")
        viewer = data.get("viewer")
        return viewer if viewer and viewer.get("id") else None

    async def _renew(self, seen_generation):
        """Продлить сессию. Если её уже продлила соседняя задача, ничего не делать."""
        if seen_generation != self._generation:
            return True
        http = self._account.http
        try:
            # None: refresh-cookie отвергнута. Сетевые сбои уходят исключением выше.
            renewed = await retry_connect(self._account.auth_service.refresh)
        finally:
            # Библиотека иначе начала бы слать access как Bearer, сайт так не делает.
            http._token = http._access = None
        if not renewed:
            self._dead = True
            return False
        self._generation += 1
        self._account.persist()
        log.info("Email session refreshed")
        return True

    async def ensure(self, force=False):
        """Убедиться, что сайт нас узнаёт: часть запросов без входа молча отдаёт пустое."""
        if self._dead:
            raise SessionExpired("Email-сессия истекла, войди по email заново")
        async with self._lock:
            if not force and time.monotonic() - self._checked_at < CHECK_EVERY:
                return
            generation = self._generation
            try:
                viewer = await self.viewer()
            except (UnauthorizedError, GraphQLError) as exc:
                if not _is_unauthenticated(exc):
                    raise
                viewer = None
            if not viewer and await self._renew(generation):
                viewer = await self.viewer()
            if not viewer:
                await self._account.expired()
                raise SessionExpired("Email-сессия истекла, войди по email заново")
            self._checked_at = time.monotonic()
            self._account.persist()

    async def execute(self, query, variables=None, **kwargs):
        await self.ensure()
        generation = self._generation
        try:
            return await self._raw(query, variables, **kwargs)
        except (UnauthorizedError, GraphQLError) as exc:
            # Отказ во входе значит, что запрос не выполнялся: повторить безопасно.
            if not _is_unauthenticated(exc):
                raise
            async with self._lock:
                renewed = await self._renew(generation)
            if not renewed:
                await self._account.expired()
                raise SessionExpired("Email-сессия истекла, войди по email заново") from exc
            return await self._raw(query, variables, **kwargs)


class DealPoller:
    """Замена WebSocket-слушателя: опрашивает сделки и, если нужно, чаты."""

    def __init__(self, account, events=None, interval=DEALS_POLL_INTERVAL):
        self._account = account
        self._events = set(events or (EventType.NEW_DEAL, EventType.DEAL_UPDATED))
        self._interval = interval
        self._handlers = {}
        self._statuses = None

    def on(self, *event_types):
        def decorator(handler):
            for event_type in event_types:
                self._handlers.setdefault(event_type, []).append(handler)
            return handler
        return decorator

    async def _dispatch(self, event):
        for handler in self._handlers.get(event.type, []):
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception("Event handler failed: %s", event.type)

    async def poll_deals(self):
        """Один проход. Первый только запоминает, что уже есть."""
        viewer = await self._account.graphql.viewer()
        if not viewer:
            await self._account.graphql.ensure(force=True)
            viewer = await self._account.graphql.viewer()
        page = await self._account.deals.search(
            filter={"userId": viewer["id"], "direction": "OUT"}, first=30
        )
        seeding = self._statuses is None
        statuses = self._statuses or {}
        for deal in page:
            status = str(getattr(deal.status, "value", deal.status))
            previous = statuses.get(deal.id)
            statuses[deal.id] = status
            if seeding or previous == status:
                continue
            kind = EventType.NEW_DEAL if previous is None else EventType.DEAL_UPDATED
            if kind in self._events:
                await self._dispatch(SimpleNamespace(type=kind, deal=deal, raw={}))
        self._statuses = statuses

    async def _deals_loop(self):
        while True:
            try:
                await self.poll_deals()
            except SessionExpired:
                raise
            except Exception as exc:
                log.warning("Deal polling failed: %s", type(exc).__name__)
            await asyncio.sleep(self._interval)

    async def _messages_loop(self):
        async for event in self._account.polling(interval=10).events():
            if event.type == EventType.NEW_MESSAGE:
                await self._dispatch(event)

    async def run(self):
        loops = [self._deals_loop()]
        if EventType.NEW_MESSAGE in self._events:
            loops.append(self._messages_loop())
        await asyncio.gather(*loops)


class SiteAccount(Account):
    def __init__(self, persist, expired, **kwargs):
        super().__init__(**kwargs)
        self._persist = persist
        self.expired = expired
        self.graphql = SiteGraphQL(self)
        # Модули библиотеки получили старый транспорт в конструкторе.
        for name in ("games", "items", "chats", "deals", "testimonials",
                     "transactions", "steam", "misc", "payments", "notifications"):
            getattr(self, name)._graphql = self.graphql

    @property
    def authorized(self):
        return True

    def persist(self):
        self._persist(self)

    def listener(self, *, events=None, filters=None):
        return DealPoller(self, events)

    # Клиент общий: выход из `async with` в одной задаче не должен его закрывать.
    async def __aexit__(self, *_):
        return None


class SessionStore:
    def __init__(self, db, cipher, account_options=None):
        self._db = db
        self._cipher = cipher
        self._options = account_options or (lambda: {})
        self._accounts = {}
        self._saved = {}
        self.on_expired = None
        self._notified = set()

    def _connection(self):
        conn = self._db()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS email_session(
                telegram_id INTEGER PRIMARY KEY,
                encrypted_cookies BLOB NOT NULL,
                username TEXT NOT NULL,
                updated_at INTEGER NOT NULL)"""
        )
        return conn

    def exists(self, uid):
        with self._connection() as conn:
            return conn.execute(
                "SELECT 1 FROM email_session WHERE telegram_id=?", (uid,)
            ).fetchone() is not None

    def save(self, uid, cookies, username):
        blob = self._cipher().encrypt(json.dumps(cookies).encode())
        with self._connection() as conn:
            conn.execute(
                """INSERT INTO email_session VALUES(?,?,?,?)
                   ON CONFLICT(telegram_id) DO UPDATE SET
                     encrypted_cookies=excluded.encrypted_cookies,
                     username=excluded.username, updated_at=excluded.updated_at""",
                (uid, blob, username, int(time.time())),
            )
        self._accounts.pop(uid, None)
        self._saved[uid] = cookies
        self._notified.discard(uid)

    def forget(self, uid):
        with self._connection() as conn:
            conn.execute("DELETE FROM email_session WHERE telegram_id=?", (uid,))
        self._accounts.pop(uid, None)
        self._saved.pop(uid, None)

    def account(self, uid):
        if uid in self._accounts:
            return self._accounts[uid]
        with self._connection() as conn:
            row = conn.execute(
                "SELECT encrypted_cookies, username FROM email_session WHERE telegram_id=?",
                (uid,),
            ).fetchone()
        if not row:
            return None
        cookies = json.loads(self._cipher().decrypt(row[0]))
        username = row[1]

        def persist(acc):
            current = dump_cookies(acc)
            # Отключённый или заменённый клиент не должен воскрешать старую сессию.
            if self._accounts.get(uid) is not acc or current == self._saved.get(uid):
                return
            blob = self._cipher().encrypt(json.dumps(current).encode())
            with self._connection() as conn:
                conn.execute(
                    "UPDATE email_session SET encrypted_cookies=?, updated_at=? WHERE telegram_id=?",
                    (blob, int(time.time()), uid),
                )
            self._saved[uid] = current

        async def expired():
            if uid in self._notified or not self.on_expired:
                return
            self._notified.add(uid)
            await self.on_expired(uid, username)

        acc = SiteAccount(persist, expired, **self._options())
        for cookie in cookies:
            acc.http.client.cookies.set(
                cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"]
            )
        self._accounts[uid] = acc
        self._saved[uid] = cookies
        return acc
