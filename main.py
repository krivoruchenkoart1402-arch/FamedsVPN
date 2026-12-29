import asyncio, importlib.util, inspect, logging, os, sqlite3, shutil, html
from contextvars import ContextVar
from aiogram import BaseMiddleware
from collections import Counter
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken
from PlayerokAPI import Account, EventType, MessageEvent
from PlayerokAPI.exceptions import ForbiddenError
from PlayerokAPI.enums import ItemDealDirection
from PlayerokAPI.types import Page, ItemProfile
import json, uuid, hashlib, urllib.request, urllib.error
import email_login
from site_session import SessionStore
from datetime import datetime, timedelta, timezone

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("playerok-universal")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "/data/playerok_universal.sqlite3")
PLUGIN_DIR = Path(os.getenv("PLUGIN_DIR", "/data/plugins"))
PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
BUNDLED_PLUGIN_DIR = Path(__file__).parent / "plugins"
dp = Dispatcher()
CURRENT_UID = ContextVar("playerok_current_uid", default=None)

class UserContextMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        if user is None:
            nested = getattr(event, "message", None) or getattr(event, "callback_query", None)
            user = getattr(nested, "from_user", None) if nested else None
        token = CURRENT_UID.set(user.id if user else None)
        try:
            return await handler(event, data)
        finally:
            CURRENT_UID.reset(token)

dp.update.outer_middleware(UserContextMiddleware())
waiting_key = set()
plugin_modules = []
plugin_registry = {}
plugin_services = None
autoresponder_tasks = {}
user_worker_tasks = {}
# Вместо ключа: «работать через email-сессию». Сами cookie лежат в SessionStore.
EMAIL_SESSION = "email-session"

def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.execute("""CREATE TABLE IF NOT EXISTS account(
        telegram_id INTEGER PRIMARY KEY, encrypted_key BLOB NOT NULL, username TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings(
        name TEXT PRIMARY KEY, value TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS subscriptions(
        telegram_id INTEGER PRIMARY KEY,
        plan TEXT NOT NULL,
        expires_at REAL NOT NULL,
        updated_at REAL NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS trial_claims(
        telegram_id INTEGER PRIMARY KEY,
        claimed_at REAL NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS subscription_payments(
        order_id TEXT PRIMARY KEY,
        telegram_id INTEGER NOT NULL,
        plan_days INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        payment_method INTEGER NOT NULL,
        transaction_id TEXT UNIQUE,
        status TEXT NOT NULL DEFAULT 'CREATING',
        created_at REAL NOT NULL,
        paid_at REAL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS activity_events(
        event_key TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        deal_id TEXT,
        item_id TEXT,
        title TEXT,
        amount REAL,
        status TEXT,
        details TEXT,
        created_at REAL NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS listing_snapshots(
        item_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        price TEXT,
        status TEXT,
        seen_at REAL NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS email_session(
        telegram_id INTEGER PRIMARY KEY, encrypted_cookies BLOB NOT NULL,
        username TEXT NOT NULL, updated_at INTEGER NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS users(
        telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
        first_seen REAL NOT NULL, last_seen REAL NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS user_settings(
        telegram_id INTEGER NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL,
        PRIMARY KEY(telegram_id,name))""")
    c.execute("""CREATE TABLE IF NOT EXISTS user_activity_events(
        telegram_id INTEGER NOT NULL, event_key TEXT NOT NULL, kind TEXT NOT NULL,
        deal_id TEXT, item_id TEXT, title TEXT, amount REAL, status TEXT, details TEXT,
        created_at REAL NOT NULL, PRIMARY KEY(telegram_id,event_key))""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_user_activity_created ON user_activity_events(telegram_id,created_at)")
    c.execute("""CREATE TABLE IF NOT EXISTS user_listing_snapshots(
        telegram_id INTEGER NOT NULL, item_id TEXT NOT NULL, name TEXT NOT NULL,
        price TEXT, status TEXT, seen_at REAL NOT NULL, PRIMARY KEY(telegram_id,item_id))""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_events(created_at)")
    if ADMIN_ID:
        c.execute("INSERT OR IGNORE INTO user_settings(telegram_id,name,value) SELECT ?,name,value FROM settings", (ADMIN_ID,))
        c.execute("""INSERT OR IGNORE INTO user_activity_events
                     (telegram_id,event_key,kind,deal_id,item_id,title,amount,status,details,created_at)
                     SELECT ?,event_key,kind,deal_id,item_id,title,amount,status,details,created_at
                     FROM activity_events""", (ADMIN_ID,))
        c.execute("""INSERT OR IGNORE INTO user_listing_snapshots
                     (telegram_id,item_id,name,price,status,seen_at)
                     SELECT ?,item_id,name,price,status,seen_at FROM listing_snapshots""", (ADMIN_ID,))
    c.commit()
    return c

def cipher():
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY is not configured")
    return Fernet(FERNET_KEY.encode())

def is_admin(uid): return bool(ADMIN_ID and uid == ADMIN_ID)

sessions = SessionStore(db, lambda: cipher())

def open_account(key, uid=None):
    """Клиент Playerok для личного email-сеанса или API-ключа пользователя."""
    uid = uid if uid is not None else CURRENT_UID.get()
    if key == EMAIL_SESSION:
        acc = sessions.account(uid)
        if acc is None:
            raise RuntimeError("Playerok account is not connected")
        return acc
    return Account(api_key=key)

def get_key(uid):
    """Чем работать с Playerok. Email-сессия важнее сохранённого API-ключа."""
    if sessions.exists(uid):
        return EMAIL_SESSION
    with db() as c:
        row = c.execute("SELECT encrypted_key FROM account WHERE telegram_id=?", (uid,)).fetchone()
    return cipher().decrypt(row[0]).decode() if row else None

def save_key(uid, key, username):
    with db() as c:
        c.execute("""INSERT INTO account VALUES(?,?,?)
          ON CONFLICT(telegram_id) DO UPDATE SET encrypted_key=excluded.encrypted_key,
          username=excluded.username""", (uid, cipher().encrypt(key.encode()), username))
        c.commit()

def setting(name, default="0", uid=None):
    uid = uid if uid is not None else CURRENT_UID.get()
    with db() as c:
        if uid is not None:
            row = c.execute("SELECT value FROM user_settings WHERE telegram_id=? AND name=?", (uid, name)).fetchone()
        else:
            row = c.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    return row[0] if row else default

def set_setting(name, value, uid=None):
    uid = uid if uid is not None else CURRENT_UID.get()
    with db() as c:
        if uid is not None:
            c.execute("INSERT INTO user_settings VALUES(?,?,?) ON CONFLICT(telegram_id,name) DO UPDATE SET value=excluded.value",
                      (uid, name, str(value)))
        else:
            c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                      (name, str(value)))
        c.commit()

def register_user(user):
    now = datetime.now(timezone.utc).timestamp()
    with db() as c:
        exists = c.execute("SELECT 1 FROM users WHERE telegram_id=?", (user.id,)).fetchone()
        c.execute("""INSERT INTO users(telegram_id,username,first_name,last_name,first_seen,last_seen)
                     VALUES(?,?,?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET
                     username=excluded.username, first_name=excluded.first_name,
                     last_name=excluded.last_name, last_seen=excluded.last_seen""",
                  (user.id, user.username, user.first_name, user.last_name, now, now))
        c.commit()
    return exists is None

def connected_user_ids():
    with db() as c:
        rows = c.execute("SELECT telegram_id FROM email_session UNION SELECT telegram_id FROM account").fetchall()
    return [int(row[0]) for row in rows]

class Services:
    def __init__(self, bot): self.bot = bot
    async def account(self, uid):
        key = get_key(uid)
        if not key: raise RuntimeError("Playerok account is not connected")
        return open_account(key, uid)
    def setting(self, name, default="0"):
        with db() as c:
            row = c.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row[0] if row else default
    def set_setting(self, name, value):
        with db() as c:
            c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, str(value)))
            c.commit()
    def is_admin(self, uid): return is_admin(uid)

def money(v):
    if v is None: return "—"
    try: return f"{float(v):,.2f} ₽".replace(",", " ")
    except (TypeError, ValueError): return str(v)

def menu(uid=None):
    kb = InlineKeyboardBuilder()
    rows = [
        ("💎 Подписка", "subscription"),
        ("📧 Вход по email", "email_menu"),
        ("👤 Профиль и баланс", "profile"),
        ("📦 Мои объявления", "items"),
        ("💰 Мои продажи", "sales"),
        ("⏫ Поднятие", "raise_selected"),
        ("📡 Мониторинг", "monitoring"),
        ("📊 Статистика", "stats"),
        ("⚙️ Настройки", "settings"),
        ("🔌 Отключить аккаунт", "disconnect"),
    ]
    if uid is not None and is_admin(uid):
        rows.extend([("🧩 Плагины", "plugins"), ("🛠 Панель администратора", "admin_panel"),
                     ("🔑 API-ключ (запасной)", "connect")])
    for title, data in rows:
        kb.button(text=title, callback_data=data)
    kb.adjust(2, 2, 2, 2, 2)
    return kb.as_markup()


async def fetch_profile(key, uid=None):
    """Получить профиль через авторизованный GraphQL."""
    async with open_account(key, uid) as acc:
        try:
            data = await acc.graphql.execute(
                """query Viewer {
                    viewer {
                        id username
                        balance { available frozen pendingIncome }
                    }
                }""",
                operation_name="Viewer",
                auth=True,
            )
            viewer = (data or {}).get("viewer")
            if not viewer or not viewer.get("username"):
                raise RuntimeError("GraphQL Viewer returned no authenticated username")
            balance = viewer.get("balance") or {}
            return {
                "username": viewer.get("username") or "—",
                "available": balance.get("available"),
                "frozen": balance.get("frozen"),
                "pending": balance.get("pendingIncome"),
                "rating": None,
                "profile_route": "GraphQL",
            }
        except Exception as detailed_error:
            log.exception("GraphQL Viewer with balance failed; retrying basic Viewer")
            try:
                data = await acc.graphql.execute(
                    "query Viewer { viewer { id username } }",
                    operation_name="Viewer",
                    auth=True,
                )
                viewer = (data or {}).get("viewer")
                if not viewer or not viewer.get("username"):
                    raise RuntimeError("GraphQL Viewer returned no authenticated username")
                return {
                    "username": viewer.get("username") or "—",
                    "available": None,
                    "frozen": None,
                    "pending": None,
                    "rating": None,
                    "profile_route": "GraphQL-basic",
                }
            except Exception as basic_error:
                log.exception("GraphQL basic Viewer fallback failed")
                raise RuntimeError(
                    "Playerok GraphQL profile failed "
                    f"(detailed: {type(detailed_error).__name__}; "
                    f"basic: {type(basic_error).__name__})"
                ) from basic_error


