"""Fameds VPN — main bot application."""
from __future__ import annotations

import asyncio
import html
import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()

from app.config import ADMIN_IDS, BOT_NAME, SUPPORT_USERNAME, TARIFFS
from app.db import (
    get_or_create_user, get_stats, get_user, init_db,
    list_subscriptions, list_users,
)
from app.ui import back_menu, device_menu, documents_menu, main_menu, tariff_menu

logger = logging.getLogger("fameds_vpn")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
dp = Dispatcher()
bot: Bot | None = None


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


@dp.message(CommandStart())
async def start(message: Message):
    if not message.from_user:
        return
    referrer_id = None
    args = (message.text or "").split(maxsplit=1)
    if len(args) > 1 and args[1].startswith("ref"):
        raw = args[1][3:]
        if raw.isascii() and raw.isdigit():
            candidate = int(raw)
            if candidate > 0 and candidate != message.from_user.id:
                referrer_id = candidate
    await get_or_create_user(message.from_user, referrer_id)
    await message.answer(
        f"🌐 <b>{html.escape(BOT_NAME)}</b>\n\n"
        "Добро пожаловать в Fameds VPN!\nВыбери нужный раздел:",
        reply_markup=main_menu(),
    )


@dp.callback_query(F.data == "home")
async def home(callback: CallbackQuery):
    await callback.message.edit_text(
        f"🌐 <b>{html.escape(BOT_NAME)}</b>\n\nВыбери нужный раздел:",
        reply_markup=main_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "buy")
async def buy(callback: CallbackQuery):
    await callback.message.edit_text(
        "💎 <b>Тарифы Fameds VPN</b>\n\n"
        "Выбери подходящий тариф. Оплата пока не подключена.",
        reply_markup=tariff_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:"))
async def tariff(callback: CallbackQuery):
    key = (callback.data or "").partition(":")[2]
    item = TARIFFS.get(key)
    if not item:
        await callback.answer("Тариф не найден.", show_alert=True)
        return
    title = html.escape(str(item["title"]))
    price = f"{int(item['price']):,}".replace(",", " ")
    await callback.message.edit_text(
        f"💎 <b>{title}</b>\nЦена: <b>{price} ₽</b>\n\n"
        "⏳ Оплата ещё не подключена. Выдача VPN-доступа станет доступна "
        "после настройки платёжной системы и сервера.",
        reply_markup=back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "profile")
async def profile(callback: CallbackQuery):
    user = await get_user(callback.from_user.id)
    name = html.escape(callback.from_user.full_name or "Не указано")
    username = f"@{html.escape(callback.from_user.username)}" if callback.from_user.username else "Не указан"
    registered = html.escape(str(user["created_at"])[:10]) if user and user.get("created_at") else "—"
    referrals = int(user.get("referrals", 0)) if user else 0
    await callback.message.edit_text(
        "👤 <b>Мой профиль</b>\n\n"
        f"Имя: {name}\nUsername: {username}\n"
        f"Telegram ID: <code>{callback.from_user.id}</code>\n"
        f"Регистрация: {registered}\nПриглашено друзей: {referrals}\n\n"
        "Статус VPN: <b>не подключён</b>",
        reply_markup=back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "subs")
async def subs(callback: CallbackQuery):
    rows = await list_subscriptions(callback.from_user.id)
    if not rows:
        text = "📦 <b>Мои подписки</b>\n\nУ тебя пока нет активных подписок."
    else:
        details = []
        for row in rows:
            details.append(
                f"• {html.escape(str(row.get('plan_name', '')))}\n"
                f"Статус: {html.escape(str(row.get('status', '')))}\n"
                f"Окончание: {html.escape(str(row.get('expires_at') or 'Не задано'))}"
            )
        text = "📦 <b>Мои подписки</b>\n\n" + "\n\n".join(details)
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@dp.callback_query(F.data == "ref")
async def referral(callback: CallbackQuery):
    if bot is None:
        await callback.answer("Бот не запущен.", show_alert=True)
        return
    info = await bot.get_me()
    if not info.username:
        await callback.answer("Не удалось создать ссылку.", show_alert=True)
        return
    link = f"https://t.me/{info.username}?start=ref{callback.from_user.id}"
    await callback.message.edit_text(
        "🎁 <b>Пригласи друга</b>\n\n"
        "Отправь другу свою ссылку. Количество приглашений учитывается в профиле.\n\n"
        f"<code>{html.escape(link)}</code>",
        reply_markup=back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "instructions")
async def instructions(callback: CallbackQuery):
    await callback.message.edit_text(
        "📲 <b>Инструкции по подключению</b>\n\nВыбери своё устройство:",
        reply_markup=device_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("device:"))
async def device(callback: CallbackQuery):
    name = html.escape((callback.data or "").partition(":")[2])
    await callback.message.edit_text(
        f"📱 <b>{name}</b>\n\n"
        "Инструкция и персональная ссылка появятся после подключения VPN-сервера.",
        reply_markup=back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "documents")
async def documents(callback: CallbackQuery):
    await callback.message.edit_text(
        "📑 <b>Документы Fameds VPN</b>\n\n"
        "Здесь находятся документы сервиса и контакты поддержки.\n\n"
        f"Техническая поддержка: {html.escape(SUPPORT_USERNAME)}",
        reply_markup=documents_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "support")
async def support(callback: CallbackQuery):
    username = SUPPORT_USERNAME.lstrip("@")
    kb = InlineKeyboardBuilder()
    if username:
        kb.button(text="💬 Написать в поддержку", url=f"https://t.me/{username}")
    kb.button(text="⬅️ Назад", callback_data="home")
    kb.adjust(1)
    await callback.message.edit_text(
        "🛠 <b>Техническая поддержка</b>\n\n"
        f"Контакт: {html.escape(SUPPORT_USERNAME)}",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@dp.message(Command("admin"))
async def admin(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    stats = await get_stats()
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Последние пользователи", callback_data="admin:users")
    kb.button(text="📦 Подписки", callback_data="admin:subs")
    kb.adjust(1)
    await message.answer(
        f"🛠 <b>{html.escape(BOT_NAME)} — админ-панель</b>\n\n"
        f"Пользователей: {stats['users']}\nПриглашений: {stats['referrals']}\n"
        f"Подписок: {stats['subscriptions']}\n\n"
        "Платежи и выдача VPN пока не подключены.",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data == "admin:users")
async def admin_users(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    users = await list_users(10)
    details = [
        f"• <code>{int(user['telegram_id'])}</code> — "
        f"{html.escape(str(user.get('name') or '—'))}"
        for user in users
    ]
    text = "👥 <b>Последние пользователи</b>\n\n"
    text += "\n".join(details) if details else "Пользователей пока нет."
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@dp.callback_query(F.data == "admin:subs")
async def admin_subs(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    rows = await list_subscriptions(None)
    details = [
        f"• <code>{int(row['telegram_id'])}</code> — "
        f"{html.escape(str(row.get('plan_name', '')))} — "
        f"{html.escape(str(row.get('status', '')))}"
        for row in rows[:20]
    ]
    text = "📦 <b>Подписки</b>\n\n"
    text += "\n".join(details) if details else "Подписок пока нет."
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@dp.message(Command("id"))
async def my_id(message: Message):
    if message.from_user:
        await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>")


async def main():
    global bot
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения.")
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        await init_db()
        logger.info("Fameds VPN database initialized.")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except TelegramUnauthorizedError:
        logger.error("Неверный BOT_TOKEN.")
        raise
    finally:
        await bot.session.close()
        bot = None


if __name__ == "__main__":
    asyncio.run(main())
