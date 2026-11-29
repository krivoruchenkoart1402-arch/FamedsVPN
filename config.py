import os

from dotenv import load_dotenv

load_dotenv()

BOT_NAME = os.getenv("BOT_NAME", "Fameds VPN")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@fenaco")

ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}

TARIFFS = {
    "1m": {"title": "1 месяц", "price": 149},
    "3m": {"title": "3 месяца", "price": 399},
    "12m": {"title": "12 месяцев", "price": 1299},
}
