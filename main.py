import asyncio, importlib.util, logging, os, sqlite3, shutil, html
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken
from PlayerokAPI import Account, EventType, MessageEvent
from PlayerokAPI.types import Page, ItemProfile
import json, secrets, time, hmac, uuid
from datetime import datetime, timedelta, timezone
from aiohttp import web, ClientSession, ClientTimeout

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("playerok-universal")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
PLATEGA_MERCHANT_ID = os.getenv("PLATEGA_MERCHANT_ID", "").strip()
PLATEGA_SECRET = os.getenv("PLATEGA_SECRET", "").strip()
PLATEGA_API_BASE = os.getenv("PLATEGA_API_BASE", "https://api.eu.payplatform.cc").rstrip("/")
WEBHOOK_PORT = int(os.getenv("PORT", os.getenv("WEBHOOK_PORT", "8080")))
DB_PATH = os.getenv("DB_PATH", "/data/playerok_universal.sqlite3")
PLUGIN_DIR = Path(os.getenv("PLUGIN_DIR", "/data/plugins"))
PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
_bundled_plugins = Path(__file__).parent / "plugins"
for _sample in _bundled_plugins.glob("*.py"):
    if _sample.name != "__init__.py" and not (PLUGIN_DIR / _sample.name).exists():
        shutil.copy2(_sample, PLUGIN_DIR / _sample.name)
dp = Dispatcher()
waiting_key = set()
plugin_modules = []
autoresponder_tasks = {}
bot_instance = None

def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.execute("""CREATE TABLE IF NOT EXISTS account(
        telegram_id INTEGER PRIMARY KEY, encrypted_key BLOB NOT NULL, username TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings(
        name TEXT PRIMARY KEY, value TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS subscriptions(
        telegram_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS payments(
        order_id TEXT PRIMARY KEY, transaction_id TEXT UNIQUE, telegram_id INTEGER NOT NULL,
        plan_days INTEGER NOT NULL, amount INTEGER NOT NULL, payment_method INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'CREATING', activated_at INTEGER, created_at INTEGER NOT NULL)""")
    c.commit()
    return c

def cipher():
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY is not configured")
    return Fernet(FERNET_KEY.encode())

def is_admin(uid): return bool(ADMIN_ID and uid == ADMIN_ID)

def subscription_expiry(uid):
    with db() as c:
        row = c.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
    return int(row[0]) if row else 0

def has_access(uid):
    return is_admin(uid) or subscription_expiry(uid) > int(time.time())

