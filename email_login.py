"""Вход в Playerok по коду из письма, без API-ключа.

Код запрашивается и подтверждается через sapi.playerok.com (методы PlayerokAPI
send_otp / confirm_otp). Вход считается успешным, только если playerok.com/graphql,
которым пользуется сам сайт, вернул по этой сессии профиль аккаунта.

E-mail и коды не сохраняются и не пишутся в логи. Cookie лежат в SQLite
только зашифрованными (Fernet).
"""
import html
import logging
import re
import time

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
import httpx
from PlayerokAPI import Account
from PlayerokAPI.exceptions import NetworkError, PlayerokError, RequestTimeoutError

from site_session import (SITE_GRAPHQL_URL, VIEWER_QUERY, SessionExpired, dump_cookies,
                          never_sent, retry_connect)

log = logging.getLogger("playerok-universal.email-login")

OTP_COOLDOWN = 60
# Сервис входа Playerok иногда отвечает дольше стандартных 20 секунд.
LOGIN_TIMEOUT = httpx.Timeout(45, connect=15)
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
        json={"operationName": "Viewer", "query": VIEWER_QUERY, "variables": {}},
        headers={"apollo-require-preflight": "true", "x-gql-op": "Viewer"},
    )
    log.info("Site viewer check: HTTP %s", response.status_code)
    response.raise_for_status()
    viewer = (response.json().get("data") or {}).get("viewer")
    return viewer if viewer and viewer.get("id") else None


def register(dp, *, sessions, is_admin, waiting_key, on_change, account_factory=Account):
    def keyboard():
        kb = InlineKeyboardBuilder()
        kb.button(text="📧 Получить код на почту", callback_data="email_connect")
        kb.button(text="✅ Проверить email-сессию", callback_data="email_check")
        kb.button(text="⬅️ Главное меню", callback_data="home")
        kb.adjust(1)
        return kb.as_markup()

    async def finish(uid, acc, message):
        viewer = await retry_connect(lambda: site_viewer(acc))
        if not viewer:
            log.warning("Email login: code accepted, but the site did not return a profile")
            await message.answer(
                "❌ Код принят, но playerok.com не открыл профиль по этой сессии. "
                "Вход не сохранён.",
                reply_markup=keyboard(),
            )
            return
        username = viewer.get("username") or "—"
        sessions.save(uid, dump_cookies(acc), username)
        log.info("Email login verified against the site")
        await on_change(uid)
        await message.answer(
            f"✅ Вход по email подтверждён: <b>{html.escape(username)}</b>\n"
            "Бот теперь работает через эту сессию.",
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
            acc.http.client.timeout = LOGIN_TIMEOUT
            reply = "✉️ Запрос принят. Введи 6-значный код из письма."
            await m.answer("⏳ Запрашиваю код, это может занять до минуты…")
            try:
                await retry_connect(lambda: acc.auth_service.send_otp(text))
            except Exception as exc:
                log.warning("Email code request failed: %s", _describe(exc))
                if isinstance(exc, RequestTimeoutError) and not never_sent(exc):
                    # Запрос ушёл, ответа нет: письмо могло отправиться.
                    reply = ("⏳ Playerok не ответил вовремя, но письмо могло уйти. "
                             "Если код пришёл, введи его. Если нет, начни заново через минуту.")
                else:
                    await acc.aclose()
                    pending.pop(uid, None)
                    if never_sent(exc):
                        _last_request.pop(uid, None)
                        reason = "Не удалось соединиться с Playerok. Попробуй ещё раз чуть позже."
                    else:
                        reason = f"Playerok не принял запрос кода: {_describe(exc)}"
                    return await m.answer(f"❌ {reason}", reply_markup=keyboard())
            pending[uid] = {
                "step": "code", "email": text, "account": acc,
                "attempts": 0, "started": time.time(),
            }
            return await m.answer(reply)

        if not re.fullmatch(r"\d{6}", text):
            return await m.answer("Код состоит из 6 цифр.")
        acc = state["account"]
        state["step"] = "busy"
        try:
            if step == "code":
                result = await retry_connect(
                    lambda: acc.auth_service.confirm_otp(state["email"], text))
                if result.requires_two_factor:
                    state.update(step="totp", second_factor=result, attempts=0)
                    return await m.answer("🔐 Введи код из приложения-аутентификатора.")
            else:
                await retry_connect(
                    lambda: acc.auth_service.confirm_second_factor(state["second_factor"], text))
            await finish(uid, acc, m)
        except Exception as exc:
            log.warning("Email login step %s failed: %s", step, _describe(exc))
            if isinstance(exc, (NetworkError, RequestTimeoutError)):
                state["step"] = step
                return await m.answer("⏳ Playerok не ответил. Отправь код ещё раз.")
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
        acc = sessions.account(c.from_user.id)
        if acc is None:
            return await c.message.answer("Входа по email ещё не было.", reply_markup=keyboard())
        try:
            await acc.graphql.ensure(force=True)
            viewer = await acc.graphql.viewer()
            await c.message.answer(
                f"✅ Email-сессия действует: <b>{html.escape((viewer or {}).get('username') or '—')}</b>",
                parse_mode="HTML",
                reply_markup=keyboard(),
            )
        except SessionExpired:
            await c.message.answer(
                "⚠️ Сессия больше не действует. Войди по email заново.", reply_markup=keyboard()
            )
        except Exception as exc:
            log.warning("Email session check failed: %s", _describe(exc))
            await c.message.answer(
                f"❌ Не удалось проверить сессию: {_describe(exc)}", reply_markup=keyboard()
            )
