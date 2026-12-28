import asyncio, importlib.util, logging, os, sqlite3, shutil, html, sys
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet
from PlayerokAPI import Account, EventType
from PlayerokAPI.enums import ItemDealDirection, ItemStatus
from PlayerokAPI.exceptions import (
    ForbiddenError, PlayerokError, RateLimitError, UnauthorizedError,
)
from PlayerokAPI.types import Page, ItemProfile
import json

logging.basicConfig(level=logging.INFO, stream=sys.stdout)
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
        ("👤 Профиль и баланс","profile"), ("🧾 Продажи","sales"),
        ("📦 Мои объявления","items"), ("🧩 Плагины","plugins"), ("⚙️ Настройки","settings"),
        ("🔑 Подключить / сменить ключ","connect"), ("🔌 Отключить аккаунт","disconnect")
    ]: kb.button(text=title, callback_data=data)
    kb.adjust(2,2,2,2)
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


async def get_viewer_id(acc):
    """ID авторизованного пользователя через GraphQL Viewer.

    acc.get_me() не используем: REST-маршрут /viewer отвечает 404.
    """
    data = await acc.graphql.execute(
        "query Viewer { viewer { id username } }",
        operation_name="Viewer",
        auth=True,
    )
    viewer = (data or {}).get("viewer")
    if not viewer or not viewer.get("id"):
        raise RuntimeError("Playerok не вернул ID авторизованного пользователя (Viewer)")
    return viewer["id"]