def subscription_text(uid):
    if is_admin(uid):
        return "👑 Администратор: полный доступ без ограничений."
    expiry = subscription_expiry(uid)
    if expiry <= int(time.time()):
        return "❌ Подписка не активна. Выберите тариф, чтобы открыть функции бота."
    dt = datetime.fromtimestamp(expiry, timezone.utc).astimezone()
    left = max(0, (expiry - int(time.time()) + 86399) // 86400)
    return f"🟢 Подписка активна до {dt:%d.%m.%Y %H:%M} (ещё {left} дн.)."

def purchase_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 14 дней — 149 ₽", callback_data="plan:14")
    kb.button(text="💎 30 дней — 299 ₽", callback_data="plan:30")
    kb.button(text="👤 Моя подписка", callback_data="my_subscription")
    kb.adjust(1)
    return kb.as_markup()

def payment_methods_keyboard(days):
    kb = InlineKeyboardBuilder()
    kb.button(text="🏦 СБП", callback_data=f"pay:{days}:2")
    kb.button(text="💳 Банковская карта", callback_data=f"pay:{days}:11")
    kb.button(text="⬅️ Назад", callback_data="buy")
    kb.adjust(1)
    return kb.as_markup()

def record_order(uid, days, amount, method, order_id):
    with db() as c:
        c.execute("INSERT INTO payments(order_id,telegram_id,plan_days,amount,payment_method,status,created_at) VALUES(?,?,?,?,?,'CREATING',?)",
                  (order_id, uid, days, amount, method, int(time.time())))
        c.commit()

async def create_platega_payment(uid, days, method, username):
    if not PLATEGA_MERCHANT_ID or not PLATEGA_SECRET:
        raise RuntimeError("Platega credentials are not configured")
    amount = {14: 149, 30: 299}[days]
    order_id = str(uuid.uuid4())
    record_order(uid, days, amount, method, order_id)
    body = {
        "paymentMethod": method,
        "paymentDetails": {"amount": amount, "currency": "RUB"},
        "description": f"Playerok Universal — подписка на {days} дней",
        "return": "https://t.me/",
        "failedUrl": "https://t.me/",
        "payload": order_id,
        "metadata": {"userId": str(uid), "userName": username or str(uid), "user_email": f"{uid}@telegram.org"}
    }
    headers = {"X-MerchantId": PLATEGA_MERCHANT_ID, "X-Secret": PLATEGA_SECRET, "Content-Type": "application/json"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as session:
            async with session.post(PLATEGA_API_BASE + "/transaction/process", json=body, headers=headers) as response:
                data = await response.json(content_type=None)
                if response.status not in (200, 201):
                    raise RuntimeError(f"Platega HTTP {response.status}: {data.get('message', 'payment request rejected') if isinstance(data, dict) else 'payment request rejected'}")
        transaction_id = data.get("transactionId") or data.get("id")
        redirect = data.get("redirect")
        if not transaction_id or not redirect:
            raise RuntimeError("Platega response is missing transactionId or redirect")
        with db() as c:
            c.execute("UPDATE payments SET transaction_id=?,status=? WHERE order_id=?",
                      (str(transaction_id), str(data.get("status", "PENDING")), order_id))
            c.commit()
        return redirect, amount
    except Exception:
        with db() as c:
            c.execute("UPDATE payments SET status='CREATE_FAILED' WHERE order_id=?", (order_id,))
            c.commit()
        raise

async def fetch_platega_transaction(transaction_id):
    """Fetch final transaction state directly from Platega before granting access."""
    headers = {"X-MerchantId": PLATEGA_MERCHANT_ID, "X-Secret": PLATEGA_SECRET}
    async with ClientSession(timeout=ClientTimeout(total=20)) as session:
        async with session.get(
            f"{PLATEGA_API_BASE}/transaction/{transaction_id}", headers=headers
        ) as response:
            data = await response.json(content_type=None)
            if response.status != 200 or not isinstance(data, dict):
                raise RuntimeError(f"Platega status lookup failed: HTTP {response.status}")
            return data

async def platega_callback(request):
    # Platega checks callback reachability by POSTing an empty object.
    try:
        probe = await request.json()
    except Exception:
        probe = {}
    if not probe:
        return web.Response(status=200, text="OK")
    merchant = request.headers.get("X-MerchantId", "")
    secret = request.headers.get("X-Secret", "")
    if not (hmac.compare_digest(merchant, PLATEGA_MERCHANT_ID) and hmac.compare_digest(secret, PLATEGA_SECRET)):
        raise web.HTTPUnauthorized()
    try:
        payload = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="invalid json")
    payment_id = str(payload.get("id") or "")
    order_id = str(payload.get("payload") or "")
    callback_status = str(payload.get("status") or "").upper()
    if not payment_id or not order_id:
        raise web.HTTPBadRequest(text="missing payment id or order payload")
    # Never activate from callback body alone: re-read transaction from Platega.
    try:
        verified = await fetch_platega_transaction(payment_id)
    except Exception:
        log.exception("Could not verify Platega transaction %s", payment_id)
        raise web.HTTPBadGateway(text="transaction verification unavailable")
    status = str(verified.get("status") or "").upper()
    if status != callback_status:
        raise web.HTTPBadRequest(text="callback status mismatch")
    if str(verified.get("payload") or "") != order_id:
        raise web.HTTPBadRequest(text="transaction payload mismatch")
    notify_uid = None
    notify_text = None
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT telegram_id,plan_days,amount,payment_method,activated_at FROM payments WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="unknown order")
        uid, days, amount, method, activated_at = row
        details = verified.get("paymentDetails") or {}
        if not isinstance(details, dict):
            raise web.HTTPBadRequest(text="unexpected verified payment details")
        try:
            got_amount = float(details.get("amount"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="invalid verified amount")
        if abs(got_amount - float(amount)) > 0.001 or str(details.get("currency", "")).upper() != "RUB":
            raise web.HTTPBadRequest(text="verified payment amount or currency mismatch")
        callback_method = payload.get("paymentMethod")
        if callback_method is not None and int(callback_method) != int(method):
            raise web.HTTPBadRequest(text="payment method mismatch")
        existing = c.execute("SELECT transaction_id FROM payments WHERE order_id=?", (order_id,)).fetchone()
        if existing and existing[0] and str(existing[0]) != payment_id:
            raise web.HTTPBadRequest(text="transaction id mismatch")
        c.execute("UPDATE payments SET transaction_id=COALESCE(transaction_id,?),status=? WHERE order_id=?",
                  (payment_id, status, order_id))
        if status == "CONFIRMED" and activated_at is None:
            current = c.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
            start_at = max(int(time.time()), int(current[0]) if current else 0)
            expires = start_at + int(days) * 86400
            c.execute("INSERT INTO subscriptions(telegram_id,expires_at) VALUES(?,?) ON CONFLICT(telegram_id) DO UPDATE SET expires_at=excluded.expires_at", (uid, expires))
            c.execute("UPDATE payments SET activated_at=? WHERE order_id=? AND activated_at IS NULL", (int(time.time()), order_id))
            notify_uid = uid
            dt = datetime.fromtimestamp(expires, timezone.utc).astimezone()
            notify_text = (
                f"✅ Оплата подтверждена! Подписка Playerok Universal активирована на {days} дней.\n"
                f"Действует до: {dt:%d.%m.%Y %H:%M}.\n"
                "Теперь отправьте /start и подключите свой API-ключ Playerok."
            )
        c.commit()
    if notify_uid and bot_instance:
        try:
            await bot_instance.send_message(notify_uid, notify_text)
        except Exception:
            log.exception("Could not notify buyer about activated subscription")
    return web.Response(status=200, text="OK")

async def start_payment_webserver():
    app = web.Application(client_max_size=64 * 1024)
    app.router.add_post("/platega/callback", platega_callback)
    app.router.add_get("/health", lambda request: web.json_response({"status": "ok"}))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEBHOOK_PORT)
    await site.start()
    log.info("Payment callback server listening on port %s", WEBHOOK_PORT)
    return runner

