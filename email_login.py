"""Вход в Playerok по коду из письма, без API-ключа.

Код запрашивается и подтверждается через sapi.playerok.com (методы PlayerokAPI
send_otp / confirm_otp). Вход считается успешным, только если playerok.com/graphql,
которым пользуется сам сайт, вернул по этой сессии профиль аккаунта.

E-mail и коды не сохраняются и не пишутся в логи. Cookie лежат в SQLite
только зашифрованными (Fernet).
"""
import html
import json
import logging
import re
import time

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from PlayerokAPI import Account
from PlayerokAPI.exceptions import PlayerokError

log = logging.getLogger("playerok-universal.email-login")

SITE_GRAPHQL_URL = "https://playerok.com/graphql"
VIEWER_QUERY = "query viewer { viewer { id username } }"
OTP_COOLDOWN = 60
PENDING_TTL = 600
MAX_CODE_ATTEMPTS = 3

pending = {}
_last_request = {}


def _describe(exc):
    """Тип ошибки и HTTP-статус: этого хватает для диагностики и нет секретов."""
    status = getattr(exc, "status_code", None)
    return f"{type(exc).__name__}" + (f" (HTTP {status})" if status else "")


async def cancel(uid):
    state = pending.pop(uid, None)
    if state and state.get("account"):
        await state["account"].aclose()


async def site_viewer(acc):
    """Профиль по cookie-сессии так, как его запрашивает сайт. None: не вошли."""
    response = await acc.http.client.post(
        SITE_GRAPHQL_URL,
        json={"operationName": "viewer", "query": VIEWER_QUERY, "variables": {}},
        headers={"apollo-require-preflight": "true", "x-gql-op": "viewer"},
    )
    log.info("Site viewer check: HTTP %s", response.status_code)
    response.raise_for_status()
    payload = response.json()
    viewer = (payload.get("data") or {}).get("viewer")
    return viewer if viewer and viewer.get("id") else None


def _dump_cookies(acc):
    return [
        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
        for c in acc.http.client.cookies.jar
        if c.domain.lstrip(".").endswith("playerok.com")
    ]


