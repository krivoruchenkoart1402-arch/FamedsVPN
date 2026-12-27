import asyncio, importlib.util, logging, os, sqlite3, shutil, html
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken
from PlayerokAPI import Account, EventType, MessageEvent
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
# Seed the persistent plugin folder with the bundled example on first boot.
_bundled_plugins = Path(__file__).parent / "plugins"
for _sample in _bundled_plugins.glob("*.py"):
    if _sample.name != "__init__.py" and not (PLUGIN_DIR / _sample.name).exists():
        shutil.copy2(_sample, PLUGIN_DIR / _sample.name)
dp = Dispatcher()
waiting_key = set()
waiting_item_id = set()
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
    """Получить профиль через GraphQL, если REST /viewer недоступен."""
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
            log.info("Playerok profile loaded through GraphQL Viewer query")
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
                log.warning("Playerok profile loaded; balance fields were unavailable")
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
    """Получить ID авторизованного продавца через рабочий GraphQL Viewer."""
    data = await acc.graphql.execute(
        "query Viewer { viewer { id } }",
        operation_name="Viewer",
        auth=True,
    )
    viewer = (data or {}).get("viewer") or {}
    viewer_id = viewer.get("id")
    if not viewer_id:
        raise RuntimeError("Playerok Viewer did not return the account ID")
    return str(viewer_id)