def get_key(uid):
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
    key = f"user:{uid}:{name}" if uid is not None else name
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE name=?", (key,)).fetchone()
    return row[0] if row else default

def set_setting(name, value, uid=None):
    key = f"user:{uid}:{name}" if uid is not None else name
    with db() as c:
        c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                  (key, str(value)))
        c.commit()

class Services:
    def __init__(self, bot): self.bot = bot
    async def account(self, uid):
        key = get_key(uid)
        if not key: raise RuntimeError("Playerok account is not connected")
        return Account(api_key=key)
    def setting(self, name, default="0"): return setting(name, default)
    def set_setting(self, name, value): set_setting(name, value)
    def is_admin(self, uid): return is_admin(uid)

def money(v):
    if v is None: return "—"
    try: return f"{float(v):,.2f} ₽".replace(",", " ")
    except (TypeError, ValueError): return str(v)

def menu():
    kb = InlineKeyboardBuilder()
    for title, data in [
        ("👤 Профиль и баланс", "profile"), ("🧾 Продажи", "sales"),
        ("📦 Мои объявления", "items"), ("🤖 Автоматизация", "settings"),
        ("🧩 Python-плагины", "plugins"), ("💎 Моя подписка", "my_subscription"),
        ("🛒 Купить подписку", "buy"), ("🔑 Подключить / сменить ключ", "connect"),
        ("🔌 Отключить аккаунт", "disconnect")
    ]: kb.button(text=title, callback_data=data)
    kb.adjust(2, 2, 2, 2, 1)
    return kb.as_markup()

async def fetch_profile(key):
    """Получить профиль через авторизованный GraphQL."""
    async with Account(api_key=key) as acc:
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


async def get_my_items_from_account(acc):
    """Получить только активные объявления аккаунта через авторизованный GraphQL."""
    user_id = await get_authenticated_viewer_id(acc)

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
                "filter": {"userId": user_id, "status": "APPROVED"},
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

    # Fail closed: показываем только явно подтверждённый APPROVED.
    unique = {}
    for item in result:
        item_id = getattr(item, "id", None)
        status = getattr(item, "status", None)
        status_value = (
            getattr(status, "value", None)
            or getattr(status, "name", None)
            or str(status or "")
        ).upper()
        if item_id and status_value == "APPROVED":
            unique[str(item_id)] = item
    return list(unique.values())

def selected_item_ids(uid=None):
    try:
        return set(json.loads(setting("selected_item_ids", "[]", uid)))
    except Exception:
        return set()

def save_selected_item_ids(ids, uid=None):
    set_setting("selected_item_ids", json.dumps(sorted(ids)), uid)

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