async def get_authenticated_viewer_id(acc):
    """Получить ID авторизованного аккаунта через GraphQL Viewer."""
    data = await acc.graphql.execute(
        "query Viewer { viewer { id username } }",
        operation_name="Viewer",
        auth=True,
    )
    viewer = (data or {}).get("viewer")
    if not viewer or not viewer.get("id"):
        raise RuntimeError("Playerok не вернул ID авторизованного пользователя (Viewer)")
    return str(viewer["id"])


def item_status(item):
    status = getattr(item, "status", None)
    return (
        getattr(status, "value", None)
        or getattr(status, "name", None)
        or str(status or "")
    ).upper()


async def fetch_listings(acc, item_filter):
    """Все страницы объявлений по фильтру."""
    query = """
    query Items($filter: ItemFilter, $pagination: Pagination, $sort: Sort) {
        items(filter: $filter, pagination: $pagination, sort: $sort) {
            edges { node {
                __typename id slug name price rawPrice status priority
                game { id slug name type }
                category { id slug name }
                user { id username avatarURL }
                attachment { id url }
            } }
            pageInfo { startCursor endCursor hasNextPage hasPreviousPage }
            totalCount
        }
    }
    """
    result = []
    cursor = None
    seen_cursors = set()
    for _ in range(100):
        data = await acc.graphql.execute(
            query,
            {
                "filter": item_filter,
                "pagination": {"first": 24, "after": cursor},
                "sort": None,
            },
            operation_name="Items",
            auth=True,
        )
        connection = (data or {}).get("items") or {}
        page = Page.from_connection(connection, ItemProfile)
        result.extend(page.items)
        next_cursor = page.end_cursor
        if not page.has_next_page or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return result


async def get_my_items_from_account(acc):
    """Получить только активные объявления аккаунта через авторизованный GraphQL."""
    user_id = await get_authenticated_viewer_id(acc)
    result = await fetch_listings(acc, {"userId": user_id, "status": "APPROVED"})
    # Fail closed: показываем только явно подтверждённый APPROVED.
    unique = {}
    for item in result:
        item_id = getattr(item, "id", None)
        if item_id and item_status(item) == "APPROVED":
            unique[str(item_id)] = item
    return list(unique.values())


async def log_listing_audit(api_key, uid=None):
    """Разовая проверка в логах: сколько всего объявлений и сколько из них показываются."""
    async with open_account(api_key, uid) as acc:
        user_id = await get_authenticated_viewer_id(acc)
        everything = await fetch_listings(acc, {"userId": user_id})
        shown = await get_my_items_from_account(acc)
    log.info("Listing audit: all statuses=%s; shown=%s with statuses=%s",
             dict(Counter(item_status(x) for x in everything)), len(shown),
             dict(Counter(item_status(x) for x in shown)))


async def search_sales(acc, first):
    """Продажи текущего аккаунта: фильтр по своему userId и направлению OUT."""
    user_id = await get_authenticated_viewer_id(acc)
    return await acc.deals.search(
        filter={"userId": user_id, "direction": ItemDealDirection.OUT.value},
        first=first,
    )

def selected_item_ids():
    try:
        return set(json.loads(setting("selected_item_ids", "[]")))
    except Exception:
        return set()

def save_selected_item_ids(ids):
    set_setting("selected_item_ids", json.dumps(sorted(ids)))

def item_keyboard(items, selected):
    kb = InlineKeyboardBuilder()
    for item in items:
        item_id = str(getattr(item, "id", ""))
        if not item_id:
            continue
        name = str(getattr(item, "name", "Без названия"))[:27]
        price = money(getattr(item, "price", None))
        status = getattr(item, "status", None)
        status_text = getattr(status, "name", str(status or ""))
        status_labels = {
            "APPROVED": "активно", "PENDING_APPROVAL": "на проверке",
            "PENDING_MODERATION": "модерация", "DECLINED": "отклонено",
            "BLOCKED": "блок", "EXPIRED": "истекло", "SOLD": "продано",
            "DRAFT": "черновик",
        }
        status_text = status_labels.get(status_text, status_text[:12])
        mark = "☑️" if item_id in selected else "⬜"
        label = f"{mark} {name} · {price}"
        if status_text:
            label += f" · {status_text}"
        kb.button(text=label[:64], callback_data=f"itemtoggle:{item_id}")
    kb.button(text="ℹ️ Поднятие объявлений", callback_data="raise_selected")
    kb.button(text="🔄 Обновить список", callback_data="items")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()

async def get_my_items(api_key, uid=None):
    async with open_account(api_key, uid) as acc:
        items = await get_my_items_from_account(acc)
        log.info("Loaded %s own Playerok listings", len(items))
        return items


# -------------------- Подписки и Platega --------------------
PLATEGA_MERCHANT_ID = os.getenv("PLATEGA_MERCHANT_ID", "").strip()
PLATEGA_SECRET = os.getenv("PLATEGA_SECRET", "").strip()
PLATEGA_BASE_URL = os.getenv("PLATEGA_BASE_URL", "https://api.eu.payplatform.cc").rstrip("/")
PLATEGA_RETURN_URL = os.getenv("PLATEGA_REDIRECT_URL", "https://t.me").strip()
PLATEGA_FAILED_URL = os.getenv("PLATEGA_FAILED_URL", "https://t.me").strip()
SUBSCRIPTION_PLANS = {14: 149, 30: 299}

def subscription_info(uid):
    with db() as conn:
        row = conn.execute(
            "SELECT plan, expires_at FROM subscriptions WHERE telegram_id=?", (uid,)
        ).fetchone()
        trial = conn.execute(
            "SELECT 1 FROM trial_claims WHERE telegram_id=?", (uid,)
        ).fetchone()
    now = datetime.now(timezone.utc).timestamp()
    if not row:
        return None, None, bool(trial)
    plan, expires_at = row
    if float(expires_at) <= now:
        return plan, float(expires_at), bool(trial)
    return plan, float(expires_at), bool(trial)

def format_expiry(ts):
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m.%Y %H:%M UTC")

def platega_request(method, path, payload=None):
    if not PLATEGA_MERCHANT_ID or not PLATEGA_SECRET:
        raise RuntimeError("Не заданы учётные данные платёжного сервиса")
    url = PLATEGA_BASE_URL + path
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method=method,
        headers={
            "X-MerchantId": PLATEGA_MERCHANT_ID,
            "X-Secret": PLATEGA_SECRET,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Platega HTTP {exc.code}: {detail}") from exc

async def create_platega_payment(uid, username, days, payment_method):
    amount = SUBSCRIPTION_PLANS[days]
    order_id = str(uuid.uuid4())
    with db() as conn:
        conn.execute(
            """INSERT INTO subscription_payments
               (order_id, telegram_id, plan_days, amount, payment_method, status, created_at)
               VALUES(?,?,?,?,?,'CREATING',?)""",
            (order_id, uid, days, amount, payment_method, datetime.now(timezone.utc).timestamp())
        )
        conn.commit()

    payload = {
        "paymentMethod": payment_method,
        "paymentDetails": {"amount": amount, "currency": "RUB"},
        "description": f"Playerok Universal: подписка на {days} дней",
        "return": PLATEGA_RETURN_URL,
        "failedUrl": PLATEGA_FAILED_URL,
        "payload": order_id,
        "metadata": {
            "userId": str(uid),
            "userName": (f"@{username}" if username else str(uid)),
            "user_email": f"{uid}@telegram.org",
        },
    }
    try:
        result = await asyncio.to_thread(platega_request, "POST", "/transaction/process", payload)
        transaction_id = result.get("transactionId") or result.get("id")
        redirect = result.get("redirect")
        if not transaction_id or not redirect or not str(redirect).startswith("https://"):
            raise RuntimeError("Platega не вернула корректную ссылку и ID платежа")
        with db() as conn:
            conn.execute(
                "UPDATE subscription_payments SET transaction_id=?, status='PENDING' WHERE order_id=?",
                (str(transaction_id), order_id)
            )
            conn.commit()
        return str(transaction_id), str(redirect)
    except Exception:
        with db() as conn:
            conn.execute(
                "UPDATE subscription_payments SET status='CREATE_FAILED' WHERE order_id=?",
                (order_id,)
            )
            conn.commit()
        raise

def activate_paid_subscription(uid, days, transaction_id):
    now = datetime.now(timezone.utc).timestamp()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT plan_days, amount, status, telegram_id FROM subscription_payments WHERE transaction_id=?",
            (transaction_id,)
        ).fetchone()
        if not row or int(row[3]) != uid:
            conn.rollback()
            return False, "Платёж не найден для этого пользователя."
        plan_days, amount, status, _ = row
        if status == "PAID":
            conn.commit()
            return True, "Этот платёж уже учтён."
        if status != "PENDING" or int(plan_days) != days or int(amount) != SUBSCRIPTION_PLANS[days]:
            conn.rollback()
            return False, "Заказ не прошёл внутреннюю проверку."
        current = conn.execute(
            "SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)
        ).fetchone()
        base = max(now, float(current[0])) if current else now
        expiry = base + days * 86400
        conn.execute(
            """INSERT INTO subscriptions(telegram_id, plan, expires_at, updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 plan=excluded.plan, expires_at=excluded.expires_at, updated_at=excluded.updated_at""",
            (uid, f"{days} дней", expiry, now)
        )
        conn.execute(
            "UPDATE subscription_payments SET status='PAID', paid_at=? WHERE transaction_id=?",
            (now, transaction_id)
        )
        conn.commit()
    return True, f"Подписка активна до {format_expiry(expiry)}."

