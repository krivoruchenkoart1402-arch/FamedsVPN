"""
Playerok Universal 1.1
Telegram bot with encrypted API-key linking and a live profile screen.

Railway setup:
- Set BOT_TOKEN
- Set ADMIN_TELEGRAM_ID
- Set FERNET_KEY (generate once with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
- Attach a Railway Volume mounted at /data so the encrypted key survives redeploys.

The PlayerokAPI package is a third-party library, not an official Playerok SDK.
"""
import asyncio
import logging
import os
import sqlite3
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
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
waiting_for_key = set()

def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS playerok_account (
            telegram_id INTEGER PRIMARY KEY,
            encrypted_api_key BLOB NOT NULL,
            username TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn

def cipher():
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY is not configured.")
    return Fernet(FERNET_KEY.encode())

def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID

def get_saved_key(user_id: int):
    with db() as conn:
        row = conn.execute(
            "SELECT encrypted_api_key FROM playerok_account WHERE telegram_id=?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    return cipher().decrypt(row[0]).decode()

def save_account(user_id: int, api_key: str, username: str):
    encrypted = cipher().encrypt(api_key.encode())
    with db() as conn:
        conn.execute(
            """INSERT INTO playerok_account(telegram_id, encrypted_api_key, username)
               VALUES(?,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
               encrypted_api_key=excluded.encrypted_api_key,
               username=excluded.username""",
            (user_id, encrypted, username),
        )
        conn.commit()

def remove_account(user_id: int):
    with db() as conn:
        conn.execute("DELETE FROM playerok_account WHERE telegram_id=?", (user_id,))
        conn.commit()

def menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль", callback_data="profile")
    kb.button(text="🔑 Подключить / сменить API-ключ", callback_data="connect")
    kb.button(text="🔌 Отключить аккаунт", callback_data="disconnect")
    kb.adjust(1)
    return kb.as_markup()

async def fetch_profile(api_key: str):
    async with Account(api_key=api_key) as account:
        try:
            me = await account.get_me()
            balance = me.balance
            return {
                "username": me.username or "Не указан",
                "available": getattr(balance, "available", None) if balance else None,
                "frozen": getattr(balance, "frozen", None) if balance else None,
                "pending": getattr(balance, "pending_income", None) if balance else None,
                "diagnostic": "REST get_me",
            }
        except Exception as rest_error:
            # Do not log the API key or request headers.
            log.warning(
                "Playerok REST profile request failed: type=%s status=%s message=%s",
                type(rest_error).__name__,
                getattr(rest_error, "status_code", "n/a"),
                getattr(rest_error, "message", str(rest_error))[:500],
            )
            # The library documentation also describes this authenticated
            # GraphQL Viewer query. It helps distinguish a broken REST route
            # from a key/authentication problem.
            try:
                result = await account.graphql.execute(
                    "query Viewer { viewer { id username } }",
                    operation_name="Viewer",
                    auth=True,
                )
                viewer = result.get("viewer") if isinstance(result, dict) else None
                if viewer and viewer.get("username"):
                    log.info("Playerok GraphQL Viewer check succeeded.")
                    return {
                        "username": viewer["username"],
                        "available": None,
                        "frozen": None,
                        "pending": None,
                        "diagnostic": "GraphQL Viewer fallback",
                    }
                log.error("Playerok GraphQL Viewer returned no viewer object.")
            except Exception as gql_error:
                log.exception(
                    "Playerok GraphQL Viewer check failed: type=%s status=%s message=%s",
                    type(gql_error).__name__,
                    getattr(gql_error, "status_code", "n/a"),
                    getattr(gql_error, "message", str(gql_error))[:500],
                )
            raise rest_error


def money(value):
    if value is None:
        return "Нет данных"
    try:
        return f"{float(value):,.2f} ₽".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)

@dp.message(CommandStart())
async def start(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Бот закрытый. Доступ только владельцу.")
        return
    try:
        api_key = get_saved_key(message.from_user.id)
    except (InvalidToken, RuntimeError):
        api_key = None
    if api_key:
        try:
            profile = await fetch_profile(api_key)
            await message.answer(
                f"🟢 Бот подключён к аккаунту <b>{profile['username']}</b>.",
                reply_markup=menu(), parse_mode="HTML"
            )
            return
        except Exception:
            log.exception("Saved Playerok key validation failed")
    await message.answer(
        "Привет! Для подключения нажми кнопку ниже и отправь API-ключ Playerok.\n"
        "Ключ будет храниться в зашифрованном виде.",
        reply_markup=menu()
    )

@dp.callback_query(F.data == "connect")
async def connect(call: CallbackQuery):
    if not call.from_user or not is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    waiting_for_key.add(call.from_user.id)
    await call.message.answer(
        "Отправь API-ключ Playerok следующим сообщением.\n"
        "После получения бот попробует удалить сообщение с ключом. "
        "Не отправляй ключ в групповые чаты и никому его не пересылай."
    )
    await call.answer()

@dp.message(F.text)
async def receive_key(message: Message):
    uid = message.from_user.id
    if uid not in waiting_for_key or not is_admin(uid):
        return
    key = (message.text or "").strip()
    waiting_for_key.discard(uid)
    try:
        await message.delete()
    except Exception:
        log.warning("Could not delete the incoming API-key message")
    if not key:
        await message.answer("Пустой ключ. Нажми «Подключить» и попробуй снова.", reply_markup=menu())
        return
    try:
        profile = await fetch_profile(key)
        save_account(uid, key, profile["username"])
        await message.answer(
            f"🟢 Бот подключён к аккаунту <b>{profile['username']}</b>.\n\n"
            "Открой «Профиль», чтобы посмотреть баланс.",
            reply_markup=menu(), parse_mode="HTML"
        )
    except Exception:
        log.exception("Playerok connection check failed")
        await message.answer(
            "❌ Не удалось подключить аккаунт. Проверь API-ключ и срок его действия. "
            "Сам ключ бот не показывает.",
            reply_markup=menu()
        )

@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    if not call.from_user or not is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        key = get_saved_key(call.from_user.id)
        if not key:
            await call.message.answer("Сначала подключи API-ключ Playerok.", reply_markup=menu())
            await call.answer()
            return
        data = await fetch_profile(key)
        await call.message.answer(
            "👤 <b>Профиль Playerok</b>\n\n"
            f"Ник: <b>{data['username']}</b>\n"
            f"Доступно: <b>{money(data['available'])}</b>\n"
            f"Заморожено: <b>{money(data['frozen'])}</b>\n"
            f"Ожидает зачисления: <b>{money(data['pending'])}</b>",
            reply_markup=menu(), parse_mode="HTML"
        )
        await call.answer()
    except Exception:
        log.exception("Profile fetch failed")
        await call.message.answer(
            "Не удалось получить профиль. Возможно, API-ключ истёк или был отозван.",
            reply_markup=menu()
        )
        await call.answer("Ошибка получения профиля")

@dp.callback_query(F.data == "disconnect")
async def disconnect(call: CallbackQuery):
    if not call.from_user or not is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    remove_account(call.from_user.id)
    await call.message.answer("Аккаунт отключён от бота. При необходимости подключи новый ключ.", reply_markup=menu())
    await call.answer("Отключено")

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in Railway Variables.")
    if not ADMIN_ID:
        raise RuntimeError("Set ADMIN_TELEGRAM_ID in Railway Variables.")
    if not FERNET_KEY:
        raise RuntimeError("Set FERNET_KEY in Railway Variables.")
    db().close()
    bot = Bot(BOT_TOKEN)
    try:
        me = await bot.get_me()
        log.info("Bot started: @%s", me.username)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