async def get_my_items(api_key):
    async with Account(api_key=api_key) as acc:
        items = await get_my_items_from_account(acc)
        log.info("Loaded %s own Playerok listings", len(items))
        return items

@dp.message(CommandStart())
async def start(m: Message):
    uid = m.from_user.id
    if not has_access(uid):
        await m.answer("👋 Добро пожаловать в Playerok Universal!\n\nДля доступа к функциям выберите подписку:\n• 14 дней — 149 ₽\n• 30 дней — 299 ₽", reply_markup=purchase_keyboard())
        return
    try:
        key = get_key(m.from_user.id)
        if key:
            p = await fetch_profile(key)
            await m.answer(f"🟢 Playerok подключён: <b>{p['username']}</b>\n\n{subscription_text(uid)}", reply_markup=menu(), parse_mode="HTML")
            return
    except Exception: log.exception("Startup profile check failed")
    await m.answer("👋 Playerok Universal\n\n" + subscription_text(uid) + "\nПодключи API-ключ Playerok. Ключ хранится зашифрованным.", reply_markup=menu())

@dp.callback_query(F.data == "buy")
async def buy(c: CallbackQuery):
    await c.answer()
    await c.message.answer("💎 Выберите срок подписки Playerok Universal:", reply_markup=purchase_keyboard())

@dp.callback_query(F.data == "my_subscription")
async def my_subscription(c: CallbackQuery):
    await c.answer()
    await c.message.answer("💎 <b>Моя подписка</b>\n" + subscription_text(c.from_user.id), parse_mode="HTML", reply_markup=purchase_keyboard())

@dp.callback_query(F.data.startswith("plan:"))
async def choose_plan(c: CallbackQuery):
    try:
        days = int(c.data.split(":", 1)[1])
        if days not in (14, 30): raise ValueError
    except Exception:
        return await c.answer("Неизвестный тариф", show_alert=True)
    await c.answer()
    price = {14: 149, 30: 299}[days]
    await c.message.answer(f"Тариф на {days} дней — {price} ₽.\nВыберите способ оплаты:", reply_markup=payment_methods_keyboard(days))

@dp.callback_query(F.data.startswith("pay:"))
async def pay_subscription(c: CallbackQuery):
    try:
        _, days_raw, method_raw = c.data.split(":")
        days, method = int(days_raw), int(method_raw)
        if days not in (14, 30) or method not in (2, 11): raise ValueError
    except Exception:
        return await c.answer("Некорректный выбор оплаты", show_alert=True)
    await c.answer("Создаю платёж…")
    try:
        redirect, amount = await create_platega_payment(c.from_user.id, days, method, c.from_user.username)
        kb = InlineKeyboardBuilder()
        kb.button(text="💳 Перейти к оплате", url=redirect)
        kb.adjust(1)
        method_name = "СБП" if method == 2 else "банковская карта"
        await c.message.answer(f"Счёт создан: {amount} ₽, {days} дней.\nСпособ оплаты: {method_name}.\nПосле оплаты доступ включится автоматически после подтверждения Platega.", reply_markup=kb.as_markup())
    except Exception as exc:
        log.exception("Platega payment creation failed")
        await c.message.answer(f"Не удалось создать платёж ({type(exc).__name__}). Попробуйте позже или обратитесь к администратору.")

