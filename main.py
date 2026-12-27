import asyncio, importlib.util, logging, os, sqlite3, shutil, html
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken
from PlayerokAPI import Account, EventType, MessageEvent
from PlayerokAPI.types import Page, ItemProfile
import json
from datetime import datetime, timedelta, timezone
import aiohttp
from decimal import Decimal, InvalidOperation

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("playerok-universal")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
PLATEGA_MERCHANT_ID = os.getenv("PLATEGA_MERCHANT_ID", "").strip()
PLATEGA_SECRET = os.getenv("PLATEGA_SECRET", "").strip()
PLATEGA_BASE_URL = os.getenv("PLATEGA_BASE_URL", "https://api.eu.payplatform.cc").rstrip("/")
PLATEGA_REDIRECT_URL = os.getenv("PLATEGA_REDIRECT_URL", "https://t.me/").strip()
PLATEGA_FAILED_URL = os.getenv("PLATEGA_FAILED_URL", "https://t.me/").strip()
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

def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=20)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=20000")
    c.execute("""CREATE TABLE IF NOT EXISTS account(
        telegram_id INTEGER PRIMARY KEY, encrypted_key BLOB NOT NULL, username TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings(
        name TEXT PRIMARY KEY, value TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS subscriptions(
        telegram_id INTEGER PRIMARY KEY, expires_at TEXT NOT NULL, plan TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS trial_claims(
        telegram_id INTEGER PRIMARY KEY, claimed_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS payments(
        transaction_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
        days INTEGER NOT NULL, amount INTEGER NOT NULL, method INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING', created_at TEXT NOT NULL,
        activated INTEGER NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS promotion_quotes(
        token TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL, item_id TEXT NOT NULL,
        priority_status_id TEXT NOT NULL, item_name TEXT NOT NULL,
        priority_name TEXT NOT NULL, amount TEXT NOT NULL, period INTEGER,
        created_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'QUOTED')""")
    c.commit()
    return c

def cipher():
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY is not configured")
    return Fernet(FERNET_KEY.encode())

def is_admin(uid): return bool(ADMIN_ID and uid == ADMIN_ID)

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

def setting(name, default="0"):
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    return row[0] if row else default

def set_setting(name, value):
    with db() as c:
        c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                  (name, str(value)))
        c.commit()

def user_setting(uid, name, default="0"):
    return setting(f"user:{uid}:{name}", default)

def set_user_setting(uid, name, value):
    set_setting(f"user:{uid}:{name}", value)

def migrate_legacy_settings():
    """Keep the old single-admin settings when upgrading to per-user settings."""
    if not ADMIN_ID:
        return
    for name in ("autoresponder", "selected_item_ids"):
        old_value = setting(name, "")
        if old_value and user_setting(ADMIN_ID, name, "") == "":
            set_user_setting(ADMIN_ID, name, old_value)

def _utcnow():
    return datetime.now(timezone.utc)