def register(dp, *, db, cipher, is_admin, waiting_key, account_factory=Account):
    def connection():
        conn = db()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS email_session(
                telegram_id INTEGER PRIMARY KEY,
                encrypted_cookies BLOB NOT NULL,
                username TEXT NOT NULL,
                updated_at INTEGER NOT NULL)"""
        )
        return conn

    def save(uid, acc, username):
        blob = cipher().encrypt(json.dumps(_dump_cookies(acc)).encode())
        with connection() as conn:
            conn.execute(
                """INSERT INTO email_session VALUES(?,?,?,?)
                   ON CONFLICT(telegram_id) DO UPDATE SET
                     encrypted_cookies=excluded.encrypted_cookies,
                     username=excluded.username, updated_at=excluded.updated_at""",
                (uid, blob, username, int(time.time())),
            )

    def load(uid):
        with connection() as conn:
            row = conn.execute(
                "SELECT encrypted_cookies FROM email_session WHERE telegram_id=?", (uid,)
            ).fetchone()
        if not row:
            return None
        acc = account_factory()
        for cookie in json.loads(cipher().decrypt(row[0])):
            acc.http.client.cookies.set(
                cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"]
            )
        return acc

    def forget(uid):
        with connection() as conn:
            conn.execute("DELETE FROM email_session WHERE telegram_id=?", (uid,))

    def keyboard():
        kb = InlineKeyboardBuilder()
        kb.button(text="📧 Получить код на почту", callback_data="email_connect")
        kb.button(text="✅ Проверить email-сессию", callback_data="email_check")
        kb.button(text="⬅️ Главное меню", callback_data="home")
        kb.adjust(1)
        return kb.as_markup()

    async def finish(uid, acc, message):
        viewer = await site_viewer(acc)
        if not viewer:
            log.warning("Email login: code accepted, but the site did not return a profile")
            await message.answer(
                "❌ Код принят, но playerok.com не открыл профиль по этой сессии. "
                "Вход не сохранён.",
                reply_markup=keyboard(),
            )
            return
        username = viewer.get("username") or "—"
        save(uid, acc, username)
        log.info("Email login verified against the site")
        await message.answer(
            f"✅ Вход по email подтверждён: <b>{html.escape(username)}</b>\n"
            "Сессия сохранена в зашифрованном виде.\n\n"
            "Объявления, продажи, поднятие и автоответчик пока по-прежнему "
            "работают только через API-ключ.",
            parse_mode="HTML",
            reply_markup=keyboard(),
        )

    async def ask_email(uid, message):
        await cancel(uid)
        waiting_key.discard(uid)
        pending[uid] = {"step": "email", "started": time.time()}
        await message.answer("📧 Отправь e-mail аккаунта Playerok. Сообщение будет удалено.")

    @dp.message(Command("email"))
    async def email_command(m: Message):
        if not is_admin(m.from_user.id):
            return
        await ask_email(m.from_user.id, m)

    @dp.callback_query(F.data == "email_menu")
    async def email_menu(c: CallbackQuery):
        if not is_admin(c.from_user.id):
            return await c.answer("Нет доступа", show_alert=True)
        await c.message.answer("📧 Вход по коду из письма", reply_markup=keyboard())
        await c.answer()

    @dp.callback_query(F.data == "email_connect")
    async def email_connect(c: CallbackQuery):
        if not is_admin(c.from_user.id):
            return await c.answer("Нет доступа", show_alert=True)
        await c.answer()
        await ask_email(c.from_user.id, c.message)

    @dp.message(
        F.text,
        ~F.text.startswith("/"),
        lambda m: m.from_user is not None and m.from_user.id in pending,
    )
    async def receive(m: Message):
        uid = m.from_user.id
        if not is_admin(uid):
            return
        text = m.text.strip()
        try:
            await m.delete()
        except Exception:
            log.warning("Could not delete a login message")
        state = pending[uid]
        if time.time() - state["started"] > PENDING_TTL:
            await cancel(uid)
            return await m.answer("Время на вход истекло. Начни заново.", reply_markup=keyboard())
        step = state["step"]
        if step == "busy":
            return

        if step == "email":
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
                return await m.answer("❌ Проверь формат e-mail и отправь ещё раз.")
            wait = int(OTP_COOLDOWN - (time.time() - _last_request.get(uid, 0)))
            if wait > 0:
                return await m.answer(f"Подожди {wait} сек. перед новым запросом кода.")
            state["step"] = "busy"
            _last_request[uid] = time.time()
            acc = account_factory()
            try:
                await acc.auth_service.send_otp(text)
            except Exception as exc:
                log.warning("Email code request failed: %s", _describe(exc))
                await acc.aclose()
                pending.pop(uid, None)
                return await m.answer(
                    f"❌ Playerok не принял запрос кода: {_describe(exc)}",
                    reply_markup=keyboard(),
                )
            pending[uid] = {
                "step": "code", "email": text, "account": acc,
                "attempts": 0, "started": time.time(),
            }
            return await m.answer("✉️ Запрос принят. Введи 6-значный код из письма.")

        if not re.fullmatch(r"\d{6}", text):
            return await m.answer("Код состоит из 6 цифр.")
        acc = state["account"]
        state["step"] = "busy"
        try:
            if step == "code":
                result = await acc.auth_service.confirm_otp(state["email"], text)
                if result.requires_two_factor:
                    state.update(step="totp", second_factor=result, attempts=0)
                    return await m.answer("🔐 Введи код из приложения-аутентификатора.")
            else:
                await acc.auth_service.confirm_second_factor(state["second_factor"], text)
            await finish(uid, acc, m)
        except Exception as exc:
            log.warning("Email login step %s failed: %s", step, _describe(exc))
            state["attempts"] += 1
            rejected = isinstance(exc, PlayerokError) and getattr(exc, "status_code", None) == 400
            if rejected and state["attempts"] < MAX_CODE_ATTEMPTS:
                state["step"] = step
                return await m.answer("❌ Код не принят. Проверь и отправь ещё раз.")
            await m.answer(f"❌ Вход не завершён: {_describe(exc)}", reply_markup=keyboard())
        await cancel(uid)

    @dp.callback_query(F.data == "email_check")
    async def email_check(c: CallbackQuery):
        if not is_admin(c.from_user.id):
            return await c.answer("Нет доступа", show_alert=True)
        await c.answer("Проверяю…")
        uid = c.from_user.id
        acc = None
        try:
            acc = load(uid)
            if acc is None:
                return await c.message.answer("Входа по email ещё не было.", reply_markup=keyboard())
            viewer = await site_viewer(acc)
            if not viewer and await acc.auth_service.refresh():
                viewer = await site_viewer(acc)
            if not viewer:
                return await c.message.answer(
                    "⚠️ Сессия больше не действует. Войди по email заново.",
                    reply_markup=keyboard(),
                )
            username = viewer.get("username") or "—"
            save(uid, acc, username)
            await c.message.answer(
                f"✅ Email-сессия действует: <b>{html.escape(username)}</b>",
                parse_mode="HTML",
                reply_markup=keyboard(),
            )
        except Exception as exc:
            log.warning("Email session check failed: %s", _describe(exc))
            await c.message.answer(
                f"❌ Не удалось проверить сессию: {_describe(exc)}", reply_markup=keyboard()
            )
        finally:
            if acc is not None:
                await acc.aclose()

    return forget
