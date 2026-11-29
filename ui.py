from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🛒 Купить VPN", callback_data="buy"),
                InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
            ],
            [
                InlineKeyboardButton(text="📱 Мои подписки", callback_data="subs"),
                InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="ref"),
            ],
            [
                InlineKeyboardButton(text="📖 Инструкция", callback_data="instructions"),
                InlineKeyboardButton(text="📄 Документы", callback_data="documents"),
            ],
            [InlineKeyboardButton(text="💬 Поддержка", callback_data="support")],
        ]
    )


def tariff_menu(tariffs: dict) -> InlineKeyboardMarkup:
    rows = []
    for tariff_id, tariff in tariffs.items():
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{tariff['title']} — {tariff['price']} ₽",
                    callback_data=f"tariff:{tariff_id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="home")]
        ]
    )


def device_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🤖 Android", callback_data="device:android"
                ),
                InlineKeyboardButton(
                    text="🍏 iPhone", callback_data="device:ios"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💻 Windows", callback_data="device:windows"
                ),
                InlineKeyboardButton(
                    text="🖥 macOS", callback_data="device:macos"
                ),
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="home")],
        ]
    )


def documents_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔒 Политика конфиденциальности",
                    callback_data="document:privacy",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📃 Пользовательское соглашение",
                    callback_data="document:terms",
                )
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="home")],
        ]
    )