async def get_my_items_from_account(acc):
    """Load only explicitly registered listings and verify ownership with item.is_mine."""
    try:
        ids = json.loads(setting("known_item_ids", "[]"))
    except Exception:
        ids = []
    own_items = []
    still_known = []
    for item_id in ids:
        try:
            item = await acc.items.get(item_id=str(item_id))
            if getattr(item, "is_mine", False):
                own_items.append(item)
                still_known.append(str(item_id))
        except Exception:
            # Keep the saved ID if the API is temporarily unavailable; do not erase user data.
            still_known.append(str(item_id))
            log.exception("Could not verify registered item %s", item_id)
    set_setting("known_item_ids", json.dumps(still_known))
    return own_items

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
        name = str(getattr(item, "name", "Без названия"))[:38]
        mark = "☑️" if item_id in selected else "⬜"
        kb.button(text=f"{mark} {name}", callback_data=f"itemtoggle:{item_id}")
    kb.button(text="➕ Добавить объявление по ID", callback_data="add_item")
    kb.button(text="↩️ Вернуть выбранные в продажу", callback_data="raise_selected")
    kb.button(text="🔄 Обновить список", callback_data="items")
    kb.button(text="⬅️ Главное меню", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()

async def get_my_items(api_key):
    async with Account(api_key=api_key) as acc:
        return await get_my_items_from_account(acc)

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
    await m.answer("Playerok Universal 1.8\nПодключи API-ключ Playerok. Ключ хранится зашифрованным.", reply_markup=menu())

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

@dp.callback_query(F.data == "add_item")
async def add_item_prompt(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    waiting_item_id.add(c.from_user.id)
    await c.message.answer(
        "Отправь ID своего объявления Playerok одним сообщением. "
        "Бот проверит его через API и добавит только если Playerok подтвердит, что объявление твоё."
    )
    await c.answer()


@dp.message(F.text, lambda m: m.from_user is not None and m.from_user.id in waiting_item_id)
async def add_item_by_id(m: Message):
    uid = m.from_user.id
    if not is_admin(uid):
        waiting_item_id.discard(uid)
        return
    waiting_item_id.discard(uid)
    item_id = (m.text or "").strip()
    if not item_id or len(item_id) > 160 or any(ch.isspace() for ch in item_id):
        await m.answer("Не похоже на ID. Отправь только ID объявления, без пояснений.")
        return
    try:
        async with Account(api_key=get_key(uid)) as acc:
            item = await acc.items.get(item_id=item_id)
            if not getattr(item, "is_mine", False):
                await m.answer("Playerok не подтвердил, что это твоё объявление. Оно не добавлено.")
                return
            ids = json.loads(setting("known_item_ids", "[]"))
            ids = [str(x) for x in ids]
            if item_id not in ids:
                ids.append(item_id)
                set_setting("known_item_ids", json.dumps(ids))
            name = html.escape(str(getattr(item, "name", "Без названия")))
            await m.answer(f"✅ Объявление добавлено: <b>{name}</b>", parse_mode="HTML",
                           reply_markup=menu())
    except Exception as exc:
        log.exception("Manual listing registration failed")
        await m.answer(
            f"Не удалось проверить объявление ({type(exc).__name__}). "
            "Проверь ID и доступность объявления через Playerok API."
        )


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
            from PlayerokAPI import ItemDealDirection
            page = await acc.deals.search(filter={"direction": ItemDealDirection.OUT.value}, first=10)
            rows = []
            for d in page:
                item = getattr(d, "item", None)
                rows.append(f"• {getattr(item,'name','Товар')} — {getattr(d,'status','?')} — {money(getattr(d,'price',None))}")
        await c.message.answer("<b>Последние продажи</b>\n" + ("\n".join(rows) if rows else "Продаж пока нет."), parse_mode="HTML", reply_markup=menu())
        await c.answer()
    except Exception as exc:
        log.exception("Sales request failed")
        err_text = str(exc).lower()
        if "403" in err_text or "forbidden" in err_text or "нет доступа" in err_text:
            message = (
                "Playerok API отклонил запрос списка продаж (403 — нет доступа к операции). "
                "Профиль и баланс могут работать при этом отдельно. Бот не будет обходить запрет."
            )
        else:
            message = f"Не удалось загрузить продажи ({type(exc).__name__}). Подробности — в Railway Logs."
        await c.message.answer(message, reply_markup=menu())
        await c.answer("Ошибка API")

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
        # Keep only IDs that still exist in the returned listing.
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(selected)
        lines = [f"Отмечено: <b>{len(selected)}</b> из {len(products)} показанных товаров.",
                 "Нажми на товар, чтобы добавить или убрать его из списка.",
                 "Возврат в продажу запускается только после отдельного подтверждения.",
                 "Важно: это повторная публикация снятых объявлений, не платное продвижение активных."]
        await c.message.answer("📦 <b>Мои объявления</b>\n\n" + "\n".join(lines),
                               parse_mode="HTML", reply_markup=item_keyboard(products, selected))
        await c.answer()
    except Exception:
        log.exception("Items list failed")
        await c.message.answer("Не удалось загрузить товары. Проверь API-ключ и Railway Logs.", reply_markup=menu())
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
    # Refresh the page so the checkmarks stay in sync.
    try:
        products = await get_my_items(get_key(c.from_user.id))
        live_ids = {str(getattr(x, "id", "")) for x in products}
        selected.intersection_update(live_ids)
        save_selected_item_ids(selected)
        await c.message.edit_reply_markup(reply_markup=item_keyboard(products, selected))
    except Exception:
        log.exception("Item selection refresh failed")

@dp.callback_query(F.data == "raise_selected")
async def ask_raise_confirmation(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    selected = selected_item_ids()
    if not selected:
        return await c.answer("Сначала выбери товары", show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.button(text="Подтвердить возврат в продажу", callback_data="raise_confirm")
    kb.button(text="Отмена", callback_data="items")
    kb.adjust(1)
    await c.message.answer(
        f"⚠️ Выбрано объявлений: <b>{len(selected)}</b>.\n"
        "Подтверждение вернёт в продажу только те объявления, для которых Playerok разрешает повторную публикацию.\n"
        "Это не платное продвижение активных объявлений. Бот не будет повторять неудачный запрос автоматически.\n\n"
        "После ответа API бот пришлёт отчёт по каждому объявлению.",
        parse_mode="HTML", reply_markup=kb.as_markup())
    await c.answer()

@dp.callback_query(F.data == "raise_confirm")
async def raise_selected(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    selected = selected_item_ids()
    if not selected:
        return await c.answer("Список пуст", show_alert=True)
    await c.answer("Начинаю обработку")
    await c.message.answer(f"⏳ Обрабатываю {len(selected)} выбранных товаров...")
    reports = []
    try:
        async with Account(api_key=get_key(c.from_user.id)) as acc:
            own_items = await get_my_items_from_account(acc)
            names = {str(getattr(x, "id", "")): str(getattr(x, "name", "Без названия")) for x in own_items}
            for item_id in sorted(selected):
                try:
                    if item_id not in names:
                        reports.append(f"⚠️ <code>{item_id}</code> — объявление не найдено среди ваших активных/доступных товаров")
                        continue
                    item = await acc.items.get(item_id=item_id)
                    if not item.is_mine:
                        reports.append(f"⚠️ <code>{item_id}</code> — Playerok не подтвердил владение объявлением")
                        continue
                    if item.republish_available is not True:
                        reports.append(f"⏭️ <b>{html.escape(item.name or names[item_id])}</b> — повторная публикация сейчас недоступна")
                        continue
                    await acc.items.republish(item_id)
                    stamp = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S")
                    product_name = item.name or names.get(item_id, item_id)
                    safe_name = html.escape(product_name)
                    success_line = f"✅ <b>{safe_name}</b> — возвращён в продажу, {stamp}"
                    reports.append(success_line)
                    await c.message.answer("📈 " + success_line, parse_mode="HTML")
                except Exception as exc:
                    log.exception("Republish failed for item %s", item_id)
                    reports.append(f"❌ <code>{item_id}</code> — ошибка: {type(exc).__name__}")
                await asyncio.sleep(1.0)
        await c.message.answer("📋 <b>Отчёт о возврате в продажу</b>\n\n" + "\n".join(reports),
                               parse_mode="HTML", reply_markup=menu())
    except Exception:
        log.exception("Bulk republish session failed")
        await c.message.answer("Не удалось вернуть объявления в продажу. Подробность — в Railway Logs.", reply_markup=menu())

@dp.callback_query(F.data == "plugins")
async def plugins(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    names = sorted(p.name for p in PLUGIN_DIR.glob("*.py") if p.name != "__init__.py")
    await c.message.answer("🧩 <b>Python-плагины</b>\n" +
        ("\n".join("• "+n for n in names) if names else "Пока нет загруженных плагинов.") +
        "\n\nОтправь файл .py документом. ZIP, .txt, .js и другие форматы не принимаются.\n"
        "Внимание: Python-плагин выполняет код с правами бота. Загружай только свой проверенный код.",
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
    """Listens for new Playerok messages and answers using simple keyword rules."""
    greeted_chats = set()
    last_answer_at = {}
    while setting("autoresponder", "0") == "1":
        try:
            key = get_key(uid)
            if not key:
                log.warning("Auto-responder stopped: Playerok account is disconnected")
                break
            async with Account(api_key=key) as acc:
                me = await acc.get_me()
                listener = acc.listener(events=[EventType.NEW_MESSAGE])

                @listener.on(EventType.NEW_MESSAGE)
                async def on_message(event: MessageEvent):
                    message = event.message
                    if (message is None or not message.chat_id or message.is_system
                            or message.author_id == me.id):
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
        "Проверь тексты ответов перед включением.\n"
        "Для возврата объявлений открой «Мои объявления», отметь нужные позиции и подтверди действие.",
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
    try:
        me = await bot.get_me()
        log.info("Started @%s; plugins=%s", me.username, plugin_modules)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