def subscription_keyboard(uid):
    kb = InlineKeyboardBuilder()
    kb.button(text="🔹 🎁 Бесплатные 3 дня", callback_data="subscription_trial")
    kb.button(text="🔹 14 дней — 149 ₽", callback_data="sub_plan:14")
    kb.button(text="🔹 30 дней — 299 ₽", callback_data="sub_plan:30")
    kb.button(text="⬅️ Главное меню", callback_data="home" if is_admin(uid) else "subscription")
    kb.adjust(1)
    return kb.as_markup()

@dp.callback_query(F.data == "subscription")
async def subscription_page(c: CallbackQuery):
    plan, expires_at, trial_used = subscription_info(c.from_user.id)
    active = expires_at and expires_at > datetime.now(timezone.utc).timestamp()
    text = (
        "💎 <b>Подписка Playerok Universal</b>\n\n"
        f"Текущий тариф: <b>{html.escape(str(plan)) if active else 'Не активна'}</b>\n"
        f"Действует до: <b>{format_expiry(expires_at) if active else '—'}</b>\n\n"
        "🎁 Пробный период: 3 дня — бесплатно (один раз на Telegram ID).\n"
        "14 дней — <b>149 ₽</b>\n30 дней — <b>299 ₽</b>\n\n"
        "После оплаты нажми «Проверить оплату». Подписка включится только после подтверждения Platega."
    )
    kb = InlineKeyboardBuilder()
    if not trial_used:
        kb.button(text="🔹 🎁 Активировать 3 дня", callback_data="subscription_trial")
    kb.button(text="🔹 14 дней — 149 ₽", callback_data="sub_plan:14")
    kb.button(text="🔹 30 дней — 299 ₽", callback_data="sub_plan:30")
    if is_admin(c.from_user.id):
        kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    await c.message.answer(text, parse_mode="HTML", reply_markup=kb.as_markup())
    await c.answer()

@dp.callback_query(F.data == "subscription_trial")
async def subscription_trial(c: CallbackQuery):
    uid = c.from_user.id
    now = datetime.now(timezone.utc).timestamp()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute("SELECT 1 FROM trial_claims WHERE telegram_id=?", (uid,)).fetchone()
        if claimed:
            conn.rollback()
            await c.answer("Пробный период уже использован.", show_alert=True)
            return
        current = conn.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
        base = max(now, float(current[0])) if current else now
        expiry = base + 3 * 86400
        conn.execute("INSERT INTO trial_claims(telegram_id, claimed_at) VALUES(?,?)", (uid, now))
        conn.execute(
            """INSERT INTO subscriptions(telegram_id, plan, expires_at, updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 plan=excluded.plan, expires_at=excluded.expires_at, updated_at=excluded.updated_at""",
            (uid, "Пробный период", expiry, now)
        )
        conn.commit()
    await c.message.answer(f"🎉 Пробный период активирован до {format_expiry(expiry)}.")
    await c.answer("Активировано")

