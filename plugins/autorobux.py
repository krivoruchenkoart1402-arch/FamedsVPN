"""AutoRobux plugin for Playerok Universal."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from aiogram import F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

NAME = "AutoRobux"
DESCRIPTION = "Автовыдача Robux через GamePass покупателя."
VERSION = "1.0.0"

log = logging.getLogger("playerok.autorobux")
PLUGIN_DIR = Path(os.getenv("PLUGIN_DIR", "/data/plugins"))
DB_PATH = os.getenv("DB_PATH", "/data/playerok_universal.sqlite3")
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
ROBLOX_COOKIES_ENV = "ROBLOX_COOKIES_JSON"

PASS_RE = re.compile(
    r"(?:game\s*pass|gamepass|pass|геймпасс|пас(?:с)?)?"
    r"\s*(?:id\s*[:#=]?\s*)?(\d{6,})", re.I
)


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _enum(value: Any) -> str:
    return str(
        getattr(value, "value", None)
        or getattr(value, "name", None)
        or value or ""
    ).upper()


def _db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.execute("""
        CREATE TABLE IF NOT EXISTS autorobux_orders(
            deal_id TEXT PRIMARY KEY,
            chat_id TEXT,
            buyer_id TEXT,
            gamepass_id TEXT,
            robux_amount INTEGER,
            state TEXT NOT NULL,
            note TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    con.commit()
    return con


def _cookies() -> list[str]:
    raw = os.getenv(ROBLOX_COOKIES_ENV, "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, str):
            data = [data]
        if not isinstance(data, list):
            return []
        return [
            str(x).strip()
            for x in data
            if isinstance(x, str) and x.strip()
        ]
    except Exception:
        log.exception("Invalid ROBLOX_COOKIES_JSON")
        return []


def _http(method, url, cookie, payload=None, csrf=None):
    body = None if payload is None else json.dumps(payload).encode()
    headers = {
        "Cookie": f".ROBLOSECURITY={cookie}",
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if csrf:
        headers["x-csrf-token"] = csrf

    req = urllib.request.Request(
        url, data=body, headers=headers, method=method
    )

    try:
        with urllib.request.urlopen(req, timeout=18) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return (
                resp.status,
                json.loads(raw) if raw else {},
                resp.headers,
            )
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {"message": raw[:300]}
        return exc.code, data, exc.headers


def _buy_gamepass(cookie, pass_id):
    info_url = (
        "https://apis.roblox.com/game-passes/v1/"
        f"game-passes/{pass_id}/product-info"
    )
    status, info, _ = _http("GET", info_url, cookie)

    if status != 200 or not isinstance(info, dict):
        return False, f"Не удалось проверить GamePass (HTTP {status})."

    price = info.get("PriceInRobux")
    creator = info.get("Creator") or {}
    seller_id = creator.get("Id") if isinstance(creator, dict) else None

    if (
        not info.get("IsForSale")
        or not isinstance(price, int)
        or price <= 0
        or not seller_id
    ):
        return False, "GamePass не продаётся или данные некорректны."

    url = f"https://apis.roblox.com/game-passes/v1/purchases/{pass_id}"
    payload = {
        "expectedCurrency": 1,
        "expectedPrice": price,
        "expectedSellerId": seller_id,
    }

    status, data, headers = _http("POST", url, cookie, payload)

    if status == 403:
        csrf = headers.get("x-csrf-token")
        if not csrf:
            return False, "Roblox не выдал CSRF-токен."
        status, data, _ = _http(
            "POST", url, cookie, payload, csrf
        )

    if status not in (200, 201) or not isinstance(data, dict):
        return False, f"Roblox не подтвердил запрос (HTTP {status})."

    if data.get("purchased") is False or data.get("success") is False:
        return False, "Roblox отклонил запрос."

    return True, (
        f"GamePass {pass_id}: запрос принят Roblox, "
        f"цена {price} Robux."
    )


def _extract_chat_id(deal):
    for key in ("chat_id", "chatId"):
        value = _get(deal, key)
        if value:
            return str(value)

    chat = _get(deal, "chat")
    value = _get(chat, "id") if chat else None
    return str(value) if value else None


def _deal_robux(deal):
    item = _get(deal, "item")
    title = str(_get(item, "name", "") or "")
    desc = str(_get(item, "description", "") or "")
    match = re.search(
        r"(\d{1,7})\s*(?:robux|робукс|робуксов|робакс)",
        f"{title} {desc}", re.I
    )
    return int(match.group(1)) if match else None


def _set_order(deal_id, chat_id, buyer_id, amount):
    now = time.time()
    with _db() as con:
        con.execute("""
            INSERT OR IGNORE INTO autorobux_orders
            (deal_id, chat_id, buyer_id, robux_amount,
             state, note, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            str(deal_id), chat_id, buyer_id, amount,
            "WAITING_PASS", "Ожидается GamePass ID", now, now
        ))
        if chat_id:
            con.execute("""
                UPDATE autorobux_orders
                SET chat_id=COALESCE(chat_id, ?), updated_at=?
                WHERE deal_id=?
            """, (chat_id, now, str(deal_id)))
        con.commit()


def _orders_for_chat(chat_id):
    with _db() as con:
        return con.execute("""
            SELECT deal_id, robux_amount, state
            FROM autorobux_orders
            WHERE chat_id=? AND state='WAITING_PASS'
            ORDER BY created_at DESC
        """, (str(chat_id),)).fetchall()


def _claim_order(deal_id, pass_id):
    with _db() as con:
        cur = con.execute("""
            UPDATE autorobux_orders
            SET state='PROCESSING', gamepass_id=?,
                note='Покупка запущена', updated_at=?
            WHERE deal_id=? AND state='WAITING_PASS'
        """, (str(pass_id), time.time(), str(deal_id)))
        con.commit()
        return cur.rowcount == 1


def _finish_order(deal_id, state, note):
    with _db() as con:
        con.execute("""
            UPDATE autorobux_orders
            SET state=?, note=?, updated_at=?
            WHERE deal_id=?
        """, (state, note[:500], time.time(), str(deal_id)))
        con.commit()


def _subscription_active(uid):
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as con:
            row = con.execute(
                "SELECT plan, expires_at FROM subscriptions "
                "WHERE telegram_id=?",
                (uid,)
            ).fetchone()

        if not row:
            return False

        plan, expiry = row
        return (
            str(plan).lower()
            not in ("пробный период", "trial", "free", "")
            and float(expiry) > time.time()
        )
    except Exception:
        log.exception("Subscription check failed")
        return False


def _allowed(uid, services):
    return bool(
        services.is_admin(uid)
        and _subscription_active(uid)
    )


def _keyboard(enabled):
    kb = InlineKeyboardBuilder()
    kb.button(
        text="🟢 Выключить AutoRobux" if enabled
        else "⚪ Включить AutoRobux",
        callback_data="autorobux:toggle"
    )
    kb.button(
        text="🔄 Обновить",
        callback_data="autorobux:menu"
    )
    kb.button(
        text="⬅️ Плагины",
        callback_data="plugins"
    )
    kb.adjust(1)
    return kb.as_markup()


def _enabled(services):
    return services.setting("autorobux_enabled", "0") == "1"


async def _show_menu(target, services, uid):
    enabled = _enabled(services)
    cookie_count = len(_cookies())

    text = (
        "🎮 <b>AutoRobux</b>\n\n"
        f"Статус: {'🟢 Включён' if enabled else '⚪ Выключен'}\n"
        f"Roblox-аккаунтов: <b>{cookie_count}</b>\n"
        "GamePass ID бот получает из сообщения покупателя.\n\n"
        "Для настройки используй переменную Railway "
        "<code>ROBLOX_COOKIES_JSON</code>.\n"
        "Не отправляй cookies в Telegram.\n\n"
        "Покупка запускается после появления новой сделки "
        "и получения GamePass ID."
    )

    await target.answer(
        text,
        parse_mode="HTML",
        reply_markup=_keyboard(enabled)
    )


async def setup(dp, services):
    @dp.message(Command("autorobux"))
    async def autorobux_command(m: Message):
        if not _allowed(m.from_user.id, services):
            return await m.answer(
                "AutoRobux доступен владельцу аккаунта "
                "при активной платной подписке."
            )
        await _show_menu(m, services, m.from_user.id)

    @dp.callback_query(F.data == "autorobux:menu")
    async def autorobux_menu(c: CallbackQuery):
        if not _allowed(c.from_user.id, services):
            return await c.answer(
                "Нужна активная платная подписка.",
                show_alert=True
            )
        await _show_menu(c.message, services, c.from_user.id)
        await c.answer()

    @dp.callback_query(F.data == "autorobux:toggle")
    async def autorobux_toggle(c: CallbackQuery):
        if not _allowed(c.from_user.id, services):
            return await c.answer(
                "Нужна активная платная подписка.",
                show_alert=True
            )

        if not _cookies():
            return await c.answer(
                "Сначала настрой ROBLOX_COOKIES_JSON в Railway.",
                show_alert=True
            )

        services.set_setting(
            "autorobux_enabled",
            "0" if _enabled(services) else "1"
        )
        await c.answer("Настройки обновлены")
        await _show_menu(c.message, services, c.from_user.id)

    @dp.callback_query(F.data == "plugin_open:autorobux")
    async def autorobux_plugin_open(c: CallbackQuery):
        if not _allowed(c.from_user.id, services):
            return await c.answer(
                "Нужна активная платная подписка.",
                show_alert=True
            )
        await _show_menu(c.message, services, c.from_user.id)
        await c.answer()

    async def worker():
        if not ADMIN_ID:
            log.error("ADMIN_TELEGRAM_ID is not configured")
            return

        while True:
            if not _enabled(services) or not _cookies():
                await asyncio.sleep(10)
                continue

            try:
                async with await services.account(ADMIN_ID) as acc:
                    from PlayerokAPI import EventType

                    event_types = [
                        getattr(EventType, name, None)
                        for name in ("NEW_DEAL", "NEW_MESSAGE")
                    ]
                    event_types = [e for e in event_types if e is not None]

                    if not event_types:
                        raise RuntimeError(
                            "PlayerokAPI has no NEW_DEAL / NEW_MESSAGE events"
                        )

                    listener = acc.listener(events=event_types)

                    async def on_deal(event):
                        deal = _get(event, "deal")
                        if not deal:
                            return

                        deal_id = _get(deal, "id")
                        if not deal_id:
                            return

                        status = _enum(_get(deal, "status"))
                        if status and any(
                            x in status for x in (
                                "CANCEL", "REFUND",
                                "DISPUT", "PENDING_PAYMENT"
                            )
                        ):
                            return

                        buyer = _get(deal, "buyer")
                        buyer_id = (
                            _get(deal, "buyer_id")
                            or _get(buyer, "id")
                        )

                        _set_order(
                            deal_id,
                            _extract_chat_id(deal),
                            str(buyer_id) if buyer_id else None,
                            _deal_robux(deal)
                        )

                    async def on_message(event):
                        message = _get(event, "message")
                        if not message or _get(message, "is_system"):
                            return

                        chat_id = _get(message, "chat_id")
                        text_value = str(
                            _get(message, "text", "") or ""
                        )

                        if not chat_id or not text_value:
                            return

                        match = PASS_RE.search(text_value)
                        if not match:
                            return

                        pass_id = match.group(1)
                        orders = _orders_for_chat(chat_id)

                        if not orders:
                            return

                        deal_id, amount, _ = orders[0]

                        if not _claim_order(deal_id, pass_id):
                            return

                        if not amount:
                            _finish_order(
                                deal_id,
                                "MANUAL_REVIEW",
                                "Не удалось определить количество Robux"
                            )
                            await acc.send_message(
                                chat_id,
                                "Не удалось определить количество Robux. "
                                "Заказ передан на ручную проверку."
                            )
                            return

                        outcome = None

                        for cookie in _cookies():
                            ok, note = await asyncio.to_thread(
                                _buy_gamepass,
                                cookie,
                                pass_id
                            )
                            if ok:
                                outcome = (True, note)
                                break
                            outcome = (False, note)

                        if outcome and outcome[0]:
                            _finish_order(
                                deal_id,
                                "PURCHASE_REQUEST_ACCEPTED",
                                outcome[1]
                            )
                            await acc.send_message(
                                chat_id,
                                f"✅ {outcome[1]} "
                                "Дождитесь обработки Roblox."
                            )
                            await services.bot.send_message(
                                ADMIN_ID,
                                "🎮 AutoRobux: запрос покупки принят. "
                                f"Сделка {html.escape(str(deal_id))}, "
                                f"GamePass {html.escape(pass_id)}."
                            )
                        else:
                            note = (
                                outcome[1] if outcome
                                else "Нет доступных Roblox-аккаунтов"
                            )
                            _finish_order(
                                deal_id,
                                "MANUAL_REVIEW",
                                note
                            )
                            await acc.send_message(
                                chat_id,
                                "⚠️ Автоматическая покупка не подтверждена. "
                                "Заказ передан на ручную проверку."
                            )
                            await services.bot.send_message(
                                ADMIN_ID,
                                "⚠️ AutoRobux: нужна проверка сделки "
                                f"{html.escape(str(deal_id))}: "
                                f"{html.escape(note)}"
                            )

                    for ev in event_types:
                        name = _enum(ev)
                        if "NEW_DEAL" in name:
                            listener.on(ev)(on_deal)
                        elif "NEW_MESSAGE" in name:
                            listener.on(ev)(on_message)

                    log.info("AutoRobux listener started")
                    await listener.run()

            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "AutoRobux listener failed; retrying"
                )

            await asyncio.sleep(12)

    task = getattr(services, "_autorobux_task", None)
    if task is None or task.done():
        services._autorobux_task = asyncio.create_task(worker())


async def open_menu(callback, services):
    if not _allowed(callback.from_user.id, services):
        await callback.answer(
            "Нужна активная платная подписка.",
            show_alert=True
        )
        return

    await _show_menu(
        callback.message,
        services,
        callback.from_user.id
    )