@dp.callback_query(F.data == "connect")
async def connect(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    waiting_key.add(c.from_user.id)
    await c.message.answer("Отправь API-ключ Playerok сюда в личный чат. Сообщение с ключом будет удалено.")
    await c.answer()

@dp.message(F.text, lambda m: m.from_user is not None and m.from_user.id in waiting_key)
async def key_receiver(m: Message):
    uid = m.from_user.id
    if uid not in waiting_key or not has_access(uid): return
    waiting_key.discard(uid)
    key = (m.text or "").strip()
    try: await m.delete()
    except Exception: log.warning("Could not delete API key message")
    try:
        p = await fetch_profile(key)
        save_key(uid, key, p["username"])
        await m.answer(f"🟢 Подключено: <b>{p['username']}</b>", reply_markup=menu(), parse_mode="HTML")
    except Exception:
        log.exception("Playerok API-key validation failed")
        await m.answer("Не удалось проверить ключ. Проверь его срок действия и доступ API.", reply_markup=menu())

@dp.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    try:
        p = await fetch_profile(get_key(c.from_user.id))
        await c.message.answer(
            f"👤 <b>{p['username']}</b>\nДоступно: <b>{money(p['available'])}</b>\n"
            f"Заморожено: <b>{money(p['frozen'])}</b>\nОжидает: <b>{money(p['pending'])}</b>\n"
            f"Рейтинг: {p['rating'] if p['rating'] is not None else '—'}",
            parse_mode="HTML", reply_markup=menu())
        await c.answer()
    except Exception:
        log.exception("Profile/balance failed")
        await c.message.answer("Не удалось получить профиль или баланс. Подробность — в Railway Logs.", reply_markup=menu())
        await c.answer("Ошибка API")

@dp.callback_query(F.data == "sales")
async def sales(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    try:
        async with Account(api_key=get_key(c.from_user.id)) as acc:
            from PlayerokAPI.enums import ItemDealDirection
            page = await acc.deals.search(
                filter={"direction": ItemDealDirection.OUT.value},
                first=10,
            )
            rows = []
            for deal in page:
                item = getattr(deal, "item", None)
                transaction = getattr(deal, "transaction", None)
                item_name = html.escape(str(getattr(item, "name", "Товар")))
                deal_status = html.escape(str(getattr(deal, "status", "?")))
                price = getattr(transaction, "value", None)
                rows.append(f"• {item_name} — {deal_status} — {money(price)}")
        await c.message.answer("<b>Последние продажи</b>\n" + ("\n".join(rows) if rows else "Продаж пока нет."), parse_mode="HTML", reply_markup=menu())
        await c.answer()
    except Exception as exc:
        log.exception("Sales request failed")
        error_text = str(exc)
        if "403" in error_text or "Forbidden" in type(exc).__name__:
            message = (
                "Playerok отклонил запрос раздела «Мои продажи» (HTTP 403). "
                "Вызов acc.deals.search() с направлением OUT не получил доступ от площадки. "
                "Список не подменён пустым: проверь доступ API-ключа к продажам "
                "или обратись в поддержку Playerok. Обходить ограничение нельзя."
            )
        else:
            message = (
                f"Не удалось загрузить продажи ({type(exc).__name__}). "
                "Список не подменён пустым; подробность доступна в Railway Logs."
            )
        await c.message.answer(message, reply_markup=menu())
        await c.answer("Ошибка")

@dp.callback_query(F.data == "home")
async def go_home(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    await c.message.answer("Главное меню Playerok Universal", reply_markup=menu())
    await c.answer()

@dp.callback_query(F.data == "items")
async def items_list(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала оформите подписку", show_alert=True)
    await c.answer("Загружаю объявления…")
    try:
        products = await get_my_items(get_key(c.from_user.id))
        selected = selected_item_ids(c.from_user.id)
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(selected, c.from_user.id)
        lines = [f"Отмечено: <b>{len(selected)}</b> из {len(products)} показанных товаров.",
                 "Объявления загружены автоматически из аккаунта Playerok.",
                 "Нажми на товар, чтобы выбрать его или снять выбор.",
                 "Ручной ввод ID не нужен."]
        await c.message.answer("📦 <b>Мои объявления</b>\n\n" + "\n".join(lines),
                               parse_mode="HTML", reply_markup=item_keyboard(products, selected))
    except Exception as exc:
        log.exception("Items list failed")
        await c.message.answer(
            f"Не удалось загрузить товары ({type(exc).__name__}). Подробности — в Railway Logs.",
            reply_markup=menu())

@dp.callback_query(F.data.startswith("itemtoggle:"))
async def toggle_item(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    item_id = c.data.split(":", 1)[1]
    selected = selected_item_ids(c.from_user.id)
    if item_id in selected:
        selected.remove(item_id)
        message = "Товар убран из списка"
    else:
        selected.add(item_id)
        message = "Товар добавлен в список"
    save_selected_item_ids(selected, c.from_user.id)
    await c.answer(message)
    try:
        products = await get_my_items(get_key(c.from_user.id))
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(selected, c.from_user.id)
        await c.message.edit_reply_markup(reply_markup=item_keyboard(products, selected))
    except Exception:
        log.exception("Item selection refresh failed")

@dp.callback_query(F.data == "raise_selected")
async def raise_selected_info(c: CallbackQuery):
    if not has_access(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    await c.answer()
    await c.message.answer(
        "ℹ️ Список объявлений загружается автоматически.\n\n"
        "Поднятие пока отключено: повторная публикация и повышение приоритета — разные операции. "
        "Платное повышение не запускается без выбора тарифа и отдельного подтверждения.",
        reply_markup=menu(),
    )

@dp.callback_query(F.data == "plugins")
async def plugins(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    names = sorted(p.name for p in PLUGIN_DIR.glob("*.py") if p.name != "__init__.py")
    await c.message.answer("🧩 <b>Python-плагины</b>\n" +
        ("\n".join("• "+n for n in names) if names else "Пока нет загруженных плагинов.") +
        "\n\nОтправь файл .py документом. ZIP, .txt, .js и другие форматы не принимаются.\n"
        "Python-плагин выполняет код с правами бота. Загружай только свой проверенный код.",
        parse_mode="HTML", reply_markup=menu())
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
    while setting("autoresponder", "0", uid) == "1":
        try:
            key = get_key(uid)
            if not key:
                log.warning("Auto-responder stopped: Playerok account is disconnected")
                break
            async with Account(api_key=key) as acc:
                viewer_id = await get_authenticated_viewer_id(acc)
                listener = acc.listener(events=[EventType.NEW_MESSAGE])

                @listener.on(EventType.NEW_MESSAGE)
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

                log.info("Auto-responder listener started for Telegram admin %s", uid)
                await listener.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Auto-responder listener failed; retrying in 10 seconds")
        if setting("autoresponder", "0", uid) != "1":
            break
        await asyncio.sleep(10)
    autoresponder_tasks.pop(uid, None)

def start_autoresponder(uid: int, bot: Bot):
    task = autoresponder_tasks.get(uid)
    if task is None or task.done():
        autoresponder_tasks[uid] = asyncio.create_task(autoresponder_worker(uid, bot))

@dp.callback_query(F.data == "settings")
async def settings(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    ar = setting("autoresponder", "0", c.from_user.id) == "1"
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
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    enabled = setting("autoresponder", "0", c.from_user.id) != "1"
    set_setting("autoresponder", "1" if enabled else "0", c.from_user.id)
    task = autoresponder_tasks.get(c.from_user.id)
    if enabled:
        if not get_key(c.from_user.id):
            set_setting("autoresponder", "0", c.from_user.id)
            return await c.answer("Сначала подключи Playerok", show_alert=True)
        start_autoresponder(c.from_user.id, bot)
        await c.answer("Автоответчик включён")
    else:
        if task and not task.done():
            task.cancel()
        await c.answer("Автоответчик выключен")
    ar = setting("autoresponder", "0", c.from_user.id) == "1"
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
    if not has_access(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    task = autoresponder_tasks.get(c.from_user.id)
    if task and not task.done():
        task.cancel()
    set_setting("autoresponder", "0")
    with db() as conn:
        conn.execute("DELETE FROM account WHERE telegram_id=?", (c.from_user.id,))
        conn.commit()
    await c.message.answer("Аккаунт отключён.", reply_markup=menu())
    await c.answer()

def load_plugins(dp, services):
    for path in sorted(PLUGIN_DIR.glob("*.py")):
        if path.name.startswith("_"): continue
        try:
            spec = importlib.util.spec_from_file_location(f"user_plugin_{path.stem}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            setup = getattr(module, "setup", None)
            if not callable(setup): raise ValueError("plugin must export setup(dp, services)")
            setup(dp, services)
            plugin_modules.append(path.name)
            log.info("Loaded plugin: %s", path.name)
        except Exception:
            log.exception("Plugin load failed: %s", path.name)

async def main():
    global bot_instance
    if not BOT_TOKEN: raise RuntimeError("Set BOT_TOKEN in Railway Variables")
    if not ADMIN_ID: raise RuntimeError("Set ADMIN_TELEGRAM_ID in Railway Variables")
    if not FERNET_KEY: raise RuntimeError("Set FERNET_KEY in Railway Variables")
    db().close()
    bot = Bot(BOT_TOKEN)
    bot_instance = bot
    web_runner = await start_payment_webserver()
    services = Services(bot)
    load_plugins(dp, services)
    if ADMIN_ID and setting("autoresponder", "0", ADMIN_ID) == "1" and get_key(ADMIN_ID):
        start_autoresponder(ADMIN_ID, bot)
    try:
        me = await bot.get_me()
        log.info("Started @%s; plugins=%s", me.username, plugin_modules)
        await dp.start_polling(bot)
    finally:
        await web_runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