@dp.callback_query(F.data.startswith("sub_plan:"))
async def choose_subscription_payment(c: CallbackQuery):
    try:
        days = int(c.data.split(":", 1)[1])
    except Exception:
        return await c.answer("Некорректный тариф.", show_alert=True)
    if days not in SUBSCRIPTION_PLANS:
        return await c.answer("Тариф не найден.", show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔹 СБП", callback_data=f"sub_method:{days}:2")
    kb.button(text="🔹 Банковская карта", callback_data=f"sub_method:{days}:11")
    kb.button(text="⬅️ Назад", callback_data="subscription")
    kb.adjust(1)
    await c.message.answer(
        f"Выбран тариф на {days} дней — {SUBSCRIPTION_PLANS[days]} ₽.\nВыбери способ оплаты:",
        reply_markup=kb.as_markup()
    )
    await c.answer()

@dp.callback_query(F.data.startswith("sub_method:"))
async def create_subscription_payment(c: CallbackQuery):
    try:
        _, days_text, method_text = c.data.split(":")
        days, method = int(days_text), int(method_text)
        if days not in SUBSCRIPTION_PLANS or method not in (2, 11):
            raise ValueError
        transaction_id, redirect = await create_platega_payment(
            c.from_user.id, c.from_user.username, days, method
        )
        kb = InlineKeyboardBuilder()
        kb.button(text="🔹 💳 Перейти к оплате", url=redirect)
        kb.button(text="🔹 🔄 Проверить оплату", callback_data=f"sub_check:{transaction_id}")
        kb.button(text="⬅️ Подписка", callback_data="subscription")
        kb.adjust(1)
        await c.message.answer(
            f"Счёт создан на <b>{SUBSCRIPTION_PLANS[days]} ₽</b>.\n"
            "Оплати его, затем нажми «Проверить оплату». Не создавай повторный счёт, пока не проверен этот.",
            parse_mode="HTML", reply_markup=kb.as_markup()
        )
        await c.answer("Счёт создан")
    except Exception:
        log.exception("Platega payment creation failed")
        await c.answer("Не удалось создать счёт. Попробуй позже или обратись к администратору.", show_alert=True)

@dp.callback_query(F.data.startswith("sub_check:"))
async def check_subscription_payment(c: CallbackQuery):
    transaction_id = c.data.split(":", 1)[1]
    with db() as conn:
        row = conn.execute(
            "SELECT plan_days, amount, status FROM subscription_payments WHERE transaction_id=? AND telegram_id=?",
            (transaction_id, c.from_user.id)
        ).fetchone()
    if not row:
        return await c.answer("Платёж не найден.", show_alert=True)
    days, expected_amount, local_status = row
    if local_status == "PAID":
        return await c.answer("Подписка уже активирована.", show_alert=True)
    try:
        remote = await asyncio.to_thread(platega_request, "GET", f"/transaction/{transaction_id}")
        status = str(remote.get("status", "")).upper()
        details = remote.get("paymentDetails") or {}
        if isinstance(details, dict):
            remote_amount = details.get("amount")
            currency = str(details.get("currency", "")).upper()
        else:
            remote_amount, currency = None, ""
        if status == "CONFIRMED":
            if currency != "RUB" or remote_amount is None or round(float(remote_amount)) != int(expected_amount):
                return await c.answer("Сумма или валюта платежа не совпадает. Напиши администратору.", show_alert=True)
            ok, message = activate_paid_subscription(c.from_user.id, int(days), transaction_id)
            await c.message.answer(("✅ " if ok else "⚠️ ") + message)
            return await c.answer("Оплата подтверждена" if ok else "Проверка не пройдена")
        if status in ("CANCELED", "EXPIRED", "FAILED"):
            with db() as conn:
                conn.execute("UPDATE subscription_payments SET status=? WHERE transaction_id=? AND status='PENDING'",
                             (status, transaction_id))
                conn.commit()
            return await c.answer("Платёж отменён или истёк.", show_alert=True)
        await c.answer("Платёж пока не подтверждён. Попробуй позже.", show_alert=True)
    except Exception:
        log.exception("Platega status check failed")
        await c.answer("Не удалось проверить платёж. Попробуй позже.", show_alert=True)


@dp.message(CommandStart())
async def start(m: Message):
    is_new = register_user(m.from_user)
    if is_new and not is_admin(m.from_user.id) and ADMIN_ID:
        try:
            uname = "@" + m.from_user.username if m.from_user.username else "без username"
            await plugin_services.bot.send_message(
                ADMIN_ID,
                "👤 <b>Новый пользователь Playerok Universal</b>\n"
                f"Имя: {html.escape(m.from_user.full_name or '—')}\n"
                f"Username: <b>{html.escape(uname)}</b>\n"
                f"Telegram ID: <code>{m.from_user.id}</code>",
                parse_mode="HTML")
        except Exception:
            log.exception("Could not notify admin about new user")
    await email_login.cancel(m.from_user.id)
    try:
        key = get_key(m.from_user.id)
        if key:
            p = await fetch_profile(key, m.from_user.id)
            await m.answer(f"🟢 Playerok подключён: <b>{p['username']}</b>", reply_markup=menu(m.from_user.id), parse_mode="HTML")
            start_user_workers(m.from_user.id, plugin_services.bot)
            return
    except Exception:
        log.exception("Startup profile check failed")
    await m.answer(
        "Добро пожаловать в Playerok Universal!\nНажми «📧 Вход по email», чтобы подключить свой аккаунт Playerok.",
        reply_markup=menu(m.from_user.id))

@dp.message(Command("admin"))
async def admin_command(m: Message):
    if not is_admin(m.from_user.id):
        return await m.answer("Нет доступа.")
    await admin_panel_message(m)

@dp.callback_query(F.data == "admin_panel")
async def admin_panel_callback(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    await admin_panel_message(c.message)
    await c.answer()

async def admin_panel_message(target):
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        connected = conn.execute("SELECT COUNT(*) FROM email_session").fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Пользователи", callback_data="admin_users")
    kb.button(text="🔎 Поиск по username", callback_data="admin_search_help")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    await target.answer(f"🛠 <b>Панель администратора</b>\n\nПользователей: <b>{total}</b>\nПодключено по email: <b>{connected}</b>", parse_mode="HTML", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "admin_users")
async def admin_users(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    with db() as conn:
        rows = conn.execute("SELECT telegram_id,username,first_name FROM users ORDER BY last_seen DESC LIMIT 30").fetchall()
    kb = InlineKeyboardBuilder()
    for uid, username, first_name in rows:
        label = ("@" + username) if username else (first_name or str(uid))
        kb.button(text=f"{label} · {uid}", callback_data=f"admin_user:{uid}")
    kb.button(text="⬅️ Панель", callback_data="admin_panel")
    kb.adjust(1)
    await c.message.answer("👥 <b>Пользователи</b> (последние 30):", parse_mode="HTML", reply_markup=kb.as_markup())
    await c.answer()

@dp.callback_query(F.data.startswith("admin_user:"))
async def admin_user_detail(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    try: uid = int(c.data.split(":",1)[1])
    except ValueError: return await c.answer("Некорректный ID", show_alert=True)
    with db() as conn:
        row = conn.execute("SELECT username,first_name,last_name,first_seen,last_seen FROM users WHERE telegram_id=?",(uid,)).fetchone()
        email = conn.execute("SELECT username FROM email_session WHERE telegram_id=?",(uid,)).fetchone()
        api = conn.execute("SELECT username FROM account WHERE telegram_id=?",(uid,)).fetchone()
    if not row: return await c.answer("Пользователь не найден", show_alert=True)
    plan, expiry, _ = subscription_info(uid)
    active = bool(expiry and expiry > datetime.now(timezone.utc).timestamp())
    username, first, last, first_seen, last_seen = row
    playerok_name = email[0] if email else (api[0] if api else "не подключён")
    msg = (f"👤 <b>{html.escape((first or '') + ' ' + (last or ''))}</b>\n"
           f"Telegram: <code>{uid}</code>\nUsername: @{html.escape(username or '—')}\n"
           f"Playerok: <b>{html.escape(playerok_name)}</b>\n"
           f"Подписка: <b>{html.escape(str(plan)) if active else 'не активна'}</b>\n"
           f"До: {format_expiry(expiry) if active else '—'}")
    await c.message.answer(msg, parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data == "admin_search_help")
async def admin_search_help(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    await c.message.answer("Используй команду: <code>/admin_search username</code>", parse_mode="HTML")
    await c.answer()

@dp.message(Command("admin_search"))
async def admin_search(m: Message):
    if not is_admin(m.from_user.id): return await m.answer("Нет доступа.")
    term = (m.text or "").partition(" ")[2].strip().lstrip("@")
    if not term: return await m.answer("Укажи username: /admin_search username")
    with db() as conn:
        rows = conn.execute("SELECT telegram_id,username,first_name FROM users WHERE username LIKE ? LIMIT 20", (f"%{term}%",)).fetchall()
    if not rows: return await m.answer("Пользователи не найдены.")
    kb = InlineKeyboardBuilder()
    for uid, username, first_name in rows:
        kb.button(text=f"@{username or first_name or uid} · {uid}", callback_data=f"admin_user:{uid}")
    kb.adjust(1)
    await m.answer("Результаты поиска:", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "connect")
async def connect(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    await email_login.cancel(c.from_user.id)
    waiting_key.add(c.from_user.id)
    await c.message.answer("Отправь API-ключ Playerok сюда в личный чат. Сообщение с ключом будет удалено.")
    await c.answer()

@dp.message(F.text, lambda m: m.from_user is not None and m.from_user.id in waiting_key)
async def key_receiver(m: Message):
    uid = m.from_user.id
    if uid not in waiting_key or not is_admin(uid): return
    waiting_key.discard(uid)
    key = (m.text or "").strip()
    try: await m.delete()
    except Exception: log.warning("Could not delete API key message")
    try:
        p = await fetch_profile(key, uid)
        save_key(uid, key, p["username"])
        note = "\nПока есть вход по email, бот работает через него." if sessions.exists(uid) else ""
        await m.answer(f"🟢 Подключено: <b>{p['username']}</b>{note}", reply_markup=menu(m.from_user.id), parse_mode="HTML")
    except Exception:
        log.exception("Playerok API-key validation failed")
        await m.answer("Не удалось проверить ключ. Проверь его срок действия и доступ API.", reply_markup=menu(m.from_user.id))

async def apply_credentials(uid):
    """Перезапустить личные фоновые задачи после подключения/замены аккаунта."""
    task = autoresponder_tasks.pop(uid, None)
    if task and not task.done(): task.cancel()
    old_workers = user_worker_tasks.pop(uid, [])
    for worker in old_workers:
        worker.cancel()
    if old_workers:
        await asyncio.gather(*old_workers, return_exceptions=True)
    if get_key(uid):
        if setting("autoresponder", "0", uid=uid) == "1":
            start_autoresponder(uid, plugin_services.bot)
        start_user_workers(uid, plugin_services.bot)

email_login.register(
    dp, sessions=sessions, is_admin=is_admin, waiting_key=waiting_key, on_change=apply_credentials)

@dp.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    try:
        p = await fetch_profile(get_key(c.from_user.id), c.from_user.id)
        await c.message.answer(
            f"👤 <b>{p['username']}</b>\nДоступно: <b>{money(p['available'])}</b>\n"
            f"Заморожено: <b>{money(p['frozen'])}</b>\nОжидает: <b>{money(p['pending'])}</b>\n"
            f"Рейтинг: {p['rating'] if p['rating'] is not None else '—'}",
            parse_mode="HTML", reply_markup=menu(c.from_user.id))
        await c.answer()
    except Exception:
        log.exception("Profile/balance failed")
        await c.message.answer("Не удалось получить профиль или баланс. Попробуй позже.", reply_markup=menu(c.from_user.id))
        await c.answer("Ошибка API")

@dp.callback_query(F.data == "sales")
async def sales(c: CallbackQuery):
    await c.answer("Загружаю продажи…")
    try:
        key = get_key(c.from_user.id)
        if not key:
            await c.message.answer("Сначала подключи аккаунт Playerok.", reply_markup=menu(c.from_user.id))
            return
        async with open_account(key, c.from_user.id) as acc:
            page = await search_sales(acc, 10)
        rows = []
        for deal in page:
            item = getattr(deal, "item", None)
            transaction = getattr(deal, "transaction", None)
            item_name = html.escape(str(getattr(item, "name", "Товар")))
            deal_status = html.escape(_enum_text(getattr(deal, "status", None)) or "?")
            price = getattr(transaction, "value", None)
            rows.append(f"• {item_name} — {deal_status} — {money(price)}")
        await c.message.answer(
            "<b>Последние продажи</b>\n" + ("\n".join(rows) if rows else "Продаж пока нет."),
            parse_mode="HTML", reply_markup=menu(c.from_user.id))
    except ForbiddenError as exc:
        log.warning("Sales request forbidden: url=%s status=%s message=%s",
                    exc.url, exc.status_code, exc.message)
        await c.message.answer(
            "⛔ Playerok запретил доступ к продажам по API (HTTP 403).\n"
            "Это не пустой список: продажи посмотреть через бота сейчас нельзя. "
            "Проверь их на сайте Playerok или напиши в поддержку площадки.",
            reply_markup=menu(c.from_user.id))
    except Exception as exc:
        log.exception("Sales request failed")
        await c.message.answer(
            f"Не удалось загрузить продажи ({type(exc).__name__}). "
            "Список не подменён пустым. Попробуй позже.", reply_markup=menu(c.from_user.id))

@dp.callback_query(F.data == "home")
async def go_home(c: CallbackQuery):
    await c.message.answer("Главное меню Playerok Universal", reply_markup=menu(c.from_user.id))
    await c.answer()

@dp.callback_query(F.data == "items")
async def items_list(c: CallbackQuery):
    try:
        products = await get_my_items(get_key(c.from_user.id), c.from_user.id)
        selected = selected_item_ids()
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(selected)
        lines = [f"Отмечено: <b>{len(selected)}</b> из {len(products)} показанных товаров.",
                 "Объявления загружены автоматически из аккаунта Playerok.",
                 "Нажми на товар, чтобы выбрать его или снять выбор.",
                 "Ручной ввод ID не нужен.",
                 "Выбранные активные объявления можно включить в напоминания о поднятии."]
        await c.message.answer("📦 <b>Мои объявления</b>\n\n" + "\n".join(lines),
                               parse_mode="HTML", reply_markup=item_keyboard(products, selected))
        await c.answer()
    except Exception as exc:
        log.exception("Items list failed")
        await c.message.answer(
            "Не удалось загрузить объявления. Попробуй позже.",
            reply_markup=menu(c.from_user.id))
        await c.answer("Ошибка загрузки")

@dp.callback_query(F.data.startswith("itemtoggle:"))
async def toggle_item(c: CallbackQuery):
    item_id = c.data.split(":", 1)[1]
    selected = selected_item_ids()
    if item_id in selected:
        selected.remove(item_id)
        message = "Товар убран из списка"
    else:
        selected.add(item_id)
        message = "Товар добавлен в список"
    save_selected_item_ids(selected)
    await c.answer(message)
    try:
        products = await get_my_items(get_key(c.from_user.id), c.from_user.id)
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(selected)
        await c.message.edit_reply_markup(reply_markup=item_keyboard(products, selected))
    except Exception:
        log.exception("Item selection refresh failed")

def raise_reminder_keyboard(item_id: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, поднять", callback_data=f"raise_yes:{item_id}")
    kb.button(text="❌ Нет", callback_data=f"raise_no:{item_id}")
    kb.adjust(2)
    return kb.as_markup()


def raise_reminder_settings_keyboard(enabled: bool):
    kb = InlineKeyboardBuilder()
    interval = int(setting("raise_interval_hours", "4") or 4)
    kb.button(
        text=("🔴 Выключить автоподнятие" if enabled else "🟢 Включить автоподнятие"),
        callback_data="raise_reminders_toggle",
    )
    kb.button(text=f"⏱ Интервал: {interval} ч · изменить", callback_data="raise_interval")
    kb.button(text="📦 Выбрать объявления", callback_data="items")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()


@dp.callback_query(F.data == "raise_selected")
async def raise_selected_info(c: CallbackQuery):
    enabled = setting("raise_reminders_enabled", "0") == "1"
    selected = selected_item_ids()
    interval = int(setting("raise_interval_hours", "4") or 4)
    await c.message.answer(
        "⏫ <b>Платное автоподнятие</b>\n\n"
        f"Выбрано объявлений: <b>{len(selected)}</b>\n"
        f"Интервал: <b>каждые {interval} часа</b>\n"
        "Когда наступит время, бот покажет название объявления и стоимость платного тарифа.\n"
        "Нажмёшь «Да» — бот выполнит платное поднятие с баланса Playerok. «Нет» — пропустит.\n\n"
        f"Автоподнятие: <b>{'ВКЛ' if enabled else 'ВЫКЛ'}</b>",
        parse_mode="HTML",
        reply_markup=raise_reminder_settings_keyboard(enabled),
    )
    await c.answer()


@dp.callback_query(F.data == "raise_interval")
async def cycle_raise_interval(c: CallbackQuery):
    options = [1, 2, 4, 6, 12, 24]
    current = int(setting("raise_interval_hours", "4") or 4)
    next_value = options[(options.index(current) + 1) % len(options)] if current in options else 4
    set_setting("raise_interval_hours", str(next_value))
    enabled = setting("raise_reminders_enabled", "0") == "1"
    await c.message.edit_reply_markup(reply_markup=raise_reminder_settings_keyboard(enabled))
    await c.answer(f"Интервал: {next_value} ч")


@dp.callback_query(F.data == "raise_reminders_toggle")
async def toggle_raise_reminders(c: CallbackQuery):
    enabled = setting("raise_reminders_enabled", "0") != "1"
    if enabled and not get_key(c.from_user.id):
        return await c.answer("Сначала подключи Playerok", show_alert=True)
    if enabled and not selected_item_ids():
        return await c.answer("Сначала выбери объявления в разделе «Мои объявления»", show_alert=True)
    set_setting("raise_reminders_enabled", "1" if enabled else "0")
    await c.message.edit_reply_markup(reply_markup=raise_reminder_settings_keyboard(enabled))
    await c.answer("Автоподнятие включено" if enabled else "Автоподнятие выключено")


async def get_paid_raise_details(api_key: str, item_id: str, uid=None):
    """Fetch the current listing and the first available paid promotion tariff."""
    async with open_account(api_key, uid) as acc:
        item = await acc.items.get(item_id=item_id)
        statuses = await acc.items.priority_statuses(item.price, item_id=item.id)
        paid = next((status for status in statuses if not bool(getattr(status, "is_free", False))), None)
        if paid is None:
            return item, None
        return item, paid


@dp.callback_query(F.data.startswith("raise_no:"))
async def skip_raise_reminder(c: CallbackQuery):
    item_id = c.data.split(":", 1)[1]
    try:
        skipped = json.loads(setting("raise_reminder_skipped", "{}"))
    except Exception:
        skipped = {}
    skipped[item_id] = datetime.now(timezone.utc).timestamp()
    set_setting("raise_reminder_skipped", json.dumps(skipped))
    await c.message.edit_text("⏭ Поднятие пропущено. Следующее предложение придёт по расписанию.")
    await c.answer("Пропущено")


@dp.callback_query(F.data.startswith("raise_yes:"))
async def accept_raise_reminder(c: CallbackQuery):
    item_id = c.data.split(":", 1)[1]
    # Remove the buttons and persist a one-time request key to prevent double charging.
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    request_key = f"paid_raise_confirm:{c.message.chat.id}:{c.message.message_id}"
    if not record_activity(request_key, "paid_raise_started", item_id=item_id, status="STARTED"):
        return await c.answer("Это поднятие уже обрабатывалось", show_alert=True)
    await c.answer("Выполняю платное поднятие…")
    try:
        api_key = get_key(c.from_user.id)
        if not api_key:
            raise RuntimeError("Аккаунт Playerok не подключён")
        item, paid = await get_paid_raise_details(api_key, item_id, c.from_user.id)
        if paid is None:
            await c.message.edit_text("Не найден доступный платный тариф. Списание не выполнено.")
            return
        # Re-check the current tariff immediately before charging; use only the tariff just fetched.
        async with open_account(api_key, c.from_user.id) as acc:
            current_item = await acc.items.get(item_id=item_id)
            current_statuses = await acc.items.priority_statuses(current_item.price, item_id=current_item.id)
            current_paid = next((x for x in current_statuses
                                 if str(getattr(x, "id", "")) == str(getattr(paid, "id", ""))
                                 and not bool(getattr(x, "is_free", False))), None)
            if current_paid is None or float(getattr(current_paid, "price", -1)) != float(getattr(paid, "price", -2)):
                await c.message.edit_text("Стоимость тарифа изменилась. Списание не выполнено — дождись нового уведомления.")
                return
            await acc.items.promote(
                current_item.id,
                priority_statuses=[current_paid.id],
                transaction_provider_id="LOCAL",
            )
        try:
            last_done = json.loads(setting("raise_reminder_last_sent", "{}"))
        except Exception:
            last_done = {}
        last_done[item_id] = datetime.now(timezone.utc).timestamp()
        set_setting("raise_reminder_last_sent", json.dumps(last_done))
        title = html.escape(str(getattr(item, "name", "Объявление"))[:180])
        tariff = html.escape(str(getattr(paid, "name", "Платный тариф")))
        amount = money(getattr(paid, "price", None))
        await c.message.edit_text(
            f"✅ <b>Объявление поднято!</b>\n\n{title}\nТариф: {tariff}\nСписано с баланса Playerok: <b>{html.escape(amount)}</b>",
            parse_mode="HTML",
        )
    except Exception as exc:
        error_text = str(exc)
        price_changed = (
            "стоимость премиума изменилась" in error_text.casefold()
            or "стоимость тарифа изменилась" in error_text.casefold()
            or "open the form again" in error_text.casefold()
            or "price has changed" in error_text.casefold()
        )
        if price_changed:
            # Playerok rejected the stale price. Never retry the charge automatically:
            # fetch the latest offer and ask the user to confirm it in a new message.
            log.warning("Playerok rejected stale promotion price for item %s; refreshing offer", item_id)
            try:
                api_key = get_key(c.from_user.id)
                if not api_key:
                    raise RuntimeError("Аккаунт Playerok не подключён")
                fresh_item, fresh_paid = await get_paid_raise_details(api_key, item_id, c.from_user.id)
                if fresh_paid is None:
                    await c.message.answer(
                        "⚠️ Playerok сообщил, что цена изменилась. Сейчас доступного платного тарифа нет. "
                        "Списание не выполнено. Открой объявление в Playerok и проверь варианты поднятия."
                    )
                    return
                title = html.escape(str(getattr(fresh_item, "name", "Объявление"))[:180])
                tariff = html.escape(str(getattr(fresh_paid, "name", "Платный тариф")))
                amount = html.escape(money(getattr(fresh_paid, "price", None)))
                period = getattr(fresh_paid, "period", None)
                period_text = f" · срок {period} дн." if period else ""
                await c.message.answer(
                    "🔄 <b>Цена изменилась — обновил предложение</b>\n\n"
                    f"<b>{title}</b>\nТариф: {tariff}{period_text}\n"
                    f"Новая стоимость: <b>{amount}</b>\n\n"
                    "Старое подтверждение отменено. Нажми «Да» только если согласен с новой ценой.",
                    parse_mode="HTML",
                    reply_markup=raise_reminder_keyboard(item_id),
                )
            except Exception as refresh_exc:
                log.exception("Could not refresh promotion offer after price change for item %s", item_id)
                await c.message.answer(
                    "⚠️ <b>Цена тарифа изменилась.</b> Списание не выполнено. "
                    "Не повторяй старое подтверждение: открой форму поднятия объявления в Playerok, "
                    "чтобы увидеть актуальную цену.\n"
                    f"Техническая причина обновления: <code>{html.escape(type(refresh_exc).__name__)}</code>",
                    parse_mode="HTML",
                )
            return
        log.exception("Paid listing promotion failed for item %s", item_id)
        await c.message.edit_text(
            "❌ <b>Не удалось поднять объявление.</b>\n\n"
            f"Причина: <code>{html.escape(type(exc).__name__ + ': ' + error_text[:350])}</code>\n"
            "Проверь баланс, защиту средств и доступность операции в Playerok. Если произошла сетевая ошибка, сначала проверь историю операций, прежде чем повторять действие.",
            parse_mode="HTML",
        )


async def raise_reminder_worker(bot: Bot, uid: int):
    """Schedule paid-promotion prompts; the charge occurs only after the explicit Да button."""
    while True:
        try:
            if setting("raise_reminders_enabled", "0") == "1" and uid:
                key = get_key(uid)
                chosen = selected_item_ids()
                if key and chosen:
                    products = await get_my_items(key, uid)
                    now = datetime.now(timezone.utc).timestamp()
                    interval_hours = max(1, min(24, int(setting("raise_interval_hours", "4") or 4)))
                    try:
                        sent = json.loads(setting("raise_reminder_last_sent", "{}"))
                    except Exception:
                        sent = {}
                    try:
                        skipped = json.loads(setting("raise_reminder_skipped", "{}"))
                    except Exception:
                        skipped = {}
                    active = {str(getattr(x, "id", "")): x for x in products}
                    for item_id in sorted(chosen):
                        item = active.get(item_id)
                        if item is None:
                            continue
                        last = max(float(sent.get(item_id, 0) or 0), float(skipped.get(item_id, 0) or 0))
                        if now - last < interval_hours * 3600:
                            continue
                        try:
                            full_item, paid = await get_paid_raise_details(key, item_id, uid)
                            if paid is None:
                                await bot.send_message(uid,
                                    f"⚠️ Для объявления «{html.escape(str(getattr(item, 'name', 'Объявление'))[:160])}» сейчас нет доступного платного тарифа.")
                                sent[item_id] = now
                                continue
                            title = html.escape(str(getattr(full_item, "name", "Объявление"))[:180])
                            tariff = html.escape(str(getattr(paid, "name", "Платный тариф")))
                            amount = html.escape(money(getattr(paid, "price", None)))
                            period = getattr(paid, "period", None)
                            period_text = f" · срок {period} дн." if period else ""
                            await bot.send_message(
                                uid,
                                f"⏫ <b>Поднять объявление?</b>\n\n<b>{title}</b>\n"
                                f"Тариф: {tariff}{period_text}\nСтоимость: <b>{amount}</b>\n\n"
                                "Нажми «Да», чтобы оплатить поднятие с баланса Playerok, или «Нет», чтобы пропустить.",
                                parse_mode="HTML",
                                reply_markup=raise_reminder_keyboard(item_id),
                            )
                            sent[item_id] = now
                        except Exception:
                            log.exception("Could not prepare paid raise prompt for item %s", item_id)
                    set_setting("raise_reminder_last_sent", json.dumps(sent))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Raise reminder worker failed")
        await asyncio.sleep(300)

def monitoring_keyboard():
    kb = InlineKeyboardBuilder()
    deals_on = setting("deal_notifications_enabled", "1") == "1"
    listings_on = setting("listing_monitor_enabled", "1") == "1"
    stats_on = setting("daily_stats_enabled", "1") == "1"
    kb.button(text=("🟢 Уведомления о заказах/отзывах: ВКЛ" if deals_on else "⚪ Уведомления о заказах/отзывах: ВЫКЛ"), callback_data="mon_toggle:deals")
    kb.button(text=("🟢 Мониторинг объявлений: ВКЛ" if listings_on else "⚪ Мониторинг объявлений: ВЫКЛ"), callback_data="mon_toggle:listings")
    kb.button(text=("🟢 Ежедневная статистика: ВКЛ" if stats_on else "⚪ Ежедневная статистика: ВЫКЛ"), callback_data="mon_toggle:stats")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()

@dp.callback_query(F.data == "monitoring")
async def monitoring_page(c: CallbackQuery):
    if not get_key(c.from_user.id): return await c.answer("Сначала подключи Playerok", show_alert=True)
    await c.message.answer(
        "📡 <b>Мониторинг аккаунта</b>\n\n"
        "Бот отслеживает новые оплаченные заказы, изменения статуса сделки, отзывы (если они доступны в данных сделки), "
        "а также изменения цены и активности объявлений.\n"
        "Ежедневный отчёт отправляется в 20:00 UTC.\n\n"
        "Повторные уведомления об одном событии не отправляются.",
        parse_mode="HTML", reply_markup=monitoring_keyboard())
    await c.answer()

@dp.callback_query(F.data.startswith("mon_toggle:"))
async def monitoring_toggle(c: CallbackQuery):
    key = c.data.split(":", 1)[1]
    names = {"deals": "deal_notifications_enabled", "listings": "listing_monitor_enabled", "stats": "daily_stats_enabled"}
    if key not in names: return await c.answer("Неизвестная настройка", show_alert=True)
    name = names[key]
    value = "0" if setting(name, "1") == "1" else "1"
    set_setting(name, value)
    await c.message.edit_reply_markup(reply_markup=monitoring_keyboard())
    await c.answer("Настройка обновлена")

@dp.callback_query(F.data == "stats")
async def daily_stats_page(c: CallbackQuery):
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with db() as conn:
        rows = conn.execute(
            "SELECT kind, COUNT(*), COALESCE(SUM(amount),0) FROM user_activity_events WHERE telegram_id=? AND created_at>=? GROUP BY kind",
            (c.from_user.id, day_start)
        ).fetchall()
    summary = {str(kind): (int(count), float(total or 0)) for kind, count, total in rows}
    orders = summary.get("new_order", (0, 0))[0]
    completed = summary.get("completed", (0, 0))[0]
    reviews = summary.get("review", (0, 0))[0]
    listing_changes = summary.get("listing_change", (0, 0))[0]
    revenue = summary.get("new_order", (0, 0))[1]
    await c.message.answer(
        f"📊 <b>Статистика за {now.strftime('%d.%m.%Y')} UTC</b>\n\n"
        f"🛒 Новые заказы: <b>{orders}</b>\n"
        f"✅ Подтверждённые сделки: <b>{completed}</b>\n"
        f"⭐ Новые отзывы: <b>{reviews}</b>\n"
        f"📦 Изменения объявлений: <b>{listing_changes}</b>\n"
        f"💰 Сумма новых заказов: <b>{money(revenue)}</b>",
        parse_mode="HTML", reply_markup=menu(c.from_user.id))
    await c.answer()

def plugin_key(filename: str) -> str:
    return hashlib.sha1(filename.encode("utf-8")).hexdigest()[:12]


def plugin_list_keyboard():
    kb = InlineKeyboardBuilder()
    names = sorted(
        p.name for p in PLUGIN_DIR.glob("*.py")
        if p.name != "__init__.py"
    )
    for filename in names:
        key = plugin_key(filename)
        status = "🟢" if key in plugin_registry else "🟡"
        kb.button(
            text=f"{status} {Path(filename).stem[:38]}",
            callback_data=f"plugin_open:{key}"
        )
    kb.button(text="⬅️ Назад в меню", callback_data="plugin_back_main")
    kb.adjust(1)
    return kb.as_markup()


def plugin_detail_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ К списку плагинов", callback_data="plugins")
    kb.button(text="🏠 Главное меню", callback_data="plugin_back_main")
    kb.adjust(1)
    return kb.as_markup()


@dp.callback_query(F.data == "plugins")
async def plugins(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)

    names = sorted(
        p.name for p in PLUGIN_DIR.glob("*.py")
        if p.name != "__init__.py"
    )
    loaded = sum(1 for name in names if plugin_key(name) in plugin_registry)

    await c.message.answer(
        "🧩 <b>Плагины</b>\n"
        f"Файлов: <b>{len(names)}</b> · Загружено: <b>{loaded}</b>\n\n"
        "Выбери плагин, чтобы открыть его страницу.\n"
        "🟢 Загружен · 🟡 Требуется перезапуск\n\n"
        "Отправь новый плагин файлом .py. ZIP, .txt и другие форматы не принимаются.\n"
        "Загружай только проверенный код: плагин выполняется с правами бота.",
        parse_mode="HTML",
        reply_markup=plugin_list_keyboard()
    )
    await c.answer()


@dp.callback_query(F.data == "plugin_back_main")
async def plugin_back_main(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    await c.message.answer(
        "🏠 <b>Главное меню</b>",
        parse_mode="HTML",
        reply_markup=menu(c.from_user.id)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("plugin_open:"))
async def plugin_open(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)

    key = c.data.split(":", 1)[1]
    path = next((
        p for p in PLUGIN_DIR.glob("*.py")
        if p.name != "__init__.py" and plugin_key(p.name) == key
    ), None)
    if path is None:
        return await c.answer("Плагин не найден. Обнови список.", show_alert=True)

    module = plugin_registry.get(key)
    if module is None:
        await c.message.answer(
            f"🧩 <b>{html.escape(path.stem)}</b>\n"
            "Статус: 🟡 файл найден, но модуль ещё не загружен.\n"
            "Перезапусти бота, чтобы загрузить этот плагин.",
            parse_mode="HTML",
            reply_markup=plugin_detail_keyboard()
        )
        return await c.answer()

    # Prefer the plugin's own interactive menu over the generic information page.
    open_menu = getattr(module, "open_menu", None)
    if callable(open_menu):
        try:
            result = open_menu(c, plugin_services)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, str) and result.strip():
                await c.message.answer(
                    html.escape(result[:3500]),
                    reply_markup=plugin_detail_keyboard()
                )
            # Some plugins answer the callback themselves; ignore an already-answered callback.
            try:
                await c.answer()
            except Exception:
                pass
            return
        except Exception:
            log.exception("Plugin custom menu failed: %s", path.name)
            try:
                await c.answer()
            except Exception:
                pass
            await c.message.answer(
                "⚠️ Не удалось открыть меню плагина. Проверь функцию open_menu(callback, services).",
                reply_markup=plugin_detail_keyboard()
            )
            return

    name = str(getattr(module, "NAME", path.stem))
    description = str(
        getattr(module, "DESCRIPTION", "")
        or getattr(module, "__doc__", "")
        or "Описание не указано."
    )
    version = str(getattr(module, "VERSION", "не указана"))
    await c.message.answer(
        f"🧩 <b>{html.escape(name)}</b>\n\n"
        f"{html.escape(description[:2500])}\n\n"
        f"Версия: <b>{html.escape(version)}</b>\n"
        "Статус: 🟢 Загружен",
        parse_mode="HTML",
        reply_markup=plugin_detail_keyboard()
    )
    await c.answer()

@dp.message(F.document)
async def receive_plugin(m: Message, bot: Bot):
    if not is_admin(m.from_user.id): return
    doc = m.document
    name = Path(doc.file_name or "").name
    if not name.endswith(".py") or name in {"main.py", "__init__.py"}:
        await m.answer("Отклонено: разрешены только файлы .py (кроме main.py и __init__.py).")
        return
    if doc.file_size and doc.file_size > 64 * 1024:
        await m.answer("Файл слишком большой. Лимит — 64 КБ.")
        return
    target = PLUGIN_DIR / name
    tmp = target.with_suffix(".uploading")
    try:
        await bot.download(doc, destination=tmp)
        source = tmp.read_text(encoding="utf-8")
        compile(source, name, "exec")
        tmp.replace(target)
        await m.answer(f"✅ Python-плагин {name} принят. Он загрузится после перезапуска бота.")
    except Exception as e:
        tmp.unlink(missing_ok=True)
        log.exception("Plugin upload rejected")
        await m.answer(f"Не удалось принять Python-файл: {type(e).__name__}")

async def autoresponder_worker(uid: int, bot: Bot):
    greeted_chats = set()
    last_answer_at = {}
    while setting("autoresponder", "0") == "1":
        try:
            key = get_key(uid)
            if not key:
                log.warning("Auto-responder stopped: Playerok account is disconnected")
                break
            async with open_account(key, uid) as acc:
                viewer_id = await get_authenticated_viewer_id(acc)
                # У сообщения из WebSocket-подписки нет chat_id, поэтому опрашиваем чаты.
                poller = acc.polling(interval=10)

                async def on_message(event: MessageEvent):
                    message = event.message
                    if (message is None or not message.chat_id or message.is_system
                            or str(message.author_id) == viewer_id):
                        return
                    chat_id = str(message.chat_id)
                    now = asyncio.get_running_loop().time()
                    if now - last_answer_at.get(chat_id, 0) < 12:
                        return
                    incoming = (message.text or "").strip().lower()
                    rules = (
                        (("привет", "здравствуйте", "добрый день"),
                         "Здравствуйте! Чем могу помочь?"),
                        (("цена", "сколько стоит", "стоимость"),
                         "Цена указана в объявлении. Если остались вопросы — напишите."),
                        (("гарантия", "возврат"),
                         "Условия сделки и гарантии указаны в объявлении. Могу уточнить вопрос."),
                        (("в наличии", "есть ли", "актуально"),
                         "Здравствуйте! Объявление актуально. Если есть вопросы — напишите."),
                    )
                    reply = next((answer for keys, answer in rules
                                  if any(word in incoming for word in keys)), None)
                    if reply is None and chat_id not in greeted_chats:
                        reply = "Здравствуйте! Спасибо за сообщение. Чем могу помочь?"
                    if not reply:
                        return
                    try:
                        await acc.send_message(message.chat_id, reply)
                        greeted_chats.add(chat_id)
                        last_answer_at[chat_id] = now
                        log.info("Auto-replied in chat %s", chat_id)
                    except Exception:
                        log.exception("Auto-reply send failed for chat %s", chat_id)

                log.info("Auto-responder polling started for Telegram admin %s", uid)
                async for event in poller.events():
                    if event.type == EventType.NEW_MESSAGE:
                        await on_message(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Auto-responder listener failed; retrying in 10 seconds")
        if setting("autoresponder", "0") != "1":
            break
        await asyncio.sleep(10)
    autoresponder_tasks.pop(uid, None)

def start_autoresponder(uid: int, bot: Bot):
    task = autoresponder_tasks.get(uid)
    if task is None or task.done():
        autoresponder_tasks[uid] = asyncio.create_task(autoresponder_worker(uid, bot))

@dp.callback_query(F.data == "settings")
async def settings(c: CallbackQuery):
    ar = setting("autoresponder", "0") == "1"
    kb = InlineKeyboardBuilder()
    kb.button(text=("🟢 Выключить автоответчик" if ar else "⚪ Включить автоответчик"),
              callback_data="toggle_autoresponder")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    await c.message.answer(
        "⚙️ <b>Настройки</b>\n"
        f"Автоответчик: {'ВКЛ' if ar else 'ВЫКЛ'}\n"
        "Автовыдача полностью отключена.\n"
        "Автоответчик отвечает на новые сообщения по простым ключевым словам и приветствует новый чат. "
        "Проверь тексты ответов перед включением.",
        parse_mode="HTML", reply_markup=kb.as_markup())
    await c.answer()

@dp.callback_query(F.data == "toggle_autoresponder")
async def toggle_autoresponder(c: CallbackQuery, bot: Bot):
    enabled = setting("autoresponder", "0") != "1"
    set_setting("autoresponder", "1" if enabled else "0")
    task = autoresponder_tasks.get(c.from_user.id)
    if enabled:
        if not get_key(c.from_user.id):
            set_setting("autoresponder", "0")
            return await c.answer("Сначала подключи Playerok", show_alert=True)
        start_autoresponder(c.from_user.id, bot)
        await c.answer("Автоответчик включён")
    else:
        if task and not task.done():
            task.cancel()
        await c.answer("Автоответчик выключен")
    ar = setting("autoresponder", "0") == "1"
    kb = InlineKeyboardBuilder()
    kb.button(text=("🟢 Выключить автоответчик" if ar else "⚪ Включить автоответчик"),
              callback_data="toggle_autoresponder")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    await c.message.answer(
        f"⚙️ <b>Настройки</b>\nАвтоответчик: {'ВКЛ' if ar else 'ВЫКЛ'}\n"
        "Автовыдача отключена.", parse_mode="HTML", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "disconnect")
async def disconnect(c: CallbackQuery):
    task = autoresponder_tasks.get(c.from_user.id)
    if task and not task.done():
        task.cancel()
    set_setting("autoresponder", "0")
    with db() as conn:
        conn.execute("DELETE FROM account WHERE telegram_id=?", (c.from_user.id,))
        conn.commit()
    await email_login.cancel(c.from_user.id)
    sessions.forget(c.from_user.id)
    tasks = user_worker_tasks.pop(c.from_user.id, [])
    for task in tasks:
        task.cancel()
    await c.message.answer("Аккаунт отключён.", reply_markup=menu(c.from_user.id))
    await c.answer()

def _value(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)

def _enum_text(value):
    return str(getattr(value, "value", None) or getattr(value, "name", None) or value or "").upper()

def record_activity(event_key, kind, deal_id=None, item_id=None, title="", amount=None, status="", details=""):
    uid = CURRENT_UID.get()
    if uid is None:
        uid = ADMIN_ID
    with db() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO user_activity_events
               (telegram_id,event_key,kind,deal_id,item_id,title,amount,status,details,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (uid, str(event_key), str(kind), str(deal_id) if deal_id else None,
             str(item_id) if item_id else None, str(title or "")[:250],
             float(amount) if amount is not None else None, str(status or "")[:80],
             str(details or "")[:1000], datetime.now(timezone.utc).timestamp())
        )
        conn.commit()
        return cur.rowcount == 1

async def notify_once(bot, event_key, kind, message, **fields):
    uid = CURRENT_UID.get() or ADMIN_ID
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM user_activity_events WHERE telegram_id=? AND event_key=?", (uid, str(event_key))).fetchone()
    if exists:
        return False
    await bot.send_message(uid, message, parse_mode="HTML")
    return record_activity(event_key, kind, **fields)

def _deal_review(deal, raw):
    review = _value(deal, "review") or _value(deal, "testimonial")
    if review:
        return review
    if isinstance(raw, dict):
        for key in ("review", "testimonial"):
            if raw.get(key): return raw[key]
        payload = raw.get("payload") or raw.get("data") or {}
        if isinstance(payload, dict):
            return payload.get("review") or payload.get("testimonial")
    return None

async def account_events_worker(bot: Bot, uid: int):
    """Listen for deal lifecycle events. Paid operations are never triggered here."""
    while True:
        key = get_key(uid)
        if not key:
            await asyncio.sleep(30)
            continue
        try:
            async with open_account(key, uid) as acc:
                event_names = ("NEW_DEAL", "DEAL_UPDATED")
                event_types = [getattr(EventType, n, None) for n in event_names]
                event_types = [e for e in event_types if e is not None]
                if not event_types:
                    log.error("PlayerokAPI has no deal event constants; deal notifications unavailable")
                    await asyncio.sleep(60)
                    continue
                listener = acc.listener(events=event_types)

                async def on_deal(event):
                    if setting("deal_notifications_enabled", "1") != "1": return
                    deal = _value(event, "deal")
                    if not deal: return
                    deal_id = _value(deal, "id")
                    if not deal_id: return
                    item = _value(deal, "item")
                    title = html.escape(str(_value(item, "name", "Товар"))[:180])
                    transaction = _value(deal, "transaction")
                    amount = _value(transaction, "value")
                    status = _enum_text(_value(deal, "status"))
                    event_type = _enum_text(_value(event, "type"))
                    raw = _value(event, "raw", {}) or {}
                    if "NEW_DEAL" in event_type:
                        await notify_once(
                            bot, f"new_order:{deal_id}", "new_order",
                            f"🛒 <b>Новый заказ на Playerok</b>\n\nТовар: {title}\nСумма: {html.escape(money(amount))}\nСделка: <code>{html.escape(str(deal_id))}</code>",
                            deal_id=deal_id, item_id=_value(item, "id"), title=title, amount=amount, status=status)
                    if ("DEAL_UPDATED" in event_type and any(x in status for x in ("CONFIRM", "COMPLET", "FINISH", "CLOSED", "SUCCESS"))):
                        await notify_once(
                            bot, f"completed:{deal_id}", "completed",
                            f"✅ <b>Покупатель подтвердил получение / сделка завершена</b>\n\nТовар: {title}\nСтатус: {html.escape(status)}",
                            deal_id=deal_id, item_id=_value(item, "id"), title=title, amount=amount, status=status)
                    review = _deal_review(deal, raw)
                    if review:
                        review_id = _value(review, "id") or hashlib.sha256(str(_value(review, "text", "")).encode("utf-8")).hexdigest()[:16]
                        rating = _value(review, "rating", "—")
                        review_text = str(_value(review, "text", "") or "Без текста")[:700]
                        safe_review = html.escape(review_text)
                        await notify_once(
                            bot, f"review:{deal_id}:{review_id}", "review",
                            f"⭐ <b>Новый отзыв на Playerok</b>\n\nТовар: {title}\nОценка: <b>{html.escape(str(rating))}</b>\nОтзыв: {safe_review}",
                            deal_id=deal_id, item_id=_value(item, "id"), title=title, amount=amount, status=status, details=review_text)

                for event_type in event_types:
                    listener.on(event_type)(on_deal)
                log.info("Playerok deal listener started; source=%s; events=%s",
                         "email" if key == EMAIL_SESSION else "api-key", [str(e) for e in event_types])
                run = asyncio.create_task(listener.run())
                try:
                    # После входа или отключения слушатель пересоздаётся с новым доступом.
                    while not run.done() and get_key(uid) == key:
                        await asyncio.wait({run}, timeout=5)
                    if run.done():
                        run.result()
                finally:
                    run.cancel()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Playerok deal listener failed; retrying")
        await asyncio.sleep(15)

async def listing_monitor_worker(bot: Bot, uid: int):
    """Compare active listing snapshots and report changes without editing listings."""
    seeded = False
    audited = False
    while True:
        try:
            if setting("listing_monitor_enabled", "1") == "1":
                key = get_key(uid)
                if key:
                    if not audited:
                        audited = True
                        try:
                            await log_listing_audit(key, uid)
                        except Exception:
                            log.exception("Listing audit failed")
                    products = await get_my_items(key, uid)
                    current = {}
                    for item in products:
                        item_id = str(_value(item, "id", "") or "")
                        if not item_id: continue
                        current[item_id] = {
                            "name": str(_value(item, "name", "Без названия"))[:250],
                            "price": str(_value(item, "price", "")),
                            "status": _enum_text(_value(item, "status", "APPROVED")) or "APPROVED",
                        }
                    with db() as conn:
                        old_rows = conn.execute("SELECT item_id,name,price,status FROM user_listing_snapshots WHERE telegram_id=?", (uid,)).fetchall()
                        old = {r[0]: {"name": r[1], "price": r[2], "status": r[3]} for r in old_rows}
                    if not seeded and not old:
                        with db() as conn:
                            for iid, data in current.items():
                                conn.execute("INSERT OR REPLACE INTO user_listing_snapshots VALUES(?,?,?,?,?,?)",
                                             (uid, iid, data["name"], data["price"], data["status"], datetime.now(timezone.utc).timestamp()))
                            conn.commit()
                        seeded = True
                    else:
                        for iid, data in current.items():
                            before = old.get(iid)
                            if before is None:
                                await notify_once(bot, f"listing_new:{iid}", "listing_change",
                                    f"📦 <b>Новое активное объявление</b>\n{html.escape(data['name'])}\nЦена: {html.escape(data['price'])} ₽",
                                    item_id=iid, title=data["name"], status=data["status"])
                            elif before["name"] != data["name"] or before["price"] != data["price"] or before["status"] != data["status"]:
                                await notify_once(bot, f"listing_update:{iid}:{data['price']}:{data['status']}", "listing_change",
                                    f"🔔 <b>Изменилось объявление</b>\n{html.escape(before['name'])} → {html.escape(data['name'])}\nЦена: {html.escape(before['price'])} → {html.escape(data['price'])} ₽\nСтатус: {html.escape(before['status'])} → {html.escape(data['status'])}",
                                    item_id=iid, title=data["name"], status=data["status"])
                            with db() as conn:
                                conn.execute("INSERT OR REPLACE INTO user_listing_snapshots VALUES(?,?,?,?,?,?)",
                                             (uid, iid, data["name"], data["price"], data["status"], datetime.now(timezone.utc).timestamp()))
                                conn.commit()
                        for iid, before in old.items():
                            if iid not in current and before["status"] != "NOT_ACTIVE":
                                await notify_once(bot, f"listing_inactive:{iid}", "listing_change",
                                    f"⚠️ <b>Объявление больше не активно</b>\n{html.escape(before['name'])}",
                                    item_id=iid, title=before["name"], status="NOT_ACTIVE")
                                with db() as conn:
                                    conn.execute("UPDATE user_listing_snapshots SET status='NOT_ACTIVE', seen_at=? WHERE telegram_id=? AND item_id=?",
                                                 (datetime.now(timezone.utc).timestamp(), uid, iid))
                                    conn.commit()
                        seeded = True
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Listing monitor failed")
        await asyncio.sleep(600)

async def review_poll_worker(bot: Bot, uid: int):
    """Fallback review detection by inspecting recent outgoing deals when review data is exposed."""
    while True:
        delay = 600
        try:
            if setting("deal_notifications_enabled", "1") == "1":
                key = get_key(uid)
                if key:
                    async with open_account(key, uid) as acc:
                        page = await search_sales(acc, 30)
                        log.info("Sales query OK: %s deals, directions=%s", len(page),
                                 dict(Counter(_enum_text(_value(d, "direction")) for d in page)))
                        for deal in page:
                            review = _value(deal, "review") or _value(deal, "testimonial")
                            deal_id = _value(deal, "id")
                            if not review or not deal_id:
                                continue
                            item = _value(deal, "item")
                            title = html.escape(str(_value(item, "name", "Товар"))[:180])
                            review_id = _value(review, "id") or hashlib.sha256(str(_value(review, "text", "")).encode("utf-8")).hexdigest()[:16]
                            rating = _value(review, "rating", "—")
                            review_text = str(_value(review, "text", "") or "Без текста")[:700]
                            await notify_once(
                                bot, f"review:{deal_id}:{review_id}", "review",
                                f"⭐ <b>Новый отзыв на Playerok</b>\n\nТовар: {title}\nОценка: <b>{html.escape(str(rating))}</b>\nОтзыв: {html.escape(review_text)}",
                                deal_id=deal_id, item_id=_value(item, "id"), title=title,
                                status=_enum_text(_value(deal, "status")), details=review_text)
        except asyncio.CancelledError:
            raise
        except ForbiddenError as exc:
            # Площадка запретила запрос: не долбим её повторами каждые 10 минут.
            log.warning("Sales query forbidden: url=%s status=%s message=%s",
                        exc.url, exc.status_code, exc.message)
            delay = 6 * 3600
        except Exception as exc:
            # Some Playerok accounts/API permissions may not expose the sales list.
            log.warning("Review polling unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(delay)

async def daily_stats_worker(bot: Bot, uid: int):
    """Send one UTC daily summary and persist the last sent date."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            report_date = now.strftime("%Y-%m-%d")
            if setting("daily_stats_enabled", "1") == "1" and now.hour >= 20 and setting("last_daily_stats_date", "") != report_date:
                start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                with db() as conn:
                    rows = conn.execute(
                        "SELECT kind,COUNT(*),COALESCE(SUM(amount),0) FROM user_activity_events WHERE telegram_id=? AND created_at>=? GROUP BY kind",
                        (uid, start)
                    ).fetchall()
                data = {str(k):(int(n),float(total or 0)) for k,n,total in rows}
                msg = (
                    f"📊 <b>Ежедневная статистика · {now.strftime('%d.%m.%Y')} UTC</b>\n\n"
                    f"🛒 Новые заказы: <b>{data.get('new_order',(0,0))[0]}</b>\n"
                    f"✅ Завершённые сделки: <b>{data.get('completed',(0,0))[0]}</b>\n"
                    f"⭐ Отзывы: <b>{data.get('review',(0,0))[0]}</b>\n"
                    f"📦 Изменения объявлений: <b>{data.get('listing_change',(0,0))[0]}</b>\n"
                    f"💰 Сумма новых заказов: <b>{money(data.get('new_order',(0,0))[1])}</b>"
                )
                await bot.send_message(uid, msg, parse_mode="HTML")
                set_setting("last_daily_stats_date", report_date)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Daily statistics worker failed")
        await asyncio.sleep(60)

def sync_bundled_plugins():
    """Копировать плагины из репозитория в том, когда файл в репозитории изменился.

    Прежняя копия сохраняется рядом как *.py.bak (такие файлы не загружаются).
    Плагин, загруженный через Telegram, не трогается, пока не изменится версия в репозитории.
    """
    for sample in BUNDLED_PLUGIN_DIR.glob("*.py"):
        if sample.name == "__init__.py":
            continue
        digest = hashlib.sha256(sample.read_bytes()).hexdigest()
        marker = f"bundled_plugin_sha:{sample.name}"
        target = PLUGIN_DIR / sample.name
        if target.exists():
            if setting(marker, "") == digest:
                continue
            if target.read_bytes() != sample.read_bytes():
                shutil.copy2(target, target.with_name(target.name + ".bak"))
                log.info("Updating bundled plugin %s (old copy saved as .bak)", sample.name)
        shutil.copy2(sample, target)
        set_setting(marker, digest)


async def load_plugins(dp, services):
    global plugin_services
    plugin_services = services
    plugin_registry.clear()
    plugin_modules.clear()

    for path in sorted(PLUGIN_DIR.glob("*.py")):
        if path.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                f"user_plugin_{path.stem}", path
            )
            if spec is None or spec.loader is None:
                raise ImportError("cannot create plugin import spec")

            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            setup = getattr(module, "setup", None)
            if not callable(setup):
                raise ValueError("plugin must export setup(dp, services)")

            result = setup(dp, services)
            if inspect.isawaitable(result):
                await result
            plugin_registry[plugin_key(path.name)] = module
            plugin_modules.append(path.name)
            log.info("Loaded plugin: %s", path.name)
        except Exception:
            log.exception("Plugin load failed: %s", path.name)


def _spawn_user_task(uid, factory):
    async def runner():
        token = CURRENT_UID.set(uid)
        try:
            await factory()
        finally:
            CURRENT_UID.reset(token)
    return asyncio.create_task(runner())

def start_user_workers(uid, bot):
    if not get_key(uid):
        return
    existing = user_worker_tasks.get(uid, [])
    if existing and any(not task.done() for task in existing):
        return
    user_worker_tasks[uid] = [
        _spawn_user_task(uid, lambda: account_events_worker(bot, uid)),
        _spawn_user_task(uid, lambda: listing_monitor_worker(bot, uid)),
        _spawn_user_task(uid, lambda: review_poll_worker(bot, uid)),
        _spawn_user_task(uid, lambda: daily_stats_worker(bot, uid)),
        _spawn_user_task(uid, lambda: raise_reminder_worker(bot, uid)),
    ]

async def main():
    if not BOT_TOKEN: raise RuntimeError("Set BOT_TOKEN in Railway Variables")
    if not ADMIN_ID: raise RuntimeError("Set ADMIN_TELEGRAM_ID in Railway Variables")
    if not FERNET_KEY: raise RuntimeError("Set FERNET_KEY in Railway Variables")
    db().close()
    bot = Bot(BOT_TOKEN)
    services = Services(bot)

    async def session_expired(uid, username):
        await bot.send_message(
            uid, "⚠️ Email-сессия Playerok истекла. Нажми «📧 Вход по email» и войди заново.",
            reply_markup=menu(uid))

    sessions.on_expired = session_expired
    sync_bundled_plugins()
    await load_plugins(dp, services)
    for uid in connected_user_ids():
        start_user_workers(uid, bot)
        if setting("autoresponder", "0", uid=uid) == "1":
            token = CURRENT_UID.set(uid)
            try: start_autoresponder(uid, bot)
            finally: CURRENT_UID.reset(token)
    try:
        me = await bot.get_me()
        log.info("Started @%s; plugins=%s; database=%s", me.username, plugin_modules, DB_PATH)
        await dp.start_polling(bot)
    finally:
        all_workers = [task for group in user_worker_tasks.values() for task in group]
        all_workers += list(autoresponder_tasks.values())
        for task in all_workers:
            task.cancel()
        if all_workers:
            await asyncio.gather(*all_workers, return_exceptions=True)
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
