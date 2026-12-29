"""KOSell Rent integration for Playerok Universal.

Per-user encrypted KOSell API keys and a Telegram menu. KOSell's own rent/extend
endpoints perform the billable operation; every charge is preceded by a price
quote and an explicit confirmation in the private bot chat.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from aiogram import F
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken

NAME = "KOSell Rent"
VERSION = "1.0.0-playerok"
DESCRIPTION = "Аренда аккаунтов KOSell, баланс, каталог, продление и управление арендой. API-ключ отдельный для каждого пользователя."

log = logging.getLogger("playerok.kosell")
DB_PATH = os.getenv("DB_PATH", "/data/playerok_universal.sqlite3")
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
HOSTS = ("https://ru.kosell.store", "https://www.kosell.store")
API_SUFFIX = "/api/v1"
CURRENCIES = ("RUB", "USD")
DURATIONS = (3, 24, 72, 168)
WAITING: dict[int, str] = {}
MAP_FLOW: dict[int, dict] = {}
RENT_QUOTES: dict[int, dict] = {}
_SERVICES = None


def _db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS kosell_users(
        telegram_id INTEGER PRIMARY KEY,
        encrypted_api_key BLOB NOT NULL,
        username TEXT NOT NULL DEFAULT '',
        api_host TEXT NOT NULL DEFAULT 'https://ru.kosell.store',
        currency TEXT NOT NULL DEFAULT 'RUB',
        verify_before_issue INTEGER NOT NULL DEFAULT 1,
        updated_at REAL NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS kosell_rentals(
        rental_uid TEXT PRIMARY KEY,
        telegram_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL DEFAULT 0,
        product_name TEXT NOT NULL DEFAULT '',
        login TEXT NOT NULL DEFAULT '',
        hours INTEGER NOT NULL DEFAULT 0,
        expires_at TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )""")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(kosell_users)")]
    if "auto_delivery" not in cols:
        conn.execute("ALTER TABLE kosell_users ADD COLUMN auto_delivery INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS kosell_item_mappings(
        telegram_id INTEGER NOT NULL,
        playerok_item_id TEXT NOT NULL,
        kosell_product_id INTEGER NOT NULL,
        duration_hours INTEGER NOT NULL,
        max_cost_rub REAL NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(telegram_id, playerok_item_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS kosell_orders(
        telegram_id INTEGER NOT NULL,
        deal_id TEXT NOT NULL,
        playerok_item_id TEXT NOT NULL,
        chat_id TEXT NOT NULL DEFAULT '',
        rental_uid TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        last_error TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        PRIMARY KEY(telegram_id, deal_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS kosell_notifications(
        telegram_id INTEGER NOT NULL,
        event_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY(telegram_id, event_key)
    )""")
    conn.commit()
    return conn


def _fernet():
    if not FERNET_KEY:
        raise RuntimeError("На сервере не задан FERNET_KEY. API-ключ не сохранён.")
    return Fernet(FERNET_KEY.encode())


def _user(uid: int):
    with _db() as conn:
        row = conn.execute("SELECT * FROM kosell_users WHERE telegram_id=?", (uid,)).fetchone()
    return dict(row) if row else None


def _api_key(uid: int) -> str | None:
    row = _user(uid)
    if not row:
        return None
    try:
        return _fernet().decrypt(row["encrypted_api_key"]).decode()
    except (InvalidToken, ValueError):
        log.exception("KOSell key decrypt failed for uid=%s", uid)
        return None


def _save_user(uid: int, key: str, username: str, host: str | None = None):
    old = _user(uid)
    host = host or (old["api_host"] if old else HOSTS[0])
    currency = old["currency"] if old else "RUB"
    verify = old["verify_before_issue"] if old else 1
    encrypted = _fernet().encrypt(key.encode())
    with _db() as conn:
        conn.execute("""INSERT INTO kosell_users
            (telegram_id,encrypted_api_key,username,api_host,currency,verify_before_issue,updated_at)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET
            encrypted_api_key=excluded.encrypted_api_key,username=excluded.username,
            api_host=excluded.api_host,updated_at=excluded.updated_at""",
            (uid, encrypted, username, host, currency, verify, time.time()))
        conn.commit()


def _request(uid: int, method: str, path: str, *, params=None, body=None, idempotency_key=None):
    row = _user(uid)
    key = _api_key(uid)
    if not key or not row:
        return False, None, "Сначала подключите свой API-ключ KOSell."
    host = row["api_host"] or HOSTS[0]
    url = host.rstrip("/") + API_SUFFIX + path
    if params:
        from urllib.parse import urlencode
        url += "?" + urlencode(params)
    headers = {"X-API-Key": key, "Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": "Playerok-Universal-KOSellRent/1.0"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    payload = json.dumps(body).encode() if body is not None else None
    # The rent endpoint is retried only with the same idempotency key.
    attempts = 3 if method == "GET" or idempotency_key else 1
    last_error = "Сервис KOSell временно недоступен."
    for _ in range(attempts):
        req = Request(url, data=payload, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return True, data, ""
        except HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8"))
            except Exception:
                data = {}
            detail = data.get("detail", data) if isinstance(data, dict) else {}
            if isinstance(detail, dict):
                last_error = str(detail.get("message") or detail.get("error") or f"HTTP {exc.code}")[:250]
            elif isinstance(detail, str):
                last_error = detail[:250]
            else:
                last_error = f"Ошибка KOSell HTTP {exc.code}"
            if exc.code < 500 and exc.code != 429:
                break
        except (URLError, TimeoutError, ValueError) as exc:
            last_error = f"Ошибка соединения: {type(exc).__name__}"
    return False, None, last_error


def _money(value):
    try:
        return f"{float(value):,.2f}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value or "—")


def _main_kb(uid: int):
    kb = InlineKeyboardBuilder()
    if not _api_key(uid):
        kb.button(text="🔑 Подключить KOSell", callback_data="kr:key")
    else:
        kb.button(text="💳 Баланс KOSell", callback_data="kr:balance")
        kb.button(text="🎮 Каталог аренды", callback_data="kr:products")
        kb.button(text="🧪 Пробный заказ", callback_data="kr:testproducts")
        kb.button(text="📋 Активные аренды", callback_data="kr:active")
        kb.button(text="⚙️ Настройки", callback_data="kr:settings")
        kb.button(text="🤖 Автовыдача Playerok", callback_data="kr:autodelivery")
        kb.button(text="🔄 Заменить API-ключ", callback_data="kr:key")
    kb.adjust(2, 2, 2, 1)
    kb.button(text="🧩 Назад в плагины", callback_data="plugins")
    return kb.as_markup()


def _with_plugins_back(markup):
    """Ensure every KOSell screen has a direct route back to the plugin list."""
    rows = [list(row) for row in markup.inline_keyboard] if markup else []
    if not any(button.callback_data == "plugins" for row in rows for button in row):
        rows.append([InlineKeyboardButton(text="🧩 Назад в плагины", callback_data="plugins")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(target, uid: int, text: str, markup=None):
    """Edit an existing menu where possible to avoid a stack of duplicate menus."""
    markup = _with_plugins_back(markup)
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                await target.message.answer(text, reply_markup=markup, parse_mode="HTML")
        try:
            await target.answer()
        except Exception:
            pass
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML")


async def _balance(uid: int):
    ok, data, error = await asyncio.to_thread(_request, uid, "GET", "/account/balance")
    if not ok:
        return None, error
    return data, ""


async def _home(target, uid: int):
    row = _user(uid)
    if not row:
        text = "<b>KOSell Rent</b>\n\nПодключите собственный API-ключ KOSell. Ключи пользователей не смешиваются."
    else:
        text = ("<b>KOSell Rent</b>\n\n"
                f"Аккаунт: <b>{html.escape(row['username'] or 'подключён')}</b>\n"
                f"Валюта: <b>{html.escape(row['currency'])}</b>\n"
                "\nВыберите действие:")
    await _show(target, uid, text, _main_kb(uid))


async def _key_prompt(c: CallbackQuery, uid: int):
    WAITING[uid] = "api_key"
    await _show(c, uid,
        "<b>Подключение KOSell</b>\n\nОтправьте API-ключ KOSell следующим сообщением в этот личный чат.\n"
        "Сообщение с ключом будет удалено после проверки. Ключ хранится зашифрованным отдельно для вашего Telegram ID.",
        _back_kb())


def _back_kb():
    kb = InlineKeyboardBuilder().button(text="⬅️ Назад", callback_data="kr:home")
    return kb.as_markup()


async def _handle_key(m: Message, uid: int):
    raw = (m.text or "").strip().strip("\"'").strip()
    WAITING.pop(uid, None)
    try:
        await m.delete()
    except Exception:
        pass
    if len(raw) < 20 or any(ch.isspace() for ch in raw):
        return await m.answer("Ключ выглядит некорректно. Откройте раздел «KOSell Rent» кнопкой в главном меню и попробуйте ещё раз.")
    # Temporarily save encrypted, validate balance, and roll back on failure.
    previous = _user(uid)
    try:
        _save_user(uid, raw, "Проверка…")
        ok, data, error = await asyncio.to_thread(_request, uid, "GET", "/account/balance")
        if not ok:
            with _db() as conn:
                if previous:
                    conn.execute("UPDATE kosell_users SET encrypted_api_key=?,username=?,api_host=?,currency=?,verify_before_issue=?,updated_at=? WHERE telegram_id=?",
                        (previous["encrypted_api_key"], previous["username"], previous["api_host"], previous["currency"], previous["verify_before_issue"], previous["updated_at"], uid))
                else:
                    conn.execute("DELETE FROM kosell_users WHERE telegram_id=?", (uid,))
                conn.commit()
            return await m.answer("❌ Не удалось проверить API-ключ: " + html.escape(error))
        username = str(data.get("username") or data.get("login") or data.get("account") or "KOSell") if isinstance(data, dict) else "KOSell"
        _save_user(uid, raw, username)
        await m.answer(f"✅ KOSell подключён: <b>{html.escape(username)}</b>\nБаланс: {_money(data.get('balance_rub'))} ₽ / ${_money(data.get('balance_usd'))}", reply_markup=_main_kb(uid), parse_mode="HTML")
    except Exception as exc:
        log.exception("KOSell key setup failed")
        await m.answer(f"Не удалось сохранить ключ: {type(exc).__name__}. Проверьте FERNET_KEY на Railway.")


async def _products(c: CallbackQuery, uid: int):
    row = _user(uid)
    currency = row["currency"] if row else "RUB"
    ok, data, error = await asyncio.to_thread(_request, uid, "GET", "/rental/products", params={"currency": currency})
    if not ok:
        return await _show(c, uid, "❌ Каталог недоступен: " + html.escape(error), _back_kb())
    if not isinstance(data, list) or not data:
        return await _show(c, uid, "В каталоге пока нет доступных продуктов.", _back_kb())
    kb = InlineKeyboardBuilder()
    lines = ["<b>Каталог KOSell</b>", ""]
    for item in data[:30]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        pid = item["id"]
        name = str(item.get("name") or f"Продукт {pid}")[:50]
        count = item.get("available_accounts", "?")
        lines.append(f"• <b>{html.escape(name)}</b> — доступно: {html.escape(str(count))}")
        kb.button(text=f"{name[:35]} · ID {pid}", callback_data=f"kr:product:{pid}")
    kb.button(text="⬅️ Назад", callback_data="kr:home")
    kb.adjust(1)
    await _show(c, uid, "\n".join(lines), kb.as_markup())


async def _product(c: CallbackQuery, uid: int, pid: int):
    kb = InlineKeyboardBuilder()
    for hours in DURATIONS:
        kb.button(text=f"{hours} ч", callback_data=f"kr:quote:{pid}:{hours}")
    kb.button(text="⬅️ Каталог", callback_data="kr:products")
    kb.adjust(2, 2, 1)
    await _show(c, uid, f"<b>Продукт KOSell ID {pid}</b>\n\nВыберите длительность аренды. Перед выдачей бот покажет стоимость и запросит подтверждение.", kb.as_markup())


async def _quote_rent(c: CallbackQuery, uid: int, pid: int, hours: int):
    ok, data, error = await asyncio.to_thread(_request, uid, "POST", "/rental/calculate-price", body={"product_id": pid, "hours": hours})
    if not ok:
        return await _show(c, uid, "Не удалось рассчитать стоимость: " + html.escape(error), _back_kb())
    row = _user(uid) or {}
    currency = row.get("currency", "RUB")
    amount = (data.get("total_rub") if currency == "RUB" else data.get("total_usd")) if isinstance(data, dict) else None
    if amount is None and isinstance(data, dict):
        amount = data.get("total", data.get("price"))
    if amount is None:
        return await _show(c, uid, "KOSell не вернул проверяемую цену. Аренда не оформлена.", _back_kb())
    RENT_QUOTES[uid] = {"product_id": pid, "hours": hours, "currency": currency,
                        "amount": float(amount), "idempotency_key": str(uuid.uuid4()),
                        "created_at": time.time()}
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить аренду и списание", callback_data=f"kr:rent:{pid}:{hours}")
    kb.button(text="Отмена", callback_data=f"kr:product:{pid}")
    kb.adjust(1)
    await _show(c, uid,
        f"<b>Подтверждение аренды</b>\n\nПродукт: <b>{pid}</b>\nСрок: <b>{hours} ч</b>\n"
        f"Расчётная стоимость: <b>{_money(amount)} ₽</b>\n\n"
        "После подтверждения KOSell спишет стоимость с баланса именно вашего API-аккаунта.", kb.as_markup())


async def _rent(c: CallbackQuery, uid: int, pid: int, hours: int):
    row = _user(uid)
    quote = RENT_QUOTES.get(uid)
    if (not quote or quote.get("product_id") != pid or quote.get("hours") != hours
            or time.time() - quote.get("created_at", 0) > 600):
        return await _show(c, uid, "Расчёт цены устарел. Рассчитайте стоимость заново.", _back_kb())
    idem = quote["idempotency_key"]
    body = {"product_id": pid, "duration_hours": hours, "currency": quote["currency"],
            "max_price": quote["amount"], "idempotency_key": idem,
            "verify_before_issue": bool(row["verify_before_issue"])}
    ok, data, error = await asyncio.to_thread(_request, uid, "POST", "/rental/rent", body=body, idempotency_key=idem)
    if not ok:
        return await _show(c, uid, "❌ KOSell не подтвердил выдачу. Повторно не списываем.\n" + html.escape(error), _back_kb())
    rental_uid = str(data.get("rental_uid") or "") if isinstance(data, dict) else ""
    if (not rental_uid or data.get("product_id") != pid or data.get("duration_hours") != hours
            or data.get("currency_used") != row["currency"]
            or data.get("status") not in {"active", "preparing"} or not data.get("expires_at")):
        return await _show(c, uid, "⚠️ Ответ KOSell не прошёл проверку соответствия продукта, срока или валюты. Повторную покупку не выполняем. Проверьте статус в личном кабинете KOSell.", _back_kb())
    RENT_QUOTES.pop(uid, None)
    okc, credentials, errc = await asyncio.to_thread(_request, uid, "GET", f"/rental/{rental_uid}/credentials")
    login = str(credentials.get("steam_login") or "") if okc and isinstance(credentials, dict) else ""
    password = str(credentials.get("steam_password") or "") if okc and isinstance(credentials, dict) else ""
    product_name = str(data.get("product_name") or data.get("name") or f"Продукт {pid}")
    expires = str(data.get("expires_at") or data.get("expires") or "")
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO kosell_rentals(rental_uid,telegram_id,product_id,product_name,login,hours,expires_at,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (rental_uid, uid, pid, product_name, login, hours, expires, time.time()))
        conn.commit()
    if login and password:
        details = f"\nЛогин: <code>{html.escape(login)}</code>\nПароль: <code>{html.escape(password)}</code>"
    else:
        details = "\nДанные не удалось получить автоматически. Откройте активные аренды и проверьте статус в KOSell."
    await _show(c, uid, f"✅ <b>Аренда создана</b>\nID: <code>{html.escape(rental_uid)}</code>\nСрок: {hours} ч{details}", _back_kb())


async def _active(c: CallbackQuery, uid: int):
    ok, data, error = await asyncio.to_thread(_request, uid, "GET", "/rental/active")
    if not ok:
        return await _show(c, uid, "Не удалось получить активные аренды: " + html.escape(error), _back_kb())
    rows = data if isinstance(data, list) else data.get("rentals", []) if isinstance(data, dict) else []
    if not rows:
        return await _show(c, uid, "Активных аренд не найдено.", _back_kb())
    kb = InlineKeyboardBuilder()
    lines = ["<b>Активные аренды</b>", ""]
    for item in rows[:20]:
        rid = str(item.get("rental_uid") or item.get("uid") or "")
        name = str(item.get("product_name") or item.get("name") or item.get("login") or rid)[:45]
        exp = str(item.get("expires_at") or item.get("expires") or "")[:30]
        lines.append(f"• {html.escape(name)} — {html.escape(exp)}")
        if rid:
            kb.button(text=f"Продлить: {name[:25]}", callback_data=f"kr:extendchoose:{rid}")
            kb.button(text=f"🔐 Steam Guard: {name[:18]}", callback_data=f"kr:steamcode:{rid}")
            kb.button(text=f"🎮 Rockstar код: {name[:18]}", callback_data=f"kr:rockstar:{rid}")
            kb.button(text=f"🔄 Сбросить сессии: {name[:18]}", callback_data=f"kr:logout:{rid}")
            kb.button(text=f"📊 Статус сессий: {name[:18]}", callback_data=f"kr:logoutstatus:{rid}")
            kb.button(text=f"🔑 Сменить пароль: {name[:18]}", callback_data=f"kr:rotate:{rid}")
            kb.button(text=f"📊 Статус пароля: {name[:18]}", callback_data=f"kr:rotatestatus:{rid}")
            kb.button(text=f"⛔ Завершить: {name[:18]}", callback_data=f"kr:terminateask:{rid}")
    kb.button(text="⬅️ Назад", callback_data="kr:home")
    kb.adjust(1)
    await _show(c, uid, "\n".join(lines), kb.as_markup())


async def _extend_quote(c: CallbackQuery, uid: int, rid: str, hours: int):
    ok, data, error = await asyncio.to_thread(_request, uid, "POST", "/rental/calculate-extend-price", body={"rental_uid": rid, "hours": hours})
    if not ok:
        return await _show(c, uid, "Не удалось рассчитать продление: " + html.escape(error), _back_kb())
    amount = data.get("total_rub", data.get("total", data.get("price", "—"))) if isinstance(data, dict) else "—"
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить продление и списание", callback_data=f"kr:extend:{rid}:{hours}")
    kb.button(text="Отмена", callback_data="kr:active")
    kb.adjust(1)
    await _show(c, uid, f"Продлить аренду <code>{html.escape(rid)}</code> на {hours} ч?\nСтоимость: <b>{_money(amount)} ₽</b>\nСписание будет с вашего KOSell-баланса.", kb.as_markup())


async def _extend(c: CallbackQuery, uid: int, rid: str, hours: int):
    row = _user(uid)
    ok, data, error = await asyncio.to_thread(_request, uid, "POST", f"/rental/{rid}/extend", body={"hours": hours, "currency": row["currency"]})
    if not ok:
        return await _show(c, uid, "❌ Продление не подтверждено: " + html.escape(error), _back_kb())
    if (not isinstance(data, dict) or data.get("success") is not True or
            data.get("rental_uid") != rid or data.get("hours_added") != hours or
            data.get("currency") != row["currency"] or not data.get("new_expires_at")):
        return await _show(c, uid, "⚠️ Ответ продления не прошёл проверку. Не повторяйте операцию, пока не проверите аренду в личном кабинете KOSell.", _back_kb())
    await _show(c, uid, f"✅ Продление подтверждено KOSell. Новое окончание: <b>{html.escape(str(data['new_expires_at']))}</b>", _back_kb())


async def _settings(c: CallbackQuery, uid: int):
    row = _user(uid)
    if not row:
        return await _home(c, uid)
    kb = InlineKeyboardBuilder()
    kb.button(text=f"Валюта: {row['currency']} (сменить)", callback_data="kr:currency")
    kb.button(text=f"Проверка перед выдачей: {'вкл' if row['verify_before_issue'] else 'выкл'}", callback_data="kr:verify")
    kb.button(text="🔄 Проверить баланс", callback_data="kr:balance")
    kb.button(text="⬅️ Назад", callback_data="kr:home")
    kb.adjust(1)
    await _show(c, uid, "<b>Настройки KOSell</b>\n\nНастройки относятся только к вашему API-аккаунту.", kb.as_markup())


def _mapping(uid: int, item_id: str):
    with _db() as conn:
        row = conn.execute("SELECT * FROM kosell_item_mappings WHERE telegram_id=? AND playerok_item_id=?",
                           (uid, str(item_id))).fetchone()
    return dict(row) if row else None


def _recursive_value(obj, names, depth=0):
    if depth > 5:
        return None
    if isinstance(obj, dict):
        for name in names:
            value = obj.get(name)
            if value not in (None, ""):
                return value
        for value in obj.values():
            found = _recursive_value(value, names, depth + 1)
            if found not in (None, ""):
                return found
    elif isinstance(obj, list):
        for value in obj[:30]:
            found = _recursive_value(value, names, depth + 1)
            if found not in (None, ""):
                return found
    return None


def _deal_fields(deal, raw):
    def val(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    item = val(deal, "item")
    item_id = val(item, "id") or _recursive_value(raw, ("itemId", "item_id", "lotId", "lot_id"))
    deal_id = val(deal, "id") or _recursive_value(raw, ("dealId", "deal_id", "id"))
    chat_id = (val(deal, "chat_id") or val(val(deal, "chat"), "id")
               or _recursive_value(raw, ("chatId", "chat_id")))
    return (str(deal_id or ""), str(item_id or ""), str(chat_id or ""))


async def handle_playerok_deal(uid: int, deal, raw, account, bot):
    """Called by the Playerok NEW_DEAL listener. Charges only mapped, opted-in orders.

    A per-item RUB ceiling is mandatory. A deterministic idempotency key prevents
    duplicate supplier rentals when Playerok emits the same event more than once.
    """
    row = _user(uid)
    if not row or not row.get("auto_delivery", 0):
        return
    deal_id, item_id, chat_id = _deal_fields(deal, raw)
    if not deal_id or not item_id:
        return
    raw_status = deal.get("status") if isinstance(deal, dict) else getattr(deal, "status", None)
    status = str(getattr(raw_status, "value", None) or getattr(raw_status, "name", None) or raw_status or "").upper()
    # Do not buy from KOSell until Playerok reports a paid/closed deal state.
    if status not in {"PAID", "CLOSED", "COMPLETED", "SUCCESS"}:
        log.info("KOSell auto delivery skipped: deal %s has non-paid status %s", deal_id, status or "unknown")
        return
    mapping = _mapping(uid, item_id)
    if not mapping or not mapping["enabled"]:
        return
    if not chat_id:
        await bot.send_message(uid,
            f"⚠️ Заказ Playerok #{html.escape(deal_id)} привязан к KOSell, но ID чата не найден. "
            "Списание не выполнялось. Проверьте заказ вручную.")
        return
    if float(mapping["max_cost_rub"] or 0) <= 0:
        await bot.send_message(uid,
            f"⚠️ Для объявления {html.escape(item_id)} не задан положительный лимит стоимости. "
            "Автовыдача остановлена без списания.")
        return

    with _db() as conn:
        old = conn.execute("SELECT * FROM kosell_orders WHERE telegram_id=? AND deal_id=?",
                           (uid, deal_id)).fetchone()
        if old and old["status"] == "delivered":
            return
        if old and old["status"] == "processing" and time.time() - old["updated_at"] < 120:
            return
        conn.execute("""INSERT INTO kosell_orders
            (telegram_id,deal_id,playerok_item_id,chat_id,rental_uid,status,last_error,updated_at)
            VALUES(?,?,?,?,?,'processing','',?)
            ON CONFLICT(telegram_id,deal_id) DO UPDATE SET
            chat_id=excluded.chat_id,status='processing',last_error='',updated_at=excluded.updated_at""",
            (uid, deal_id, item_id, chat_id, old["rental_uid"] if old else "", time.time()))
        conn.commit()

    idem = f"playerok-universal:{uid}:{deal_id}"
    rental_uid = str(old["rental_uid"] or "") if old else ""
    try:
        if not rental_uid:
            okq, quote, errq = await asyncio.to_thread(
                _request, uid, "POST", "/rental/calculate-price",
                body={"product_id": int(mapping["kosell_product_id"]), "hours": int(mapping["duration_hours"])})
            if not okq:
                raise RuntimeError("Расчёт цены KOSell: " + errq)
            try:
                quoted = float(quote.get("total_rub", quote.get("total", quote.get("price"))))
            except (TypeError, ValueError):
                raise RuntimeError("KOSell не вернул проверяемую стоимость в RUB")
            if quoted <= 0 or quoted > float(mapping["max_cost_rub"]):
                raise RuntimeError(f"Цена {quoted:.2f} ₽ превышает лимит {float(mapping['max_cost_rub']):.2f} ₽")
            user = _user(uid)
            body = {"product_id": int(mapping["kosell_product_id"]),
                    "duration_hours": int(mapping["duration_hours"]),
                    "currency": "RUB", "max_price": float(mapping["max_cost_rub"]),
                    "idempotency_key": idem,
                    "verify_before_issue": bool(user["verify_before_issue"])}
            ok, data, error = await asyncio.to_thread(
                _request, uid, "POST", "/rental/rent", body=body, idempotency_key=idem)
            if not ok:
                raise RuntimeError("Выдача KOSell: " + error)
            expected = {"product_id": int(mapping["kosell_product_id"]),
                        "duration_hours": int(mapping["duration_hours"]),
                        "currency_used": "RUB"}
            if (not isinstance(data, dict)
                    or any(str(data.get(k, "")).upper() != str(v).upper() for k, v in expected.items())
                    or not data.get("expires_at")
                    or data.get("status") not in {"active", "preparing"}):
                raise RuntimeError("Ответ KOSell не совпал с выбранным продуктом, сроком или валютой. Проверьте историю операций; повторная покупка не выполняется.")
            rental_uid = str(data.get("rental_uid") or "")
            if not rental_uid:
                raise RuntimeError("KOSell не вернул ID аренды; проверьте историю операций, не повторяйте заказ")
            with _db() as conn:
                conn.execute("UPDATE kosell_orders SET rental_uid=?,updated_at=? WHERE telegram_id=? AND deal_id=?",
                             (rental_uid, time.time(), uid, deal_id))
                conn.commit()

        # A newly created active rental is already ready; only preparing rentals
        # need polling. On retry after an interrupted request, query delivery state.
        if rental_uid and (not old or not old["rental_uid"]):
            ready_now = data.get("status") == "active"
        else:
            ready_now = False
        if not ready_now:
            for _ in range(5):
                okd, delivery_state, errd = await asyncio.to_thread(
                    _request, uid, "GET", f"/rental/delivery/{rental_uid}")
                if okd and isinstance(delivery_state, dict):
                    if delivery_state.get("rental_uid") != rental_uid:
                        raise RuntimeError("ID аренды в ответе KOSell не совпал")
                    state = delivery_state.get("state")
                    if state == "ready":
                        ready_now = True
                        break
                    if state == "failed":
                        raise RuntimeError("KOSell сообщил, что подготовка аренды завершилась ошибкой")
                await asyncio.sleep(4)
            if not ready_now:
                raise RuntimeError("Аренда KOSell ещё готовится. Повторная покупка не выполнялась; проверьте заказ позже.")
        okc, credentials, errc = await asyncio.to_thread(
            _request, uid, "GET", f"/rental/{rental_uid}/credentials")
        if not okc or not isinstance(credentials, dict):
            raise RuntimeError("Аренда создана, но данные пока не получены: " + errc)
        login = str(credentials.get("steam_login") or credentials.get("login") or "")
        password = str(credentials.get("steam_password") or credentials.get("password") or "")
        if not login or not password:
            raise RuntimeError("KOSell не вернул логин и пароль; проверьте аренду вручную")
        text = ("✅ Аренда готова!\n"
                f"Логин: {login}\nПароль: {password}\n"
                f"Срок: {int(mapping['duration_hours'])} ч\n"
                f"ID аренды: {rental_uid}\n"
                "Не передавайте эти данные третьим лицам.")
        await account.send_message(chat_id, text)
        with _db() as conn:
            conn.execute("UPDATE kosell_orders SET status='delivered',last_error='',updated_at=? WHERE telegram_id=? AND deal_id=?",
                         (time.time(), uid, deal_id))
            conn.commit()
        with _db() as conn:
            conn.execute("INSERT OR REPLACE INTO kosell_rentals(rental_uid,telegram_id,product_id,product_name,login,hours,expires_at,created_at) VALUES(?,?,?,?,?,?,?,?)",
                         (rental_uid, uid, int(mapping['kosell_product_id']), "Playerok order " + deal_id,
                          login, int(mapping['duration_hours']), str(credentials.get("expires_at") or ""), time.time()))
            conn.commit()
        await bot.send_message(uid, f"✅ Заказ Playerok #{html.escape(deal_id)} выдан. KOSell аренда: <code>{html.escape(rental_uid)}</code>", parse_mode="HTML")
    except Exception as exc:
        log.exception("KOSell auto delivery failed for deal=%s", deal_id)
        with _db() as conn:
            conn.execute("UPDATE kosell_orders SET status='needs_attention',last_error=?,updated_at=? WHERE telegram_id=? AND deal_id=?",
                         (str(exc)[:500], time.time(), uid, deal_id))
            conn.commit()
        await bot.send_message(uid,
            f"⚠️ Автовыдача заказа Playerok #{html.escape(deal_id)} остановлена. "
            f"Не оформляйте аренду повторно вручную, пока не проверите историю KOSell.\n"
            f"Причина: {html.escape(str(exc)[:350])}", parse_mode="HTML")


def _obj_value(obj, *names, default=None):
    for name in names:
        if isinstance(obj, dict) and name in obj:
            value = obj.get(name)
        else:
            value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _enum_value(value):
    return str(getattr(value, "value", None) or getattr(value, "name", None) or value or "").strip()


def _event_payload(event, name):
    value = _obj_value(event, name)
    if value is not None:
        return value
    raw = _obj_value(event, "raw", default={}) or {}
    if isinstance(raw, dict):
        return raw.get(name) or raw.get(name.lower()) or raw.get("data", {}).get(name) if isinstance(raw.get("data", {}), dict) else raw.get(name)
    return None


def _dedup_notification(uid: int, event_key: str, kind: str) -> bool:
    with _db() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO kosell_notifications(telegram_id,event_key,kind,created_at) VALUES(?,?,?,?)",
                           (uid, event_key[:240], kind, time.time()))
        conn.commit()
        return cur.rowcount == 1


def _support_message(message):
    """Return True only when the payload positively identifies Playerok support/system sender."""
    author = _obj_value(message, "author", "sender", "user", default={}) or {}
    candidates = [
        _obj_value(message, "author_type", "sender_type", "role", "author_role", "type", default=""),
        _obj_value(author, "type", "role", "user_type", "kind", default=""),
        _obj_value(message, "is_support", "from_support", "is_admin", "is_system", default=False),
        _obj_value(author, "is_support", "is_admin", default=False),
    ]
    joined = " ".join(_enum_value(v).lower() for v in candidates)
    if any(v is True for v in candidates):
        return True
    return any(token in joined for token in ("support", "moderator", "admin", "operator", "техподдерж", "поддержк", "сотрудник"))


async def handle_playerok_event(uid: int, event, account, bot):
    """Send deduplicated private notifications for support messages and completed withdrawals.

    Withdrawal notices are sent only when the transaction payload explicitly marks a
    withdrawal as completed/successful. Balance changes alone never count as a withdrawal.
    """
    event_type = _enum_value(_obj_value(event, "type", default="")).upper()
    raw = _obj_value(event, "raw", default={}) or {}

    if "NEW_MESSAGE" in event_type:
        message = _event_payload(event, "message")
        if not message or not _support_message(message):
            return
        msg_id = _obj_value(message, "id", "message_id", default="")
        chat_id = _obj_value(message, "chat_id", "chatId", default="")
        text = str(_obj_value(message, "text", "content", "body", default="Сообщение от поддержки Playerok"))[:700]
        key = f"support:{msg_id or chat_id}:{hash(text)}"
        if not _dedup_notification(uid, key, "support_message"):
            return
        await bot.send_message(uid,
            "📩 <b>Новое сообщение от поддержки Playerok</b>\n\n" + html.escape(text),
            parse_mode="HTML")
        return

    if "NEW_TRANSACTION" in event_type:
        tx = _event_payload(event, "transaction") or raw
        tx_type = _enum_value(_obj_value(tx, "type", "kind", "operation", "transaction_type", default="")).lower()
        status = _enum_value(_obj_value(tx, "status", "state", "payment_status", default="")).lower()
        is_withdrawal = any(x in tx_type for x in ("withdraw", "payout", "вывод"))
        completed = any(x in status for x in ("completed", "success", "succeeded", "paid", "done", "успеш", "заверш"))
        if not (is_withdrawal and completed):
            return
        tx_id = _obj_value(tx, "id", "transaction_id", "uid", default="")
        amount = _obj_value(tx, "amount", "sum", "value", default="")
        currency = _obj_value(tx, "currency", default="₽")
        key = f"withdrawal:{tx_id or str(amount)+':'+status}"
        if not _dedup_notification(uid, key, "withdrawal_completed"):
            return
        await bot.send_message(uid,
            f"✅ <b>Вывод средств Playerok завершён</b>\nСумма: <b>{html.escape(str(amount))} {html.escape(str(currency))}</b>\nID операции: <code>{html.escape(str(tx_id or '—'))}</code>",
            parse_mode="HTML")


async def open_menu(callback: CallbackQuery, services):
    """Called by Playerok Universal's plugin directory; menu is button-only."""
    await _home(callback, callback.from_user.id)


async def _playerok_items(c: CallbackQuery, uid: int):
    if _SERVICES is None:
        return await _show(c, uid, "Не удалось открыть аккаунт Playerok.", _back_kb())
    try:
        account = await _SERVICES.account(uid)
        async with account as acc:
            # Load only active listings belonging to this authenticated Playerok account.
            items = await _SERVICES.get_my_items(acc)
        kb = InlineKeyboardBuilder()
        lines = ["<b>Выберите объявление Playerok</b>", ""]
        for item in items[:40]:
            item_id = str(getattr(item, "id", ""))
            if not item_id:
                continue
            name = str(getattr(item, "name", "Объявление"))[:48]
            kb.button(text=f"{name} · {item_id[:12]}", callback_data=f"kr:mapitem:{item_id}")
            lines.append(f"• {html.escape(name)} — ID <code>{html.escape(item_id)}</code>")
        kb.button(text="✖️ Отмена", callback_data="kr:autodelivery")
        kb.adjust(1)
        if len(lines) == 2:
            return await _show(c, uid, "Не найдено активных объявлений Playerok.", kb.as_markup())
        await _show(c, uid, "\n".join(lines), kb.as_markup())
    except Exception as exc:
        log.exception("Could not load Playerok items for KOSell mapping")
        await _show(c, uid, f"Не удалось загрузить объявления Playerok: {html.escape(type(exc).__name__)}", _back_kb())


async def setup(dp, services):
    global _SERVICES
    _SERVICES = services
    bot = services.bot

    @dp.callback_query(F.data.startswith("kr:"))
    async def kosell_callbacks(c: CallbackQuery):
        uid = c.from_user.id
        if not c.message or c.message.chat.type != "private":
            await c.answer("Откройте KOSell Rent в личном чате с ботом.", show_alert=True)
            return
        parts = (c.data or "").split(":")
        action = parts[1] if len(parts) > 1 else "home"
        try:
            if action == "home": await _home(c, uid)
            elif action == "key": await _key_prompt(c, uid)
            elif action == "balance":
                data, error = await _balance(uid)
                if error: await _show(c, uid, "❌ " + html.escape(error), _back_kb())
                else: await _show(c, uid, f"<b>Баланс KOSell</b>\nRUB: <b>{_money(data.get('balance_rub'))} ₽</b>\nUSD: <b>${_money(data.get('balance_usd'))}</b>", _back_kb())
            elif action == "testproducts":
                # Demo flow deliberately never calls /rental/rent and never charges KOSell.
                if not _api_key(uid):
                    return await _show(c, uid, "Сначала подключите KOSell, чтобы загрузить список игр. Пробный заказ не списывает деньги.", _main_kb(uid))
                row = _user(uid) or {}
                ok, data, error = await asyncio.to_thread(_request, uid, "GET", "/rental/products", params={"currency": row.get("currency", "RUB")})
                if not ok:
                    return await _show(c, uid, "Не удалось загрузить список игр: " + html.escape(error), _back_kb())
                products = data if isinstance(data, list) else data.get("products", []) if isinstance(data, dict) else []
                kb = InlineKeyboardBuilder()
                lines = ["<b>🧪 Пробный заказ</b>", "", "Выберите игру. Будут показаны демонстрационные данные — аренда не создаётся и деньги не списываются.", ""]
                count = 0
                for item in products[:40]:
                    if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                        continue
                    pid = item["id"]
                    name = str(item.get("name") or f"Игра {pid}")[:40]
                    kb.button(text=f"🎮 {name}", callback_data=f"kr:testproduct:{pid}")
                    lines.append("• " + html.escape(name))
                    count += 1
                if not count:
                    return await _show(c, uid, "В каталоге KOSell нет игр для демонстрации.", _back_kb())
                kb.button(text="⬅️ Назад", callback_data="kr:home")
                kb.adjust(1)
                await _show(c, uid, "\n".join(lines), kb.as_markup())
            elif action == "testproduct":
                pid = int(parts[2])
                if pid <= 0:
                    raise ValueError("Некорректный ID игры")
                row = _user(uid) or {}
                ok, data, error = await asyncio.to_thread(_request, uid, "GET", "/rental/products", params={"currency": row.get("currency", "RUB")})
                if not ok:
                    return await _show(c, uid, "Не удалось проверить игру: " + html.escape(error), _back_kb())
                products = data if isinstance(data, list) else data.get("products", []) if isinstance(data, dict) else []
                selected = next((x for x in products if isinstance(x, dict) and x.get("id") == pid), None)
                if not selected:
                    return await _show(c, uid, "Игра не найдена в текущем каталоге. Обновите список.", _back_kb())
                name = str(selected.get("name") or f"Игра {pid}")
                demo_tag = secrets.token_hex(3).upper()
                demo_login = f"demo_{demo_tag.lower()}@example.test"
                demo_password = "DEMO-" + secrets.token_urlsafe(9)
                demo_guard = "".join(secrets.choice("0123456789") for _ in range(5))
                text = ("<b>🧪 ПРОБНЫЙ ЗАКАЗ — ДЕМО</b>\n\n"
                        f"Игра: <b>{html.escape(name)}</b>\n"
                        f"Номер теста: <code>TEST-{demo_tag}</code>\n\n"
                        f"Логин (пример): <code>{html.escape(demo_login)}</code>\n"
                        f"Пароль (пример): <code>{html.escape(demo_password)}</code>\n"
                        f"Демонстрационный код: <code>{demo_guard}</code>\n\n"
                        "<b>Это вымышленные тестовые данные.</b> Они не подходят для входа в настоящую игру.\n"
                        "Заказ создан только внутри демонстрации: KOSell не списывал баланс, аренда не оформлялась, Playerok-заказ не создавался.")
                kb = InlineKeyboardBuilder()
                kb.button(text="🧪 Пройти ещё раз", callback_data="kr:testproducts")
                kb.button(text="⬅️ В меню KOSell", callback_data="kr:home")
                kb.adjust(1)
                await _show(c, uid, text, kb.as_markup())
            elif action == "products": await _products(c, uid)
            elif action == "product": await _product(c, uid, int(parts[2]))
            elif action == "quote": await _quote_rent(c, uid, int(parts[2]), int(parts[3]))
            elif action == "rent": await _rent(c, uid, int(parts[2]), int(parts[3]))
            elif action == "active": await _active(c, uid)
            elif action == "extendchoose":
                rid = parts[2]
                kb = InlineKeyboardBuilder()
                for h in (3, 24, 72, 168): kb.button(text=f"+{h} ч", callback_data=f"kr:extendquote:{rid}:{h}")
                kb.button(text="⬅️ Назад", callback_data="kr:active")
                kb.adjust(2, 2, 1)
                await _show(c, uid, f"Выберите срок продления аренды <code>{html.escape(rid)}</code>.", kb.as_markup())
            elif action == "extendquote": await _extend_quote(c, uid, parts[2], int(parts[3]))
            elif action == "extend": await _extend(c, uid, parts[2], int(parts[3]))
            elif action == "steamcode":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "GET", f"/rental/{rid}/code")
                if not ok: await _show(c, uid, "Не удалось получить Steam Guard: " + html.escape(error), _back_kb())
                else:
                    code = _obj_value(data, "code", "steam_guard_code", default="Код пока недоступен")
                    await _show(c, uid, f"<b>Steam Guard</b>\nАренда: <code>{html.escape(rid)}</code>\nКод: <code>{html.escape(str(code))}</code>", _back_kb())
            elif action == "rockstar":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "POST", f"/rental/{rid}/rockstar-code")
                if not ok:
                    await _show(c, uid, "Не удалось получить Rockstar-код: " + html.escape(error), _back_kb())
                else:
                    code = _obj_value(data, "code", default="Новый код ещё не найден")
                    state = _obj_value(data, "status", default="")
                    await _show(c, uid, f"<b>Rockstar</b>\nСтатус: {html.escape(str(state))}\nКод: <code>{html.escape(str(code))}</code>", _back_kb())
            elif action == "logout":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "POST", f"/rental/{rid}/full-logout")
                await _show(c, uid, ("✅ Сброс сессий запущен." if ok else "❌ " + html.escape(error)) + "\nПроверяйте статус кнопкой «Статус сессий».", _back_kb())
            elif action == "logoutstatus":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "GET", f"/rental/{rid}/full-logout/status")
                await _show(c, uid, ("<b>Статус сброса сессий</b>\n" + html.escape(json.dumps(data, ensure_ascii=False)[:1200])) if ok else "❌ " + html.escape(error), _back_kb())
            elif action == "rotate":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "POST", f"/rental/{rid}/rotate-password")
                await _show(c, uid, ("✅ Смена пароля запущена." if ok else "❌ " + html.escape(error)) + "\nПроверяйте результат кнопкой «Статус пароля».", _back_kb())
            elif action == "rotatestatus":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "GET", f"/rental/{rid}/rotate-password/status")
                await _show(c, uid, ("<b>Статус смены пароля</b>\n" + html.escape(json.dumps(data, ensure_ascii=False)[:1200])) if ok else "❌ " + html.escape(error), _back_kb())
            elif action == "terminateask":
                rid = parts[2]
                kb = InlineKeyboardBuilder().button(text="Да, завершить аренду", callback_data=f"kr:terminate:{rid}").button(text="Отмена", callback_data="kr:active")
                await _show(c, uid, f"<b>Завершить аренду?</b>\n<code>{html.escape(rid)}</code>\nДействие может быть необратимым.", kb.as_markup())
            elif action == "terminate":
                rid = parts[2]
                ok, data, error = await asyncio.to_thread(_request, uid, "POST", f"/rental/{rid}/terminate")
                await _show(c, uid, ("✅ Запрос на завершение аренды отправлен." if ok else "❌ " + html.escape(error)), _back_kb())
            elif action == "settings": await _settings(c, uid)
            elif action == "autodelivery":
                with _db() as conn:
                    maps = conn.execute("SELECT * FROM kosell_item_mappings WHERE telegram_id=? ORDER BY playerok_item_id", (uid,)).fetchall()
                enabled = bool(_user(uid).get("auto_delivery", 0))
                kb = InlineKeyboardBuilder()
                kb.button(text=("⏸ Выключить автовыдачу" if enabled else "▶️ Включить автовыдачу"), callback_data="kr:autotoggle")
                kb.button(text="➕ Добавить товар", callback_data="kr:mapadd")
                for r in maps:
                    item_id = str(r['playerok_item_id'])
                    kb.button(text=f"{'🟢' if r['enabled'] else '⚪'} {item_id[:18]} · {r['duration_hours']}ч", callback_data=f"kr:maptoggle:{item_id}")
                    kb.button(text="✏️ Изменить", callback_data=f"kr:mapedit:{item_id}")
                    kb.button(text="🗑 Удалить", callback_data=f"kr:mapdel:{item_id}")
                kb.button(text="⬅️ Назад", callback_data="kr:home")
                kb.adjust(1)
                lines = ["<b>Автовыдача Playerok</b>", "Статус: " + ("🟢 включена" if enabled else "🔴 выключена"), ""]
                lines += [f"Объявление <code>{html.escape(str(r['playerok_item_id']))}</code> → KOSell {r['kosell_product_id']}, {r['duration_hours']} ч, лимит {r['max_cost_rub']:.2f} ₽" for r in maps]
                if not maps: lines.append("Пока нет привязанных товаров.")
                lines += ["", "Добавление и удаление выполняются кнопками ниже.", "KOSell спишет стоимость аренды с баланса вашего API-аккаунта только при подходящем оплаченном заказе и в пределах установленного лимита."]
                await _show(c, uid, "\n".join(lines), kb.as_markup())
            elif action == "mapadd":
                MAP_FLOW[uid] = {"step": "item"}
                await _playerok_items(c, uid)
            elif action == "mapitem":
                item_id = ":".join(parts[2:])
                if not item_id or len(item_id) > 128:
                    raise ValueError("Некорректный ID объявления")
                MAP_FLOW[uid] = {"step": "product", "playerok_item_id": item_id}
                row = _user(uid) or {}
                ok, products, error = await asyncio.to_thread(_request, uid, "GET", "/rental/products", params={"currency": row.get("currency", "RUB")})
                if not ok:
                    raise RuntimeError(error)
                kb = InlineKeyboardBuilder(); lines = ["<b>Выберите продукт KOSell</b>", ""]
                for product in (products if isinstance(products, list) else [])[:30]:
                    if not isinstance(product, dict) or not isinstance(product.get("id"), int): continue
                    pid = product["id"]; name = str(product.get("name") or f"Продукт {pid}")[:38]
                    kb.button(text=f"{name} · ID {pid}", callback_data=f"kr:mapproduct:{pid}")
                    lines.append(f"• {html.escape(name)} — ID {pid}")
                kb.button(text="✖️ Отмена", callback_data="kr:autodelivery"); kb.adjust(1)
                await _show(c, uid, "\n".join(lines) if len(lines)>2 else "Каталог KOSell пуст.", kb.as_markup())
            elif action == "mapproduct":
                pid = int(parts[2]); MAP_FLOW[uid] = {**MAP_FLOW.get(uid, {}), "kosell_product_id": pid, "step": "duration"}
                kb = InlineKeyboardBuilder()
                for h in DURATIONS: kb.button(text=f"{h} ч", callback_data=f"kr:mapduration:{h}")
                kb.button(text="✖️ Отмена", callback_data="kr:autodelivery"); kb.adjust(2,2,1)
                await _show(c, uid, f"Выбран продукт KOSell ID {pid}.\nТеперь выберите срок аренды:", kb.as_markup())
            elif action == "mapduration":
                hours = int(parts[2])
                if hours not in DURATIONS or uid not in MAP_FLOW: raise ValueError("Сначала начните добавление товара заново")
                MAP_FLOW[uid]["hours"] = hours; MAP_FLOW[uid]["step"] = "limit"
                kb = InlineKeyboardBuilder()
                for amount in (100, 250, 500, 1000, 2000):
                    kb.button(text=f"{amount} ₽", callback_data=f"kr:maplimit:{amount}")
                kb.button(text="✍️ Другая сумма", callback_data="kr:maplimit:custom")
                kb.button(text="✖️ Отмена", callback_data="kr:autodelivery")
                kb.adjust(2, 2, 1, 1)
                await _show(c, uid, f"Срок: {hours} ч.\n\nВыберите максимальную стоимость аренды в рублях. Если цена KOSell выше лимита, аренда не оформляется.", kb.as_markup())
            elif action == "maplimit":
                if uid not in MAP_FLOW or MAP_FLOW[uid].get("step") != "limit":
                    raise ValueError("Сначала настройте привязку товара")
                if len(parts) < 3 or parts[2] == "custom":
                    kb = InlineKeyboardBuilder().button(text="✖️ Отмена", callback_data="kr:autodelivery")
                    await _show(c, uid, "Отправьте максимальную стоимость в рублях одним сообщением, например 500.", kb.as_markup())
                    return
                limit = float(parts[2])
                flow = MAP_FLOW[uid]
                with _db() as conn:
                    conn.execute("""INSERT INTO kosell_item_mappings(telegram_id,playerok_item_id,kosell_product_id,duration_hours,max_cost_rub,enabled)
                        VALUES(?,?,?,?,?,1) ON CONFLICT(telegram_id,playerok_item_id) DO UPDATE SET
                        kosell_product_id=excluded.kosell_product_id,duration_hours=excluded.duration_hours,max_cost_rub=excluded.max_cost_rub,enabled=1""",
                        (uid, flow["playerok_item_id"], flow["kosell_product_id"], flow["hours"], limit)); conn.commit()
                MAP_FLOW.pop(uid, None)
                kb = InlineKeyboardBuilder().button(text="⬅️ К привязкам", callback_data="kr:autodelivery")
                await _show(c, uid, f"Привязка сохранена. Лимит: {limit:.2f} ₽.", kb.as_markup())
            elif action == "maptoggle":
                item_id = ":".join(parts[2:])
                with _db() as conn:
                    conn.execute("UPDATE kosell_item_mappings SET enabled=1-enabled WHERE telegram_id=? AND playerok_item_id=?", (uid, item_id)); conn.commit()
                kb = InlineKeyboardBuilder().button(text="⬅️ К привязкам", callback_data="kr:autodelivery")
                await _show(c, uid, "Статус привязки изменён.", kb.as_markup())
            elif action == "mapedit":
                item_id = ":".join(parts[2:])
                existing = _mapping(uid, item_id)
                if not existing: raise ValueError("Привязка не найдена")
                MAP_FLOW[uid] = {"step": "product", "playerok_item_id": item_id, "editing": True}
                row = _user(uid) or {}
                ok, products, error = await asyncio.to_thread(_request, uid, "GET", "/rental/products", params={"currency": row.get("currency", "RUB")})
                if not ok: raise RuntimeError(error)
                kb = InlineKeyboardBuilder(); lines = ["<b>Изменить продукт KOSell</b>", ""]
                for product in (products if isinstance(products, list) else [])[:30]:
                    if not isinstance(product, dict) or not isinstance(product.get("id"), int): continue
                    pid = product["id"]; name = str(product.get("name") or f"Продукт {pid}")[:38]
                    kb.button(text=f"{name} · ID {pid}", callback_data=f"kr:mapproduct:{pid}")
                    lines.append(f"• {html.escape(name)} — ID {pid}")
                kb.button(text="✖️ Отмена", callback_data="kr:autodelivery"); kb.adjust(1)
                await _show(c, uid, "\n".join(lines), kb.as_markup())
            elif action == "mapdel":
                item_id = ":".join(parts[2:])
                with _db() as conn:
                    conn.execute("DELETE FROM kosell_item_mappings WHERE telegram_id=? AND playerok_item_id=?", (uid, item_id)); conn.commit()
                kb = InlineKeyboardBuilder().button(text="⬅️ К привязкам", callback_data="kr:autodelivery")
                await _show(c, uid, "Привязка удалена.", kb.as_markup())
            elif action == "autotoggle":
                current_user = _user(uid)
                if not current_user or not _api_key(uid):
                    return await _show(c, uid, "Сначала подключите KOSell.", _main_kb(uid))
                with _db() as conn:
                    mapping_count = conn.execute("SELECT COUNT(*) FROM kosell_item_mappings WHERE telegram_id=? AND enabled=1", (uid,)).fetchone()[0]
                if not current_user.get("auto_delivery", 0) and not mapping_count:
                    return await _show(c, uid, "Сначала добавьте хотя бы одну активную привязку товара.", _main_kb(uid))
                try:
                    account = await _SERVICES.account(uid)
                    async with account as acc:
                        await _SERVICES.verify_account(acc)
                except Exception:
                    return await _show(c, uid, "Сначала войдите в свой аккаунт Playerok через кнопку «Вход в Playerok».", _main_kb(uid))
                with _db() as conn:
                    conn.execute("ALTER TABLE kosell_users ADD COLUMN auto_delivery INTEGER NOT NULL DEFAULT 0") if "auto_delivery" not in [r[1] for r in conn.execute("PRAGMA table_info(kosell_users)")] else None
                    current = conn.execute("SELECT auto_delivery FROM kosell_users WHERE telegram_id=?", (uid,)).fetchone()
                    if not current:
                        await _home(c, uid); return
                    new_state = 0 if current[0] else 1
                    conn.execute("UPDATE kosell_users SET auto_delivery=?,updated_at=? WHERE telegram_id=?", (new_state,time.time(),uid)); conn.commit()
                await _show(c, uid, "Автовыдача " + ("включена" if new_state else "выключена") + ". Проверьте привязки и лимиты перед использованием.", _main_kb(uid))
            elif action == "currency":
                row = _user(uid); new = "USD" if row["currency"] == "RUB" else "RUB"
                with _db() as conn: conn.execute("UPDATE kosell_users SET currency=?,updated_at=? WHERE telegram_id=?", (new,time.time(),uid)); conn.commit()
                await _settings(c, uid)
            elif action == "verify":
                row = _user(uid); new = 0 if row["verify_before_issue"] else 1
                with _db() as conn: conn.execute("UPDATE kosell_users SET verify_before_issue=?,updated_at=? WHERE telegram_id=?", (new,time.time(),uid)); conn.commit()
                await _settings(c, uid)
            else: await _home(c, uid)
        except Exception as exc:
            log.exception("KOSell callback failed: %s", action)
            await _show(c, uid, f"Ошибка действия: {type(exc).__name__}", _back_kb())

    @dp.message(F.text)
    async def kosell_text_input(m: Message):
        uid = m.from_user.id
        if WAITING.get(uid) == "api_key":
            await _handle_key(m, uid)
            return
        flow = MAP_FLOW.get(uid)
        if not flow or m.chat.type != "private":
            return
        value = (m.text or "").strip()
        if flow.get("step") == "item":
            return await m.answer("Выберите объявление кнопкой «Добавить товар» в разделе автовыдачи.")
        if flow.get("step") == "limit":
            try:
                limit = float(value.replace(",", "."))
                if limit <= 0 or limit > 1000000: raise ValueError
            except ValueError:
                return await m.answer("Введите положительную сумму в рублях, например 500.")
            with _db() as conn:
                conn.execute("""INSERT INTO kosell_item_mappings(telegram_id,playerok_item_id,kosell_product_id,duration_hours,max_cost_rub,enabled)
                    VALUES(?,?,?,?,?,1) ON CONFLICT(telegram_id,playerok_item_id) DO UPDATE SET
                    kosell_product_id=excluded.kosell_product_id,duration_hours=excluded.duration_hours,max_cost_rub=excluded.max_cost_rub,enabled=1""",
                    (uid, flow["playerok_item_id"], flow["kosell_product_id"], flow["hours"], limit)); conn.commit()
            MAP_FLOW.pop(uid, None)
            return await m.answer(f"✅ Привязка сохранена. Объявление {html.escape(flow['playerok_item_id'])} → KOSell {flow['kosell_product_id']}, {flow['hours']} ч, лимит {_money(limit)} ₽.\nАвтовыдача не включается автоматически.")

    log.info("Loaded %s %s", NAME, VERSION)
