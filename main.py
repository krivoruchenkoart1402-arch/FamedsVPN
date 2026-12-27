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
from datetime import datetime

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("playerok-universal")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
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
    c = sqlite3.connect(DB_PATH)
    c.execute("""CREATE TABLE IF NOT EXISTS account(
        telegram_id INTEGER PRIMARY KEY, encrypted_key BLOB NOT NULL, username TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings(
        name TEXT PRIMARY KEY, value TEXT NOT NULL)""")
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
        ("👤 Профиль и баланс", "profile"),
        ("📦 Мои объявления", "items"),
        ("⏫ Поднятие", "raise_selected"),
        ("🧩 Плагины", "plugins"),
        ("⚙️ Настройки", "settings"),
        ("🔑 Подключить / сменить ключ", "connect"),
        ("🔌 Отключить аккаунт", "disconnect")
    ]: kb.button(text=title, callback_data=data)
    kb.adjust(2, 2, 2, 1, 2)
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

async def get_my_items(api_key):
    async with Account(api_key=api_key) as acc:
        items = await get_my_items_from_account(acc)
        log.info("Loaded %s own Playerok listings", len(items))
        return items

@dp.message(CommandStart())
async def start(m: Message):
    if not is_admin(m.from_user.id):
        await m.answer("Доступ закрыт.")
        return
    try:
        key = get_key(m.from_user.id)
        if key:
            p = await fetch_profile(key)
            await m.answer(f"🟢 Playerok подключён: <b>{p['username']}</b>", reply_markup=menu(), parse_mode="HTML")
            return
    except Exception: log.exception("Startup profile check failed")
    await m.answer("Playerok Universal 2.0\nПодключи API-ключ Playerok. Ключ хранится зашифрованным.", reply_markup=menu())