ITEMS_QUERY = """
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


async def fetch_items(acc, item_filter):
    """Все страницы выдачи items по заданному фильтру."""
    result = []
    cursor = None
    seen_cursors = set()
    for _ in range(100):
        pagination = {"first": 24}
        if cursor:
            pagination["after"] = cursor
        data = await acc.graphql.execute(
            ITEMS_QUERY,
            {"filter": item_filter, "pagination": pagination},
            operation_name="Items",
            auth=True,
        )
        page = Page.from_connection((data or {}).get("items") or {}, ItemProfile)
        result.extend(page.items)
        next_cursor = page.end_cursor
        if not page.has_next_page or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return result


def only_active(items):
    """Только APPROVED, без дублей. Неизвестный или пустой статус не проходит."""
    return list({
        str(item.id): item for item in items
        if item.id and item.status == ItemStatus.APPROVED
    }.values())


async def get_my_items_from_account(acc):
    """Активные объявления текущего аккаунта."""
    user_id = await get_viewer_id(acc)
    try:
        items = await fetch_items(acc, {"userId": user_id, "status": ItemStatus.APPROVED.value})
    except (ForbiddenError, UnauthorizedError, RateLimitError):
        raise
    except PlayerokError as exc:
        log.warning("Items: server status filter failed (%s), filtering locally", type(exc).__name__)
        items = await fetch_items(acc, {"userId": user_id})
    active = only_active(items)
    log.info("Items: received=%s active=%s dropped=%s",
             len(items), len(active), len(items) - len(active))
    return active

def selected_item_ids():
    try:
        return set(json.loads(setting("selected_item_ids", "[]")))
    except Exception:
        return set()

def save_selected_item_ids(ids):
    set_setting("selected_item_ids", json.dumps(sorted(ids)))

ITEMS_PER_PAGE = 40  # Telegram принимает не более 100 кнопок в клавиатуре

def item_keyboard(items, selected, page=0):
    pages = max(1, (len(items) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    kb = InlineKeyboardBuilder()
    for item in items[page * ITEMS_PER_PAGE:(page + 1) * ITEMS_PER_PAGE]:
        item_id = str(item.id)
        name = str(item.name or "Без названия")[:27]
        mark = "☑️" if item_id in selected else "⬜"
        label = f"{mark} {name} · {money(item.price)}"
        kb.button(text=label[:64], callback_data=f"itemtoggle:{page}:{item_id}")
    if page > 0:
        kb.button(text=f"◀️ Страница {page} из {pages}", callback_data=f"itemspage:{page - 1}")
    if page < pages - 1:
        kb.button(text=f"▶️ Страница {page + 2} из {pages}", callback_data=f"itemspage:{page + 1}")
    kb.button(text="ℹ️ Поднятие объявлений", callback_data="raise_selected")
    kb.button(text="🔄 Обновить список", callback_data="items")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()

async def get_my_items(api_key):
    async with Account(api_key=api_key) as acc:
        return await get_my_items_from_account(acc)

NOT_CONNECTED = "Аккаунт Playerok не подключён. Нажми «🔑 Подключить / сменить ключ»."

async def require_key(c: CallbackQuery):
    key = get_key(c.from_user.id)
    if not key:
        await c.message.answer(NOT_CONNECTED, reply_markup=menu())
        await c.answer()
    return key

@dp.message(CommandStart())
async def start(m: Message):
    if not is_admin(m.from_user.id):
        await m.answer("Доступ закрыт.")
        return
    try:
        key = get_key(m.from_user.id)
        if key:
            p = await fetch_profile(key)
            await m.answer(f"🟢 Playerok подключён: <b>{html.escape(p['username'])}</b>", reply_markup=menu(), parse_mode="HTML")
            return
    except Exception: log.exception("Startup profile check failed")
    await m.answer("Playerok Universal 2.1\nПодключи API-ключ Playerok. Ключ хранится зашифрованным.", reply_markup=menu())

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
        await m.answer(f"🟢 Подключено: <b>{html.escape(p['username'])}</b>", reply_markup=menu(), parse_mode="HTML")
    except Exception:
        log.exception("Playerok API-key validation failed")
        await m.answer("Не удалось проверить ключ. Проверь его срок действия и доступ API.", reply_markup=menu())

@dp.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    key = await require_key(c)
    if not key: return
    try:
        p = await fetch_profile(key)
        await c.message.answer(
            f"👤 <b>{html.escape(p['username'])}</b>\nДоступно: <b>{money(p['available'])}</b>\n"
            f"Заморожено: <b>{money(p['frozen'])}</b>\nОжидает: <b>{money(p['pending'])}</b>\n"
            f"Рейтинг: {p['rating'] if p['rating'] is not None else '—'}",
            parse_mode="HTML", reply_markup=menu())
        await c.answer()
    except Exception:
        log.exception("Profile/balance failed")
        await c.message.answer("Не удалось получить профиль или баланс. Подробность — в Railway Logs.", reply_markup=menu())
        await c.answer("Ошибка API")

async def fetch_sales(acc):
    """Последние продажи. 403 пробрасывается наверх, а не превращается в пустой список."""
    base = {"direction": ItemDealDirection.OUT.value}
    try:
        return await acc.deals.search(filter=base, first=10)
    except ForbiddenError as denied:
        log.warning("Sales: query Deals(direction=OUT) returned 403")
        # Тот же запрос тем же ключом, явно ограниченный своими сделками.
        user_id = await get_viewer_id(acc)
        try:
            page = await acc.deals.search(filter={**base, "userId": user_id}, first=10)
        except PlayerokError as exc:
            log.warning("Sales: query Deals(direction=OUT, userId=own) failed: %s", exc)
            raise denied from exc
        log.info("Sales: query Deals(direction=OUT, userId=own) succeeded")
        return page

def format_sales(page):
    rows = []
    for deal in page:
        item_name = html.escape(str(getattr(deal.item, "name", None) or "Товар"))
        status = html.escape(str(getattr(deal.status, "value", deal.status) or "?"))
        price = getattr(deal.transaction, "value", None)
        rows.append(f"• {item_name} — {status} — {money(price)}")
    return "<b>Последние продажи</b>\n" + ("\n".join(rows) if rows else "Продаж пока нет.")

@dp.callback_query(F.data == "sales")
async def sales(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    key = await require_key(c)
    if not key: return
    try:
        async with Account(api_key=key) as acc:
            page = await fetch_sales(acc)
        log.info("Sales: loaded %s deals", len(page))
        await c.message.answer(format_sales(page), parse_mode="HTML", reply_markup=menu())
        await c.answer()
    except ForbiddenError:
        log.warning("Sales: access denied by Playerok (403, GraphQL operation Deals)")
        await c.message.answer(
            "🚫 Playerok запрещает этому API-ключу доступ к списку продаж (HTTP 403). "
            "Это не значит, что продаж нет. Посмотреть их можно на сайте Playerok; "
            "о доступе по API спрашивай поддержку площадки.",
            reply_markup=menu())
        await c.answer("Нет доступа к продажам")
    except Exception as exc:
        log.exception("Sales request failed")
        await c.message.answer(
            f"Не удалось загрузить продажи ({type(exc).__name__}). Подробности — в Railway Logs.",
            reply_markup=menu())
        await c.answer("Ошибка")

@dp.callback_query(F.data == "home")
async def go_home(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    await c.message.answer("Главное меню Playerok Universal", reply_markup=menu())
    await c.answer()

@dp.callback_query(F.data == "items")
async def items_list(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    key = await require_key(c)
    if not key: return
    try:
        products = await get_my_items(key)
        selected = selected_item_ids()
        selected.intersection_update({str(x.id) for x in products})
        save_selected_item_ids(selected)
        lines = [f"Активных: <b>{len(products)}</b>. Отмечено: <b>{len(selected)}</b>.",
                 "Нажми на товар, чтобы выбрать его или снять выбор."
                 if products else "Активных объявлений сейчас нет."]
        await c.message.answer("📦 <b>Мои объявления</b>\n\n" + "\n".join(lines),
                               parse_mode="HTML", reply_markup=item_keyboard(products, selected))
        await c.answer()
    except Exception as exc:
        log.exception("Items list failed")
        await c.message.answer(
            f"Не удалось загрузить товары ({type(exc).__name__}). Подробности — в Railway Logs.",
            reply_markup=menu())
        await c.answer("Ошибка загрузки")

@dp.callback_query(F.data.startswith("itemspage:"))
async def items_page(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    key = await require_key(c)
    if not key: return
    await c.answer()
    try:
        products = await get_my_items(key)
        page = int(c.data.split(":", 1)[1])
        await c.message.edit_reply_markup(
            reply_markup=item_keyboard(products, selected_item_ids(), page))
    except Exception:
        log.exception("Items page failed")
        await c.message.answer("Не удалось открыть страницу. Обнови список.", reply_markup=menu())

@dp.callback_query(F.data.startswith("itemtoggle:"))
async def toggle_item(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    key = await require_key(c)
    if not key: return
    parts = c.data.split(":")
    if len(parts) != 3:  # кнопка из сообщения старой версии
        return await c.answer("Список устарел, нажми «Обновить»", show_alert=True)
    page, item_id = int(parts[1]), parts[2]
    try:
        products = await get_my_items(key)
        live_ids = {str(x.id) for x in products}
        selected = selected_item_ids() & live_ids
        if item_id not in live_ids:
            message = "Объявление больше не активно"
        elif item_id in selected:
            selected.remove(item_id)
            message = "Товар убран из списка"
        else:
            selected.add(item_id)
            message = "Товар добавлен в список"
        save_selected_item_ids(selected)
        await c.answer(message)
        await c.message.edit_reply_markup(reply_markup=item_keyboard(products, selected, page))
    except Exception:
        log.exception("Item selection failed")
        await c.message.answer("Не удалось обновить выбор. Обнови список.", reply_markup=menu())

@dp.callback_query(F.data == "raise_selected")
async def raise_selected_info(c: CallbackQuery):
    if not is_admin(c.from_user.id):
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

def pick_reply(text, is_new_chat):
    incoming = (text or "").strip().lower()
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
    if reply is None and is_new_chat:
        reply = "Здравствуйте! Спасибо за сообщение. Чем могу помочь?"
    return reply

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
                my_id = await get_viewer_id(acc)
                log.info("Auto-responder polling started for Telegram admin %s", uid)
                # Поллинг, а не WebSocket: у событий подписки нет chat_id,
                # и отвечать по ним некуда.
                async for event in acc.polling(interval=10.0).events():
                    if event.type != EventType.NEW_MESSAGE:
                        continue
                    message = event.message
                    if (message is None or not message.chat_id or message.is_system
                            or message.author_id == my_id):
                        continue
                    chat_id = str(message.chat_id)
                    now = asyncio.get_running_loop().time()
                    if now - last_answer_at.get(chat_id, float("-inf")) < 12:
                        continue
                    reply = pick_reply(message.text, chat_id not in greeted_chats)
                    if not reply:
                        continue
                    try:
                        await acc.send_message(chat_id, reply)
                        greeted_chats.add(chat_id)
                        last_answer_at[chat_id] = now
                        log.info("Auto-replied in chat %s", chat_id)
                    except Exception:
                        log.exception("Auto-reply send failed for chat %s", chat_id)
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
    task = autoresponder_tasks.get(c.from_user.id)
    if enabled:
        key = get_key(c.from_user.id)
        if not key:
            return await c.answer("Сначала подключи Playerok", show_alert=True)
        try:
            async with Account(api_key=key) as acc:
                await acc.chats.search(first=1)
        except Exception as exc:
            log.exception("Auto-responder chat access check failed")
            return await c.answer(
                f"Нет доступа к чатам Playerok ({type(exc).__name__}). Автоответчик не включён.",
                show_alert=True)
        set_setting("autoresponder", "1")
        start_autoresponder(c.from_user.id, bot)
        await c.answer("Автоответчик включён")
    else:
        set_setting("autoresponder", "0")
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
    try:
        me = await bot.get_me()
        log.info("Started @%s; plugins=%s", me.username, plugin_modules)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
