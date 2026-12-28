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
from PlayerokAPI import Account

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("playerok-universal")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "/data/playerok_universal.sqlite3")

dp = Dispatcher()

# Pending login data is held only in memory. OTPs are never written to SQLite or logs.
pending_logins = {}
last_otp_request = {}
OTP_COOLDOWN = 60


def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account(
            telegram_id INTEGER PRIMARY KEY,
            encrypted_key BLOB NOT NULL,
            username TEXT NOT NULL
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


def save_session(uid: int, cookies: dict, username: str):
    payload = json.dumps(cookies, separators=(",", ":")).encode()
    encrypted = cipher().encrypt(payload)
    with db() as conn:
        conn.execute(
            """INSERT INTO account(telegram_id, encrypted_key, username)
               VALUES(?,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 encrypted_key=excluded.encrypted_key,
                 username=excluded.username""",
            (uid, encrypted, username or "Playerok")
        )
        conn.commit()


def get_session(uid: int):
    with db() as conn:
        row = conn.execute(
            "SELECT encrypted_key FROM account WHERE telegram_id=?", (uid,)
        ).fetchone()
    if not row:
        return None
    try:
        value = cipher().decrypt(row[0])
        data = json.loads(value.decode())
        if not isinstance(data, dict):
            return None
        return data
    except (InvalidToken, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        # Old API-key records cannot be treated as browser sessions. User must reconnect.
        return None


def get_username(uid: int):
    with db() as conn:
        row = conn.execute(
            "SELECT username FROM account WHERE telegram_id=?", (uid,)
        ).fetchone()
    return row[0] if row else "Playerok"


def account_from_session(cookies: dict) -> Account:
    token = cookies.get("token")
    access = cookies.get("access")
    refresh = cookies.get("refresh")

    # PlayerokAPI 0.5.x stores auth in httpx cookies. Account(token=...) also
    # initializes the token cookie and internal bearer-token state.
    acc = Account(token=token or None)
    jar = acc.http.client.cookies
    if access:
        jar.set("access", access, domain=".playerok.com", path="/")
        acc.http._access = access
    if refresh:
        jar.set("refresh", refresh, domain=".playerok.com", path="/")
    return acc


def read_session_cookies(acc: Account) -> dict:
    jar = acc.http.client.cookies
    result = {}
    for name in ("token", "access", "refresh"):
        value = jar.get(name)
        if value:
            result[name] = value
    # Internal state may hold an access token even if cookie domain handling differs.
    if not result.get("token") and getattr(acc.http, "_token", None):
        result["token"] = acc.http._token
    if not result.get("access") and getattr(acc.http, "_access", None):
        result["access"] = acc.http._access
    return result


def keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль и баланс", callback_data="profile")
    kb.button(text="🔑 Подключить / сменить аккаунт", callback_data="connect")
    kb.button(text="🔌 Отключить аккаунт", callback_data="disconnect")
    kb.adjust(1)
    return kb.as_markup()


def value(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


async def finish_login(uid: int, acc: Account, message: Message):
    try:
        # Validate that the session can actually access the Playerok account.
        me = await acc.get_me()
        username = value(me, "username", None) or "Playerok"
        cookies = read_session_cookies(acc)
        if not cookies:
            raise RuntimeError("Playerok did not return session cookies")
        save_session(uid, cookies, str(username))
        pending_logins.pop(uid, None)
        await message.answer(
            f"✅ <b>Аккаунт Playerok подключён</b>\n\n"
            f"Профиль: <b>{html.escape(str(username))}</b>\n"
            "Сессия сохранена в зашифрованном виде.",
            parse_mode="HTML",
            reply_markup=keyboard()
        )
    finally:
        await acc.aclose()


@dp.message(CommandStart())
async def start(message: Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Бот доступен только владельцу.")
    await message.answer(
        "🤖 <b>Playerok Universal</b>\n\n"
        "Подключи аккаунт через подтверждение по электронной почте.\n"
        "Нажми «Подключить аккаунт», введи e-mail, затем код из письма.",
        parse_mode="HTML",
        reply_markup=keyboard()
    )


@dp.message(Command("connect"))
async def connect_command(message: Message):
    if not is_admin(message.from_user.id):
        return
    pending_logins[message.from_user.id] = {"step": "email"}
    await message.answer("📧 Отправь e-mail, привязанный к Playerok.")


@dp.callback_query(F.data == "connect")
async def connect_callback(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    pending_logins[call.from_user.id] = {"step": "email"}
    await call.message.answer("📧 Отправь e-mail, привязанный к Playerok.")
    await call.answer()


@dp.message(F.text)
async def login_input(message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        return
    state = pending_logins.get(uid)
    if not state:
        return

    text = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass

    if state["step"] == "email":
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
            return await message.answer("❌ Проверь формат e-mail и отправь ещё раз.")
        now = time.time()
        previous = last_otp_request.get(uid, 0)
        if now - previous < OTP_COOLDOWN:
            wait = int(OTP_COOLDOWN - (now - previous))
            return await message.answer(f"Подожди {wait} сек. перед повторной отправкой кода.")

        acc = Account()
        try:
            await acc.auth_service.send_otp(text)
            pending_logins[uid] = {"step": "otp", "email": text}
            last_otp_request[uid] = now
            await message.answer(
                "✉️ Если Playerok принял запрос, код отправлен на указанную почту.\n"
                "Введи шестизначный код сюда. Не пересылай его никому."
            )
        except Exception as exc:
            log.warning("Playerok OTP request failed: %s", type(exc).__name__)
            pending_logins.pop(uid, None)
            await message.answer(
                "❌ Не удалось запросить код. Проверь адрес и попробуй позже.\n"
                f"Тип ошибки: <code>{html.escape(type(exc).__name__)}</code>",
                parse_mode="HTML"
            )
        finally:
            await acc.aclose()
        return

    if state["step"] == "otp":
        if not re.fullmatch(r"\d{6}", text):
            return await message.answer("Код должен состоять ровно из 6 цифр.")
        acc = Account()
        try:
            result = await acc.auth_service.confirm_otp(state["email"], text)
            if result.requires_two_factor:
                pending_logins[uid] = {
                    "step": "totp",
                    "email": state["email"],
                    "second_factor": result
                }
                await message.answer(
                    "🔐 Для этого аккаунта включена дополнительная защита.\n"
                    "Введи одноразовый код из приложения-аутентификатора."
                )
                await acc.aclose()
                return
            await finish_login(uid, acc, message)
        except Exception as exc:
            log.warning("Playerok OTP confirmation failed: %s", type(exc).__name__)
            await acc.aclose()
            pending_logins[uid] = {"step": "email"}
            await message.answer(
                "❌ Код не принят или вход не завершён.\n"
                "Нажми «Подключить аккаунт» и запроси новый код.\n"
                f"Тип ошибки: <code>{html.escape(type(exc).__name__)}</code>",
                parse_mode="HTML",
                reply_markup=keyboard()
            )
        return

    if state["step"] == "totp":
        if not re.fullmatch(r"\d{6}", text):
            return await message.answer("Код должен состоять ровно из 6 цифр.")
        acc = Account()
        try:
            await acc.auth_service.confirm_second_factor(state["second_factor"], text)
            await finish_login(uid, acc, message)
        except Exception as exc:
            log.warning("Playerok second factor failed: %s", type(exc).__name__)
            await acc.aclose()
            pending_logins[uid] = {
                "step": "totp",
                "email": state["email"],
                "second_factor": state["second_factor"]
            }
            await message.answer(
                "❌ Дополнительный код не принят. Проверь его и попробуй ещё раз."
            )


@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    cookies = get_session(call.from_user.id)
    if not cookies:
        return await call.answer("Сначала подключи Playerok по e-mail.", show_alert=True)

    acc = account_from_session(cookies)
    try:
        me = await acc.get_me()
        balance = await acc.get_balance()
        username = value(me, "username", get_username(call.from_user.id)) or "—"
        available = value(balance, "available", None)
        frozen = value(balance, "frozen", None)
        pending = value(balance, "pending_income", None)
        if pending is None:
            pending = value(balance, "pendingIncome", None)
        await call.message.answer(
            "👤 <b>Профиль Playerok</b>\n\n"
            f"Имя: <b>{html.escape(str(username))}</b>\n"
            f"Доступно: <b>{html.escape(str(available if available is not None else '—'))}</b>\n"
            f"Заморожено: <b>{html.escape(str(frozen if frozen is not None else '—'))}</b>\n"
            f"Ожидает: <b>{html.escape(str(pending if pending is not None else '—'))}</b>",
            parse_mode="HTML",
            reply_markup=keyboard()
        )
        # Persist refreshed cookie values if Playerok rotated them.
        rotated = read_session_cookies(acc)
        if rotated:
            save_session(call.from_user.id, rotated, str(username))
    except Exception as exc:
        log.warning("Playerok profile request failed: %s", type(exc).__name__)
        await call.message.answer(
            "❌ Не удалось загрузить профиль. Возможно, сессия истекла.\n"
            "Попробуй подключить аккаунт заново."
        )
    finally:
        await acc.aclose()
    await call.answer()


@dp.callback_query(F.data == "disconnect")
async def disconnect(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    pending_logins.pop(call.from_user.id, None)
    with db() as conn:
        conn.execute("DELETE FROM account WHERE telegram_id=?", (call.from_user.id,))
        conn.commit()
    await call.message.answer("🔌 Аккаунт отключён.", reply_markup=keyboard())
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
        log.info("Started @%s; DB=%s", me.username, DB_PATH)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