def subscription_status(uid):
    if is_admin(uid):
        return "Администраторский доступ"
    with db() as c:
        row = c.execute("SELECT expires_at, plan FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
    if not row:
        return "не активна"
    try:
        expiry = datetime.fromisoformat(row[0])
    except Exception:
        return "не активна"
    if expiry <= _utcnow():
        return "истекла"
    return f"{row[1]} до {expiry.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M UTC')}"

def has_access(uid):
    if is_admin(uid):
        return True
    with db() as c:
        row = c.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
    if not row:
        return False
    try:
        return datetime.fromisoformat(row[0]) > _utcnow()
    except Exception:
        return False

def activate_subscription(uid, days, plan):
    now = _utcnow()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
        base = now
        if row:
            try:
                current = datetime.fromisoformat(row[0])
                if current > now:
                    base = current
            except Exception:
                pass
        expiry = base + timedelta(days=days)
        c.execute("INSERT INTO subscriptions VALUES(?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET expires_at=excluded.expires_at, plan=excluded.plan, updated_at=excluded.updated_at",
                  (uid, expiry.isoformat(), plan, now.isoformat()))
        c.commit()
    return expiry

def claim_free_trial(uid):
    now = _utcnow()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        already = c.execute("SELECT 1 FROM trial_claims WHERE telegram_id=?", (uid,)).fetchone()
        if already:
            c.rollback()
            return None
        c.execute("INSERT INTO trial_claims VALUES(?,?)", (uid, now.isoformat()))
        row = c.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
        base = now
        if row:
            try:
                current = datetime.fromisoformat(row[0])
                if current > now:
                    base = current
            except Exception:
                pass
        expiry = base + timedelta(days=3)
        c.execute("INSERT INTO subscriptions VALUES(?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET expires_at=excluded.expires_at, plan=excluded.plan, updated_at=excluded.updated_at",
                  (uid, expiry.isoformat(), "Пробный доступ (3 дня)", now.isoformat()))
        c.commit()
    return expiry

def subscription_keyboard(uid=None):
    kb = InlineKeyboardBuilder()
    trial_used = False
    if uid is not None:
        with db() as c:
            trial_used = c.execute("SELECT 1 FROM trial_claims WHERE telegram_id=?", (uid,)).fetchone() is not None
    kb.button(text=("🎁 Пробный период использован" if trial_used else "🎁 Бесплатно — 3 дня"),
              callback_data=("trial_used" if trial_used else "trial"))
    kb.button(text="14 дней — 149 ₽", callback_data="plan:14")
    kb.button(text="30 дней — 299 ₽", callback_data="plan:30")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()

async def create_platega_payment(uid, days, amount, method, bot):
    if not PLATEGA_MERCHANT_ID or not PLATEGA_SECRET:
        raise RuntimeError("Оплата не настроена: отсутствуют PLATEGA_MERCHANT_ID / PLATEGA_SECRET в переменных Railway")
    headers = {"X-MerchantId": PLATEGA_MERCHANT_ID, "X-Secret": PLATEGA_SECRET,
               "Content-Type": "application/json"}
    body = {"paymentMethod": method,
            "paymentDetails": {"amount": amount, "currency": "RUB"},
            "redirect": PLATEGA_REDIRECT_URL, "failedUrl": PLATEGA_FAILED_URL,
            "payload": f"{uid}@telegram.org"}
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{PLATEGA_BASE_URL}/transaction/process", json=body, headers=headers) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 400:
                raise RuntimeError(f"Platega HTTP {resp.status}")
    txid = data.get("transactionId") or data.get("id")
    redirect = data.get("redirect") or data.get("redirectUrl") or data.get("url")
    if not txid or not redirect:
        raise RuntimeError("Platega не вернула transactionId или ссылку оплаты")
    with db() as c:
        c.execute("INSERT OR REPLACE INTO payments(transaction_id,telegram_id,days,amount,method,status,created_at,activated) VALUES(?,?,?,?,?,'PENDING',?,0)",
                  (str(txid), uid, days, amount, method, _utcnow().isoformat()))
        c.commit()
    asyncio.create_task(watch_payment(str(txid), bot))
    return str(redirect)

def finalize_verified_payment(txid, status):
    now = _utcnow()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT telegram_id,days,amount,activated FROM payments WHERE transaction_id=?", (txid,)).fetchone()
        if not row or row[3]:
            c.rollback()
            return None
        uid, days, amount, _ = row
        sub = c.execute("SELECT expires_at FROM subscriptions WHERE telegram_id=?", (uid,)).fetchone()
        base = now
        if sub:
            try:
                current = datetime.fromisoformat(sub[0])
                if current > now:
                    base = current
            except Exception:
                pass
        expiry = base + timedelta(days=days)
        c.execute("INSERT INTO subscriptions VALUES(?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET expires_at=excluded.expires_at, plan=excluded.plan, updated_at=excluded.updated_at",
                  (uid, expiry.isoformat(), f"Подписка {days} дней", now.isoformat()))
        changed = c.execute("UPDATE payments SET status=?,activated=1 WHERE transaction_id=? AND activated=0", (status, txid)).rowcount
        if changed != 1:
            c.rollback()
            return None
        c.commit()
    return uid, expiry

async def resume_pending_payments(bot):
    with db() as c:
        rows = c.execute("SELECT transaction_id FROM payments WHERE status='PENDING' AND activated=0").fetchall()
    for (txid,) in rows:
        asyncio.create_task(watch_payment(txid, bot))

async def watch_payment(txid, bot):
    headers = {"X-MerchantId": PLATEGA_MERCHANT_ID, "X-Secret": PLATEGA_SECRET}
    timeout = aiohttp.ClientTimeout(total=20)
    for _ in range(120):
        await asyncio.sleep(10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{PLATEGA_BASE_URL}/transaction/{txid}", headers=headers) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status >= 400:
                        continue
            status = str(data.get("status", "")).upper()
            details = data.get("paymentDetails") or {}
            try:
                paid_amount = float(details.get("amount", data.get("amount", 0)))
            except (TypeError, ValueError):
                paid_amount = 0
            currency = str(details.get("currency", data.get("currency", ""))).upper()
            with db() as c:
                row = c.execute("SELECT telegram_id,days,amount,method,activated FROM payments WHERE transaction_id=?", (txid,)).fetchone()
            if not row or row[4]:
                return
            uid, days, amount, method, activated = row
            returned_txid = str(data.get("transactionId") or data.get("id") or txid)
            returned_method = data.get("paymentMethod")
            returned_payload = data.get("payload")
            if status in {"CONFIRMED", "SUCCESS", "PAID", "COMPLETED"}:
                try:
                    amount_matches = Decimal(str(details.get("amount", data.get("amount", 0)))) == Decimal(amount)
                except (InvalidOperation, TypeError, ValueError):
                    amount_matches = False
                if (returned_txid != txid or not amount_matches or currency != "RUB"
                        or (returned_method is not None and int(returned_method) != method)
                        or (returned_payload is not None and returned_payload != f"{uid}@telegram.org")):
                    log.error("Payment verification mismatch for transaction %s", txid)
                    return
                finalized = finalize_verified_payment(txid, status)
                if finalized:
                    paid_uid, expiry = finalized
                    if user_setting(paid_uid, "autoresponder", "0") == "1" and get_key(paid_uid):
                        start_autoresponder(paid_uid, bot)
                    await bot.send_message(paid_uid, f"✅ Оплата подтверждена. Доступ активирован до {expiry.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M UTC')}.", reply_markup=menu())
                return
            if status in {"FAILED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}:
                with db() as c:
                    c.execute("UPDATE payments SET status=? WHERE transaction_id=?", (status, txid))
                    c.commit()
                await bot.send_message(uid, "Оплата не завершена. Можно попробовать ещё раз в разделе «Подписка».", reply_markup=subscription_keyboard(uid))
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Payment status check failed for %s", txid)
    log.warning("Payment polling timed out for transaction %s", txid)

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
        ("👤 Профиль и баланс", "profile"), ("📦 Мои объявления", "items"),
        ("🚀 Поднятие", "raise_selected"), ("🧩 Плагины", "plugins"),
        ("💳 Подписка", "subscription"), ("⚙️ Настройки", "settings"),
        ("🔑 Подключить / сменить аккаунт", "connect"),
        ("🔌 Отключить аккаунт", "disconnect"), ("❔ Помощь", "help"),
    ]:
        kb.button(text=title, callback_data=data)
    kb.adjust(2, 2, 1, 2, 2)
    return kb.as_markup()


def back_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ В главное меню", callback_data="home")
    return kb.as_markup()


def dashboard_text(uid: int, username: str | None = None) -> str:
    connected = bool(get_key(uid))
    ar = user_setting(uid, "autoresponder", "0") == "1"
    safe_user = html.escape(username or "не подключён")
    sub = subscription_status(uid)
    return (
        "<b>PLAYEROK UNIVERSAL</b>\n"
        "<i>Панель управления магазином</i>\n\n"
        f"Аккаунт: <b>{safe_user}</b>\n"
        f"Подключение: {'🟢 активно' if connected else '⚪ не подключено'}\n"
        f"Подписка: <b>{html.escape(sub)}</b>\n"
        f"Автоответчик: {'🟢 включён' if ar else '⚪ выключен'}\n"
        "Автовыдача: <b>отключена</b>\n\n"
        "Выбери нужный раздел ниже."
    )

async def fetch_profile(key):
    """Профиль, баланс и рейтинг из официальной модели AccountProfile SDK."""
    async with Account(api_key=key) as acc:
        try:
            me = await acc.get_me()
            balance = getattr(me, "balance", None)
            return {
                "username": getattr(me, "username", None) or "—",
                "available": getattr(balance, "available", None),
                "frozen": getattr(balance, "frozen", None),
                "pending": getattr(balance, "pending_income", None),
                "rating": getattr(me, "rating", None),
                "reviews_count": getattr(me, "testimonial_counter", None),
                "profile_route": "Account.get_me",
            }
        except Exception as profile_error:
            log.exception("Account.get_me profile failed; trying GraphQL fallback")
            try:
                data = await acc.graphql.execute(
                    """query Viewer { viewer { id username balance { available frozen pendingIncome } } }""",
                    operation_name="Viewer", auth=True,
                )
                viewer = (data or {}).get("viewer") or {}
                if not viewer.get("username"):
                    raise RuntimeError("Playerok Viewer returned no authenticated username")
                balance = viewer.get("balance") or {}
                return {
                    "username": viewer.get("username"),
                    "available": balance.get("available"),
                    "frozen": balance.get("frozen"),
                    "pending": balance.get("pendingIncome"),
                    "rating": None,
                    "reviews_count": None,
                    "profile_route": "GraphQL-fallback",
                }
            except Exception as fallback_error:
                log.exception("GraphQL profile fallback failed")
                raise RuntimeError(
                    "Playerok profile failed "
                    f"(SDK: {type(profile_error).__name__}; fallback: {type(fallback_error).__name__})"
                ) from fallback_error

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

def _enum_text(value):
    return str(getattr(value, "value", None) or getattr(value, "name", None) or value or "").upper()


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def save_promotion_quote(uid, item, priority):
    import secrets
    token = secrets.token_hex(5)
    amount = _decimal(getattr(priority, "price", None))
    if amount is None or amount <= 0:
        raise ValueError("Playerok не вернул корректную цену платного тарифа")
    with db() as c:
        c.execute("DELETE FROM promotion_quotes WHERE created_at < ? AND state IN ('QUOTED','DONE','UNKNOWN')",
                  ((_utcnow() - timedelta(days=2)).isoformat(),))
        c.execute("""INSERT INTO promotion_quotes
            (token,telegram_id,item_id,priority_status_id,item_name,priority_name,amount,period,created_at,state)
            VALUES(?,?,?,?,?,?,?,?,?,'QUOTED')""",
            (token, uid, str(item.id), str(priority.id), str(item.name),
             str(getattr(priority, "name", None) or getattr(priority, "type", "Продвижение")),
             str(amount), int(getattr(priority, "period", 0) or 0), _utcnow().isoformat()))
        c.commit()
    return token


def get_promotion_quote(uid, token):
    with db() as c:
        row = c.execute("""SELECT token,telegram_id,item_id,priority_status_id,item_name,
            priority_name,amount,period,created_at,state FROM promotion_quotes
            WHERE token=? AND telegram_id=?""", (token, uid)).fetchone()
    return row


def selected_item_ids(uid):
    try:
        return set(json.loads(user_setting(uid, "selected_item_ids", "[]")))
    except Exception:
        return set()

def save_selected_item_ids(uid, ids):
    set_user_setting(uid, "selected_item_ids", json.dumps(sorted(ids)))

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
        await m.answer("Добро пожаловать в <b>Playerok Universal</b>!\n\nДля доступа к панели выбери подписку. Есть бесплатный пробный период на 3 дня.", parse_mode="HTML", reply_markup=subscription_keyboard(uid))
        return
    username = None
    try:
        key = get_key(uid)
        if key:
            p = await asyncio.wait_for(fetch_profile(key), timeout=25)
            username = p.get("username")
    except asyncio.TimeoutError:
        log.warning("Startup profile check timed out")
    except Exception:
        log.exception("Startup profile check failed")
    await m.answer(dashboard_text(uid, username), reply_markup=menu(), parse_mode="HTML")

@dp.callback_query(F.data == "subscription")
async def subscription_page(c: CallbackQuery):
    await c.answer()
    await c.message.answer(
        f"💳 <b>Подписка</b>\nТекущий статус: <b>{html.escape(subscription_status(c.from_user.id))}</b>\n\n"
        "🎁 Пробный доступ — 3 дня бесплатно (один раз на аккаунт).\n"
        "14 дней — 149 ₽\n30 дней — 299 ₽\n\nОплата: СБП или банковская карта.",
        parse_mode="HTML", reply_markup=subscription_keyboard(c.from_user.id))

@dp.callback_query(F.data == "trial_used")
async def trial_used(c: CallbackQuery):
    await c.answer("Бесплатный период уже был активирован для этого Telegram-аккаунта.", show_alert=True)

@dp.callback_query(F.data == "trial")
async def trial(c: CallbackQuery, bot: Bot):
    expiry = claim_free_trial(c.from_user.id)
    if not expiry:
        return await c.answer("Пробный период уже использован", show_alert=True)
    await c.answer("Пробный доступ активирован!")
    if user_setting(c.from_user.id, "autoresponder", "0") == "1" and get_key(c.from_user.id):
        start_autoresponder(c.from_user.id, bot)
    await c.message.answer(
        f"🎉 Бесплатный доступ активирован на 3 дня!\nДействует до {expiry.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M UTC')}.",
        reply_markup=menu())

@dp.callback_query(F.data.startswith("plan:"))
async def choose_plan(c: CallbackQuery):
    try:
        days = int(c.data.split(":", 1)[1])
    except Exception:
        return await c.answer("Некорректный тариф", show_alert=True)
    prices = {14: 149, 30: 299}
    if days not in prices:
        return await c.answer("Тариф не найден", show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.button(text="СБП", callback_data=f"pay:{days}:2")
    kb.button(text="Банковская карта", callback_data=f"pay:{days}:11")
    kb.button(text="⬅️ Назад", callback_data="subscription")
    kb.adjust(1)
    await c.answer()
    await c.message.answer(f"Выбран тариф на {days} дней — {prices[days]} ₽.\nВыбери способ оплаты:", reply_markup=kb.as_markup())

@dp.callback_query(F.data.startswith("pay:"))
async def pay_plan(c: CallbackQuery, bot: Bot):
    try:
        _, days_raw, method_raw = c.data.split(":")
        days, method = int(days_raw), int(method_raw)
    except Exception:
        return await c.answer("Некорректный запрос оплаты", show_alert=True)
    prices = {14: 149, 30: 299}
    if days not in prices or method not in {2, 11}:
        return await c.answer("Тариф или способ оплаты не найден", show_alert=True)
    await c.answer("Создаю платёж…")
    try:
        url = await create_platega_payment(c.from_user.id, days, prices[days], method, bot)
        kb = InlineKeyboardBuilder()
        kb.button(text="💳 Перейти к оплате", url=url)
        kb.button(text="⬅️ К подписке", callback_data="subscription")
        kb.adjust(1)
        await c.message.answer("Платёж создан. После подтверждения Platega подписка активируется автоматически.\nСсылка действует по правилам платёжной страницы.", reply_markup=kb.as_markup())
    except Exception as exc:
        log.exception("Platega payment creation failed")
        await c.message.answer("Не удалось создать платёж. Проверь настройки Platega в Railway; подробность записана в лог.", reply_markup=subscription_keyboard(c.from_user.id))

@dp.message(Command("cancel"))
async def cancel(m: Message):
    waiting_key.discard(m.from_user.id)
    await m.answer("Действие отменено.", reply_markup=menu() if has_access(m.from_user.id) else subscription_keyboard(m.from_user.id))

@dp.callback_query(F.data == "connect")
async def connect(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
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
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    await c.answer("Загружаю профиль…")
    try:
        p = await asyncio.wait_for(fetch_profile(get_key(c.from_user.id)), timeout=25)
        await c.message.answer(
            f"👤 <b>{p['username']}</b>\nДоступно: <b>{money(p['available'])}</b>\n"
            f"Заморожено: <b>{money(p['frozen'])}</b>\nОжидает: <b>{money(p['pending'])}</b>\n"
            f"Рейтинг: {p['rating'] if p['rating'] is not None else '—'} / 5\n"
            f"Отзывов: {p.get('reviews_count') if p.get('reviews_count') is not None else '—'}",
            parse_mode="HTML", reply_markup=menu())
    except asyncio.TimeoutError:
        await c.message.answer("Playerok долго отвечает. Попробуй обновить профиль позже.", reply_markup=back_menu())
    except Exception:
        log.exception("Profile/balance failed")
        await c.message.answer("Не удалось получить профиль или баланс. Подробность — в Railway Logs.", reply_markup=back_menu())

@dp.callback_query(F.data == "home")
async def go_home(c: CallbackQuery):
    await c.answer()
    if not has_access(c.from_user.id):
        await c.message.answer("Доступ не активен. Выбери тариф:", reply_markup=subscription_keyboard(c.from_user.id))
        return
    username = None
    try:
        key = get_key(c.from_user.id)
        if key:
            p = await asyncio.wait_for(fetch_profile(key), timeout=20)
            username = p.get("username")
    except Exception:
        log.exception("Dashboard refresh failed")
    await c.message.answer(dashboard_text(c.from_user.id, username), reply_markup=menu(), parse_mode="HTML")


@dp.callback_query(F.data == "help")
async def help_page(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    await c.answer()
    await c.message.answer(
        "<b>Помощь Playerok Universal</b>\n\n"
        "1. Подключи API-ключ в разделе «Подключить аккаунт».\n"
        "2. В «Профиле» смотри баланс и доступные данные аккаунта.\n"
        "3. В «Объявлениях» выбирай нужные позиции, затем в «Поднятии» смотри платные тарифы.\n"
        "4. Стоимость продвижения запрашивается у Playerok и списывается с баланса только после подтверждения.\n"
        "5. В «Настройках» включай или выключай автоответчик.\n\n"
        "Автовыдача отключена. Платное продвижение выполняется только после показа цены и отдельного подтверждения.",
        parse_mode="HTML", reply_markup=back_menu())

@dp.callback_query(F.data == "items")
async def items_list(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    await c.answer("Загружаю объявления…")
    try:
        products = await get_my_items(get_key(c.from_user.id))
        selected = selected_item_ids(c.from_user.id)
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(c.from_user.id, selected)
        lines = [f"Отмечено: <b>{len(selected)}</b> из {len(products)} показанных товаров.",
                 "Объявления загружены автоматически из аккаунта Playerok.",
                 "Нажми на товар, чтобы выбрать его или снять выбор.",
                 "Ручной ввод ID не нужен."]
        await c.message.answer("📦 <b>Мои объявления</b>\n\n" + "\n".join(lines),
                               parse_mode="HTML", reply_markup=item_keyboard(products, selected))
    except Exception as exc:
        log.exception("Items list failed")
        await c.message.answer(
            f"Не удалось загрузить объявления ({type(exc).__name__}). Подробности — в Railway Logs.",
            reply_markup=menu())
        await c.answer("Ошибка загрузки")

@dp.callback_query(F.data.startswith("itemtoggle:"))
async def toggle_item(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    item_id = c.data.split(":", 1)[1]
    selected = selected_item_ids(c.from_user.id)
    if item_id in selected:
        selected.remove(item_id)
        message = "Товар убран из списка"
    else:
        selected.add(item_id)
        message = "Товар добавлен в список"
    save_selected_item_ids(c.from_user.id, selected)
    await c.answer(message)
    try:
        products = await get_my_items(get_key(c.from_user.id))
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(c.from_user.id, selected)
        await c.message.edit_reply_markup(reply_markup=item_keyboard(products, selected))
    except Exception:
        log.exception("Item selection refresh failed")

@dp.callback_query(F.data == "raise_selected")
async def show_promotion_items(c: CallbackQuery):
    uid = c.from_user.id
    if not has_access(uid):
        return await c.answer("Сначала активируй подписку", show_alert=True)
    selected = selected_item_ids(uid)
    if not selected:
        return await c.answer("Сначала выбери объявления в разделе «Мои объявления»", show_alert=True)
    await c.answer("Проверяю активные объявления…")
    try:
        products = await get_my_items(get_key(uid))
        active = [x for x in products if str(getattr(x, "id", "")) in selected]
        if not active:
            return await c.message.answer("Выбранные объявления больше не активны. Обнови список.", reply_markup=back_menu())
        kb = InlineKeyboardBuilder()
        for item in active:
            item_id = str(getattr(item, "id", ""))
            title = str(getattr(item, "name", "Без названия"))[:38]
            kb.button(text=f"🚀 {title}", callback_data=f"promote_item:{item_id}")
        kb.button(text="🔄 Обновить объявления", callback_data="items")
        kb.button(text="⬅️ Главное меню", callback_data="home")
        kb.adjust(1)
        await c.message.answer(
            "🚀 <b>Платное продвижение</b>\n\n"
            f"Выбрано активных объявлений: <b>{len(active)}</b>.\n"
            "Выбери одно объявление — бот запросит доступные тарифы Playerok и покажет актуальную цену.\n"
            "Режим только для просмотра: списание и запуск продвижения из бота отключены.",
            parse_mode="HTML", reply_markup=kb.as_markup())
    except Exception as exc:
        log.exception("Promotion listing failed")
        await c.message.answer(f"Не удалось загрузить список ({type(exc).__name__}). Подробности — Railway Logs.", reply_markup=back_menu())


@dp.callback_query(F.data.startswith("promote_item:"))
async def show_promotion_options(c: CallbackQuery):
    uid = c.from_user.id
    if not has_access(uid):
        return await c.answer("Сначала активируй подписку", show_alert=True)
    item_id = c.data.split(":", 1)[1]
    await c.answer("Запрашиваю тарифы Playerok…")
    try:
        async with Account(api_key=get_key(uid)) as acc:
            item = await acc.items.get(item_id=item_id)
            if not getattr(item, "is_mine", False) or _enum_text(getattr(item, "status", None)) != "APPROVED":
                return await c.message.answer("Это объявление не подтверждено как ваше активное объявление. Обнови список.", reply_markup=back_menu())
            statuses = await acc.items.priority_statuses(item.price, item_id=item.id)
        paid = [st for st in statuses if not bool(getattr(st, "is_free", False))]
        if not paid:
            return await c.message.answer(
                f"Для «{html.escape(str(item.name))}» Playerok сейчас не вернул доступных платных тарифов.",
                parse_mode="HTML", reply_markup=back_menu())
        kb = InlineKeyboardBuilder()
        for st in paid:
            amount = _decimal(getattr(st, "price", None))
            if amount is None or amount <= 0:
                continue
            token = save_promotion_quote(uid, item, st)
            period = int(getattr(st, "period", 0) or 0)
            name = str(getattr(st, "name", None) or getattr(st, "type", "Продвижение"))
            kb.button(text=f"{name} · {amount} ₽ · {period} дн."[:64], callback_data=f"pquote:{token}")
        kb.button(text="⬅️ К объявлениям", callback_data="raise_selected")
        kb.adjust(1)
        await c.message.answer(
            f"📈 <b>{html.escape(str(item.name))}</b>\n"
            f"Цена объявления: <b>{money(item.price)}</b>\n\n"
            "Тарифы и стоимость получены непосредственно от Playerok. Выбери вариант, чтобы посмотреть детали (без списания средств):",
            parse_mode="HTML", reply_markup=kb.as_markup())
    except Exception as exc:
        log.exception("Promotion options lookup failed for %s", item_id)
        await c.message.answer(f"Не удалось получить тарифы продвижения ({type(exc).__name__}).", reply_markup=back_menu())


@dp.callback_query(F.data.startswith("pquote:"))
async def show_promotion_quote(c: CallbackQuery):
    """Read-only preview: show current quote, never initiate a paid operation."""
    uid = c.from_user.id
    token = c.data.split(":", 1)[1]
    row = get_promotion_quote(uid, token)
    if not row or row[9] != "QUOTED":
        return await c.answer("Предложение устарело. Запроси тарифы заново.", show_alert=True)
    try:
        created = datetime.fromisoformat(row[8])
        if _utcnow() - created > timedelta(minutes=10):
            return await c.answer("Цена устарела. Запроси тарифы заново.", show_alert=True)
    except Exception:
        return await c.answer("Не удалось проверить срок действия цены.", show_alert=True)
    amount = _decimal(row[6])
    if amount is None:
        return await c.answer("Некорректная цена от Playerok.", show_alert=True)
    await c.answer()
    await c.message.answer(
        "📋 <b>Предпросмотр платного продвижения</b>\n\n"
        f"Объявление: <b>{html.escape(row[4])}</b>\n"
        f"Тариф: <b>{html.escape(row[5])}</b>\n"
        f"Срок: <b>{row[7]} дн.</b>\n"
        f"Цена по данным Playerok: <b>{amount} ₽</b>\n\n"
        "Это информационный экран. Бот не списывает деньги и не запускает продвижение. "
        "Проверяй и выполняй платные действия только самостоятельно в официальном интерфейсе Playerok.",
        parse_mode="HTML", reply_markup=back_menu())


@dp.callback_query(F.data == "plugins")
async def plugins(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    names = sorted(p.name for p in PLUGIN_DIR.glob("*.py") if p.name != "__init__.py")
    await c.message.answer("🧩 <b>Плагины</b>\n" +
        ("\n".join("• "+n for n in names) if names else "Пока нет загруженных плагинов.") +
        "\n\nЗагрузка поддерживает только файлы .py. ZIP, .txt и .js не принимаются.\n"
        "Плагин выполняет код с правами бота. Загружай только свой проверенный код.",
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
    while user_setting(uid, "autoresponder", "0") == "1" and has_access(uid):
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
        if user_setting(uid, "autoresponder", "0") != "1":
            break
        await asyncio.sleep(10)
    autoresponder_tasks.pop(uid, None)

def start_autoresponder(uid: int, bot: Bot):
    task = autoresponder_tasks.get(uid)
    if task is None or task.done():
        autoresponder_tasks[uid] = asyncio.create_task(autoresponder_worker(uid, bot))

@dp.callback_query(F.data == "settings")
async def settings(c: CallbackQuery):
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    ar = user_setting(c.from_user.id, "autoresponder", "0") == "1"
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
    if not has_access(c.from_user.id): return await c.answer("Сначала активируй подписку", show_alert=True)
    enabled = user_setting(c.from_user.id, "autoresponder", "0") != "1"
    set_user_setting(c.from_user.id, "autoresponder", "1" if enabled else "0")
    task = autoresponder_tasks.get(c.from_user.id)
    if enabled:
        if not get_key(c.from_user.id):
            set_user_setting(c.from_user.id, "autoresponder", "0")
            return await c.answer("Сначала подключи Playerok", show_alert=True)
        start_autoresponder(c.from_user.id, bot)
        await c.answer("Автоответчик включён")
    else:
        if task and not task.done():
            task.cancel()
        await c.answer("Автоответчик выключен")
    ar = user_setting(c.from_user.id, "autoresponder", "0") == "1"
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
    if not get_key(c.from_user.id): return await c.answer("Нет подключённого аккаунта", show_alert=True)
    task = autoresponder_tasks.get(c.from_user.id)
    if task and not task.done():
        task.cancel()
    set_user_setting(c.from_user.id, "autoresponder", "0")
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
    if not BOT_TOKEN: raise RuntimeError("Set BOT_TOKEN in Railway Variables")
    if not ADMIN_ID: raise RuntimeError("Set ADMIN_TELEGRAM_ID in Railway Variables")
    if not FERNET_KEY: raise RuntimeError("Set FERNET_KEY in Railway Variables")
    db().close()
    migrate_legacy_settings()
    bot = Bot(BOT_TOKEN)
    services = Services(bot)
    load_plugins(dp, services)
    await resume_pending_payments(bot)
    with db() as conn:
        linked_users = [row[0] for row in conn.execute("SELECT telegram_id FROM account").fetchall()]
    for uid in linked_users:
        if user_setting(uid, "autoresponder", "0") == "1" and has_access(uid):
            start_autoresponder(uid, bot)
    try:
        me = await bot.get_me()
        log.info("Started @%s; plugins=%s", me.username, plugin_modules)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
