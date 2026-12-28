import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("playerok-universal")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "/data/playerok_universal.sqlite3")
PLAYEROK_URL = "https://playerok.com/"
LOGIN_TIMEOUT_MS = 90_000

dp = Dispatcher()
pending = {}
last_email_request = {}
EMAIL_COOLDOWN = 60


def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS browser_sessions(
            telegram_id INTEGER PRIMARY KEY,
            encrypted_state BLOB NOT NULL,
            username TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL
        )
    """)
    conn.commit()
    return conn


def cipher():
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY is not configured")
    return Fernet(FERNET_KEY.encode())


def is_admin(uid: int) -> bool:
    return bool(ADMIN_ID and uid == ADMIN_ID)


def save_state(uid: int, state: dict, username: str = ""):
    encrypted = cipher().encrypt(
        json.dumps(state, separators=(",", ":")).encode("utf-8")
    )
    with db() as conn:
        conn.execute(
            """INSERT INTO browser_sessions(telegram_id, encrypted_state, username, updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 encrypted_state=excluded.encrypted_state,
                 username=excluded.username,
                 updated_at=excluded.updated_at""",
            (uid, encrypted, username, int(time.time()))
        )
        conn.commit()


def get_state(uid: int):
    with db() as conn:
        row = conn.execute(
            "SELECT encrypted_state, username FROM browser_sessions WHERE telegram_id=?",
            (uid,)
        ).fetchone()
    if not row:
        return None, ""
    try:
        raw = cipher().decrypt(row[0])
        state = json.loads(raw.decode("utf-8"))
        if isinstance(state, dict):
            return state, row[1] or ""
    except (InvalidToken, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return None, ""


def keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="📧 Подключить через email", callback_data="connect")
    kb.button(text="👤 Проверить аккаунт", callback_data="profile")
    kb.button(text="🔌 Отключить аккаунт", callback_data="disconnect")
    kb.adjust(1)
    return kb.as_markup()


async def click_first_visible(page, selectors, timeout=2500):
    for selector in selectors:
        loc = page.locator(selector).first
        try:
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False


async def find_email_input(page):
    selectors = [
        'input[type="email"]',
        'input[autocomplete="email"]',
        'input[name*="email" i]',
        'input[placeholder*="почт" i]',
        'input[placeholder*="email" i]',
    ]
    for selector in selectors:
        loc = page.locator(selector).first
        try:
            await loc.wait_for(state="visible", timeout=1200)
            return loc
        except Exception:
            pass
    return None


async def find_code_inputs(page):
    selectors = [
        'input[autocomplete="one-time-code"]',
        'input[inputmode="numeric"]',
        'input[name*="code" i]',
        'input[placeholder*="код" i]',
        'input[maxlength="6"]',
    ]
    for selector in selectors:
        loc = page.locator(selector)
        try:
            count = await loc.count()
            if count:
                visible = []
                for i in range(min(count, 8)):
                    item = loc.nth(i)
                    try:
                        await item.wait_for(state="visible", timeout=800)
                        visible.append(item)
                    except Exception:
                        pass
                if visible:
                    return visible
        except Exception:
            pass
    return []


async def click_action_button(page, patterns):
    buttons = page.locator("button")
    try:
        count = await buttons.count()
    except Exception:
        return False
    for i in range(min(count, 60)):
        btn = buttons.nth(i)
        try:
            if not await btn.is_visible():
                continue
            label = (await btn.inner_text()).strip().lower()
            if any(p in label for p in patterns):
                await btn.click(timeout=4000)
                return True
        except Exception:
            continue
    return False


async def begin_browser_login(email: str):
    """Open the real Playerok UI and request its email sign-in code."""
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(headless=True)
    context = await browser.new_context(locale="ru-RU")
    page = await context.new_page()
    try:
        await page.goto(PLAYEROK_URL, wait_until="domcontentloaded", timeout=45_000)

        # The site may expose the profile action as a link or a button.
        await click_first_visible(page, [
            'a:has-text("Профиль")',
            'button:has-text("Профиль")',
            'a:has-text("Войти")',
            'button:has-text("Войти")',
            'text=Профиль',
        ], timeout=3500)

        email_input = await find_email_input(page)
        if email_input is None:
            # Some layouts first show an auth modal after clicking the profile icon.
            await click_first_visible(page, [
                'button:has-text("Войти")',
                'text=Войти',
                'text=Вход',
            ], timeout=2000)
            email_input = await find_email_input(page)

        if email_input is None:
            raise RuntimeError(
                "Не удалось найти поле email на странице Playerok. "
                "Возможно, сайт изменил форму входа."
            )

        await email_input.fill(email)
        sent = await click_action_button(
            page, ["получить код", "отправить код", "продолжить", "войти", "далее"]
        )
        if not sent:
            # Some versions submit the email form with Enter.
            await email_input.press("Enter")

        await page.wait_for_timeout(1200)
        return playwright, browser, context, page
    except Exception:
        await browser.close()
        await playwright.stop()
        raise


async def finish_browser_login(page, code: str):
    fields = await find_code_inputs(page)
    if not fields:
        raise RuntimeError(
            "После отправки email не появилось поле кода. "
            "Проверь, что Playerok принял адрес, и попробуй снова."
        )

    if len(fields) >= 6:
        for field, digit in zip(fields[:6], code):
            await field.fill(digit)
    else:
        await fields[0].fill(code)

    submitted = await click_action_button(
        page, ["подтвердить", "продолжить", "войти", "проверить", "готово"]
    )
    if not submitted:
        await fields[-1].press("Enter")

    await page.wait_for_timeout(1800)

    # Do not bypass CAPTCHA, anti-bot checks, or additional security challenges.
    body = (await page.locator("body").inner_text()).lower()
    if any(term in body for term in ["captcha", "подтвердите, что вы не робот", "проверка безопасности"]):
        raise RuntimeError("Playerok показал проверку безопасности. Пройди её на сайте вручную.")

    still_has_code = bool(await find_code_inputs(page))
    if still_has_code:
        raise RuntimeError(
            "Форма всё ещё ожидает код. Возможно, код неверный или требуется дополнительное подтверждение."
        )

    # A browser session is accepted only if the page now exposes an authenticated profile action.
    profile_visible = False
    for selector in [
        'a:has-text("Профиль")',
        'button:has-text("Профиль")',
        '[aria-label*="профиль" i]',
    ]:
        try:
            await page.locator(selector).first.wait_for(state="visible", timeout=1200)
            profile_visible = True
            break
        except Exception:
            pass

    if not profile_visible:
        # Navigate to the profile route only after the login form has disappeared.
        await page.goto("https://playerok.com/profile", wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(1000)
        body = (await page.locator("body").inner_text()).lower()
        if "войти" in body and "профиль" not in body:
            raise RuntimeError("Playerok не подтвердил вход: профиль остался недоступен.")

    return await page.context.storage_state()


async def get_profile_text(storage_state: dict):
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(headless=True)
    try:
        context = await browser.new_context(storage_state=storage_state, locale="ru-RU")
        page = await context.new_page()
        await page.goto("https://playerok.com/profile", wait_until="domcontentloaded", timeout=35_000)
        await page.wait_for_timeout(1200)
        body = await page.locator("body").inner_text()
        return body[:5000]
    finally:
        await browser.close()
        await playwright.stop()


@dp.message(CommandStart())
async def start(message: Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Бот доступен только владельцу.")
    await message.answer(
        "🤖 <b>Playerok Universal</b>\n\n"
        "Подключение выполняется через страницу входа Playerok: "
        "введи email, затем код из письма.",
        parse_mode="HTML",
        reply_markup=keyboard()
    )


@dp.message(Command("connect"))
async def connect_command(message: Message):
    if not is_admin(message.from_user.id):
        return
    pending[message.from_user.id] = {"step": "email"}
    await message.answer("📧 Отправь email своего аккаунта Playerok.")


@dp.callback_query(F.data == "connect")
async def connect_callback(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    pending[call.from_user.id] = {"step": "email"}
    await call.message.answer("📧 Отправь email своего аккаунта Playerok.")
    await call.answer()


@dp.message(F.text)
async def login_input(message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        return
    state = pending.get(uid)
    if not state:
        return

    text = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass

    if state["step"] == "email":
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
            return await message.answer("❌ Проверь формат email и отправь ещё раз.")

        previous = last_email_request.get(uid, 0)
        remaining = int(EMAIL_COOLDOWN - (time.time() - previous))
        if remaining > 0:
            return await message.answer(f"Подожди {remaining} сек. перед новой попыткой.")

        status = await message.answer("🌐 Открываю страницу входа Playerok…")
        try:
            playwright, browser, context, page = await begin_browser_login(text)
            pending[uid] = {
                "step": "code",
                "email": text,
                "playwright": playwright,
                "browser": browser,
                "context": context,
                "page": page,
            }
            last_email_request[uid] = time.time()
            await status.edit_text(
                "✉️ Playerok открыл форму входа и отправил запрос кода.\n"
                "Введи код из письма сюда. Не отправляй его никому."
            )
        except Exception as exc:
            log.warning("Browser email step failed: %s", type(exc).__name__)
            pending.pop(uid, None)
            await status.edit_text(
                "❌ Не удалось открыть форму входа Playerok.\n"
                f"Причина: <code>{html.escape(str(exc)[:350])}</code>",
                parse_mode="HTML"
            )
        return

    if state["step"] == "code":
        if not re.fullmatch(r"\d{4,8}", text):
            return await message.answer("Введи код из письма (4–8 цифр).")

        status = await message.answer("🔐 Проверяю код на странице Playerok…")
        try:
            page = state["page"]
            storage_state = await finish_browser_login(page, text)
            save_state(uid, storage_state, state["email"])
            await status.edit_text(
                "✅ <b>Вход на странице Playerok подтверждён.</b>\n"
                "Состояние браузера сохранено в зашифрованном виде.\n\n"
                "Нажми «Проверить аккаунт», чтобы проверить, что сессия сохраняется.",
                parse_mode="HTML",
                reply_markup=keyboard()
            )
        except Exception as exc:
            log.warning("Browser code step failed: %s", type(exc).__name__)
            await status.edit_text(
                "❌ Не удалось подтвердить вход.\n"
                f"Причина: <code>{html.escape(str(exc)[:350])}</code>",
                parse_mode="HTML"
            )
        finally:
            try:
                await state["browser"].close()
                await state["playwright"].stop()
            except Exception:
                pass
            pending.pop(uid, None)
        return


@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    storage_state, saved_name = get_state(call.from_user.id)
    if not storage_state:
        return await call.answer("Сначала подключи аккаунт через email.", show_alert=True)

    await call.answer("Проверяю сессию…")
    try:
        body = await get_profile_text(storage_state)
        if "войти" in body.lower() and "выйти" not in body.lower():
            await call.message.answer(
                "⚠️ Сохранённая сессия не открыла профиль. Возможно, Playerok завершил вход."
            )
            return
        # The page text is shown for diagnostics; no guessed balance parsing.
        excerpt = html.escape(body[:2500])
        await call.message.answer(
            "👤 <b>Страница профиля Playerok</b>\n"
            f"Аккаунт: <b>{html.escape(saved_name or 'подключён')}</b>\n\n"
            f"<pre>{excerpt}</pre>",
            parse_mode="HTML",
            reply_markup=keyboard()
        )
    except Exception as exc:
        log.warning("Profile check failed: %s", type(exc).__name__)
        await call.message.answer(
            "❌ Не удалось открыть профиль через сохранённую сессию.\n"
            f"Причина: <code>{html.escape(str(exc)[:250])}</code>"
        )


@dp.callback_query(F.data == "disconnect")
async def disconnect(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    state = pending.pop(call.from_user.id, None)
    if state:
        try:
            await state["browser"].close()
            await state["playwright"].stop()
        except Exception:
            pass
    with db() as conn:
        conn.execute("DELETE FROM browser_sessions WHERE telegram_id=?", (call.from_user.id,))
        conn.commit()
    await call.message.answer("🔌 Сохранённая сессия удалена.", reply_markup=keyboard())
    await call.answer()


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in Railway Variables")
    if not ADMIN_ID:
        raise RuntimeError("Set ADMIN_TELEGRAM_ID in Railway Variables")
    if not FERNET_KEY:
        raise RuntimeError("Set FERNET_KEY in Railway Variables")
    db().close()
    bot = Bot(BOT_TOKEN)
    try:
        me = await bot.get_me()
        log.info("Started @%s; browser login mode enabled", me.username)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