@dp.callback_query(F.data == "connect")
async def connect(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
        p = await fetch_profile(key)
        save_key(uid, key, p["username"])
        await m.answer(f"🟢 Подключено: <b>{p['username']}</b>", reply_markup=menu(), parse_mode="HTML")
    except Exception:
        log.exception("Playerok API-key validation failed")
        await m.answer("Не удалось проверить ключ. Проверь его срок действия и доступ API.", reply_markup=menu())

@dp.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    await c.message.answer("Главное меню Playerok Universal", reply_markup=menu())
    await c.answer()

@dp.callback_query(F.data == "items")
async def items_list(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    try:
        products = await get_my_items(get_key(c.from_user.id))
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
            f"Не удалось загрузить товары ({type(exc).__name__}). Подробности — в Railway Logs.",
            reply_markup=menu())
        await c.answer("Ошибка загрузки")

@dp.callback_query(F.data.startswith("itemtoggle:"))
async def toggle_item(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
        products = await get_my_items(get_key(c.from_user.id))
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
    kb.button(
        text=("🔴 Выключить напоминания" if enabled else "🟢 Включить напоминания"),
        callback_data="raise_reminders_toggle",
    )
    kb.button(text="📦 Выбрать объявления", callback_data="items")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()


@dp.callback_query(F.data == "raise_selected")
async def raise_selected_info(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    enabled = setting("raise_reminders_enabled", "0") == "1"
    selected = selected_item_ids()
    await c.message.answer(
        "⏫ <b>Умное поднятие</b>\n\n"
        f"Выбрано объявлений: <b>{len(selected)}</b>\n"
        "Проверка расписания: каждые 5 минут. Напоминание — не чаще одного раза в 24 часа на товар.\n\n"
        f"Напоминания: <b>{'ВКЛ' if enabled else 'ВЫКЛ'}</b>\n"
        "Когда объявление подходит по расписанию, бот пришлёт карточку с кнопками «Да» и «Нет».\n\n"
        "Важно: бот не списывает деньги и не запускает платное поднятие. При выборе «Да» он попросит выполнить и подтвердить операцию вручную в Playerok.",
        parse_mode="HTML",
        reply_markup=raise_reminder_settings_keyboard(enabled),
    )
    await c.answer()


@dp.callback_query(F.data == "raise_reminders_toggle")
async def toggle_raise_reminders(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    enabled = setting("raise_reminders_enabled", "0") != "1"
    if enabled and not get_key(c.from_user.id):
        return await c.answer("Сначала подключи Playerok", show_alert=True)
    if enabled and not selected_item_ids():
        return await c.answer("Сначала выбери объявления в разделе «Мои объявления»", show_alert=True)
    set_setting("raise_reminders_enabled", "1" if enabled else "0")
    await c.message.edit_reply_markup(reply_markup=raise_reminder_settings_keyboard(enabled))
    await c.answer("Напоминания включены" if enabled else "Напоминания выключены")


@dp.callback_query(F.data.startswith("raise_no:"))
async def skip_raise_reminder(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    item_id = c.data.split(":", 1)[1]
    try:
        skipped = json.loads(setting("raise_reminder_skipped", "{}"))
    except Exception:
        skipped = {}
    skipped[item_id] = datetime.utcnow().timestamp()
    set_setting("raise_reminder_skipped", json.dumps(skipped))
    await c.message.edit_text("⏭ Объявление пропущено. Следующее напоминание — по расписанию.")
    await c.answer("Пропущено")


@dp.callback_query(F.data.startswith("raise_yes:"))
async def accept_raise_reminder(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    item_id = c.data.split(":", 1)[1]
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Я поднял товар в Playerok", callback_data=f"raise_done:{item_id}")
    kb.button(text="↩️ Отмена", callback_data=f"raise_cancel:{item_id}")
    kb.adjust(1)
    await c.message.edit_text(
        "Подтверди действие вручную в приложении или на сайте Playerok.\n\n"
        "Бот не выполняет платную операцию и не списывает средства с баланса. "
        "После ручного поднятия нажми кнопку ниже.",
        reply_markup=kb.as_markup(),
    )
    await c.answer("Ожидается ручное действие в Playerok")


@dp.callback_query(F.data.startswith("raise_done:"))
async def confirm_raise_done(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    item_id = c.data.split(":", 1)[1]
    try:
        last_done = json.loads(setting("raise_reminder_last_sent", "{}"))
    except Exception:
        last_done = {}
    last_done[item_id] = datetime.utcnow().timestamp()
    set_setting("raise_reminder_last_sent", json.dumps(last_done))
    await c.message.edit_text("✅ Отметил: ты подтвердил ручное поднятие в Playerok.")
    await c.answer("Готово")


@dp.callback_query(F.data.startswith("raise_cancel:"))
async def cancel_raise_done(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    await c.message.edit_text("Действие отменено. Напоминание останется доступно по расписанию.")
    await c.answer("Отменено")


async def raise_reminder_worker(bot: Bot):
    """Send per-listing reminders; this worker never performs paid Playerok actions."""
    while True:
        try:
            if setting("raise_reminders_enabled", "0") == "1" and ADMIN_ID:
                key = get_key(ADMIN_ID)
                chosen = selected_item_ids()
                if key and chosen:
                    products = await get_my_items(key)
                    now = datetime.utcnow().timestamp()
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
                        # First reminder is sent after enabling; subsequent ones every 24h.
                        last = max(float(sent.get(item_id, 0) or 0), float(skipped.get(item_id, 0) or 0))
                        if now - last < 24 * 60 * 60:
                            continue
                        title = html.escape(str(getattr(item, "name", "Объявление"))[:180])
                        price = money(getattr(item, "price", None))
                        await bot.send_message(
                            ADMIN_ID,
                            f"⏫ <b>Пора поднять товар?</b>\n\n<b>{title}</b>\nЦена объявления: {html.escape(price)}\n\nПоднимать?",
                            parse_mode="HTML",
                            reply_markup=raise_reminder_keyboard(item_id),
                        )
                        # Record dispatch to avoid duplicate prompts after a worker restart.
                        sent[item_id] = now
                    set_setting("raise_reminder_last_sent", json.dumps(sent))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Raise reminder worker failed")
        await asyncio.sleep(300)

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
    while setting("autoresponder", "0") == "1":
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
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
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
    if not BOT_TOKEN: raise RuntimeError("Set BOT_TOKEN in Railway Variables")
    if not ADMIN_ID: raise RuntimeError("Set ADMIN_TELEGRAM_ID in Railway Variables")
    if not FERNET_KEY: raise RuntimeError("Set FERNET_KEY in Railway Variables")
    db().close()
    bot = Bot(BOT_TOKEN)
    services = Services(bot)
    load_plugins(dp, services)
    if ADMIN_ID and setting("autoresponder", "0") == "1" and get_key(ADMIN_ID):
        start_autoresponder(ADMIN_ID, bot)
    reminder_task = asyncio.create_task(raise_reminder_worker(bot))
    try:
        me = await bot.get_me()
        log.info("Started @%s; plugins=%s", me.username, plugin_modules)
        await dp.start_polling(bot)
    finally:
        reminder_task.cancel()
        try:
            await reminder_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
