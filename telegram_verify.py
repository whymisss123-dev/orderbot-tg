# -*- coding: utf-8 -*-
"""Telegram-бот верификации, встроенный в Discord-бота «Заказы».

Поток:
  Discord: /verify -> одноразовый код + диплинк https://t.me/<bot>?start=verify_<CODE>
  Telegram: пользователь жмёт Start -> заявка (TG-аккаунт + Discord-аккаунт + даты создания)
  Админ в Telegram: карточка заявки (или /pending — список) -> «Подтвердить» / «Отклонить»
    подтвердить: Discord — выдать роль verified_role_id, Telegram — пользователь прошёл проверку
    отклонить:   Discord — бан участника, Telegram — бан пользователя в боте (+ в чате telegram_ban_chat_id)
"""
from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import orders_core as core

STATUS_RU = {"pending": "ожидает", "approved": "подтверждена", "rejected": "отклонена"}
PAGE_SIZE = 8

# Приблизительная шкала «ID Telegram -> месяц регистрации». Точную дату создания аккаунта
# Telegram Bot API не отдаёт, поэтому показываем оценку по диапазону ID; шкалу можно
# переопределить в config.json ключом "tg_id_milestones": [[id, "YYYY-MM"], ...].
DEFAULT_MILESTONES: list[tuple[int, str]] = [
    (1, "2013-08"),
    (1_000_000, "2014-06"),
    (10_000_000, "2015-09"),
    (30_000_000, "2016-06"),
    (50_000_000, "2017-01"),
    (70_000_000, "2017-09"),
    (100_000_000, "2018-05"),
    (150_000_000, "2019-01"),
    (200_000_000, "2019-06"),
    (300_000_000, "2020-04"),
    (400_000_000, "2020-11"),
    (500_000_000, "2021-05"),
    (600_000_000, "2021-10"),
    (700_000_000, "2022-01"),
    (800_000_000, "2022-04"),
    (1_000_000_000, "2022-08"),
    (1_500_000_000, "2023-03"),
    (2_000_000_000, "2023-08"),
    (3_000_000_000, "2024-02"),
    (4_000_000_000, "2024-08"),
    (5_000_000_000, "2025-01"),
    (6_000_000_000, "2025-06"),
    (7_000_000_000, "2025-12"),
    (8_000_000_000, "2026-06"),
]


def _ym_to_months(ym: str) -> int:
    y, m = str(ym).strip().split("-")[:2]
    return int(y) * 12 + (int(m) - 1)


def _months_to_ym(total: int) -> str:
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def parse_milestones(raw) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for item in raw or []:
        try:
            if isinstance(item, dict):
                uid, ym = int(item["id"]), str(item["ym"])
            else:
                uid, ym = int(item[0]), str(item[1])
            _ym_to_months(ym)
            out.append((uid, ym))
        except Exception:
            continue
    out.sort(key=lambda x: x[0])
    return out or list(DEFAULT_MILESTONES)


def estimate_tg_creation(user_id: int, milestones: list[tuple[int, str]] | None = None) -> tuple[str, str]:
    """(YYYY-MM, пометка) — приблизительная дата регистрации Telegram-аккаунта по его ID."""
    ms = milestones or DEFAULT_MILESTONES
    uid = int(user_id)
    if uid <= ms[0][0]:
        return ms[0][1], f"≈ {ms[0][1]} (оценка по ID)"
    if uid >= ms[-1][0]:
        return ms[-1][1], f"после {ms[-1][1]} (оценка по ID)"
    for (lo_id, lo_ym), (hi_id, hi_ym) in zip(ms, ms[1:]):
        if lo_id <= uid <= hi_id:
            lo_m, hi_m = _ym_to_months(lo_ym), _ym_to_months(hi_ym)
            if hi_id == lo_id or hi_m <= lo_m:
                ym = lo_ym
            else:
                ym = _months_to_ym(lo_m + round((uid - lo_id) / (hi_id - lo_id) * (hi_m - lo_m)))
            return ym, f"≈ {ym} (оценка по ID)"
    return ms[-1][1], f"после {ms[-1][1]} (оценка по ID)"


def fmt_iso(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(iso)


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_int_set(value) -> set[int]:
    out: set[int] = set()
    for x in value or []:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            pass
    return out


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


@dataclass
class Hooks:
    """Мосты в Discord-часть (реализуются в bot.py)."""
    resolve_user: Callable[[int], Awaitable[dict | None]]
    approve: Callable[[int, int | None], Awaitable[tuple[bool, str]]]
    reject: Callable[[int, int | None, str], Awaitable[tuple[bool, str]]]
    search_users: Callable[[str], Awaitable[list[dict]]] | None = None


class TelegramVerifier:
    def __init__(self, token: str, store: core.Store, cfg: dict, hooks: Hooks, log: logging.Logger):
        self.token = token
        self.store = store
        self.cfg = cfg
        self.hooks = hooks
        self.log = log
        self.bot: Bot | None = None
        self.dp: Dispatcher | None = None
        self.username: str | None = None

    # ------------------------------------------------------------------ config helpers
    @property
    def admin_ids(self) -> set[int]:
        return _as_int_set(self.cfg.get("telegram_admin_ids"))

    @property
    def milestones(self) -> list[tuple[int, str]]:
        return parse_milestones(self.cfg.get("tg_id_milestones"))

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        """Long-polling с автоперезапуском при сетевых сбоях. Отменяется через task.cancel()."""
        self.bot = Bot(self.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML,
                                                              link_preview_is_disabled=True))
        self.dp = Dispatcher()
        self.dp.include_router(self._build_router())
        while True:
            try:
                me = await self.bot.get_me()
                self.username = me.username
                await self._set_commands()
                if not self.admin_ids:
                    self.log.warning("Telegram-верификация: telegram_admin_ids пуст — подтверждать/отклонять заявки некому")
                self.log.info("Telegram-бот верификации запущен: @%s", self.username)
                await self._purge_approved_cards()
                await self.dp.start_polling(self.bot, handle_signals=False,
                                            allowed_updates=["message", "callback_query"])
                return
            except asyncio.CancelledError:
                raise
            except TelegramUnauthorizedError:
                self.log.error("Telegram отклонил токен (Unauthorized): проверь telegram_token в config.json")
                return
            except Exception as e:
                self.log.error("Telegram polling: ошибка %r — перезапуск через 5 сек", e)
                await asyncio.sleep(5)

    async def stop(self) -> None:
        try:
            if self.dp is not None:
                await self.dp.stop_polling()
        except Exception:
            pass
        try:
            if self.bot is not None:
                await self.bot.session.close()
        except Exception:
            pass

    async def _set_commands(self) -> None:
        assert self.bot is not None
        try:
            from aiogram.types import BotCommand
            await self.bot.set_my_commands([
                BotCommand(command="start", description="Пройти верификацию / статус"),
                BotCommand(command="pending", description="Заявки на верификацию (админ)"),
                BotCommand(command="stats", description="Статистика заявок (админ)"),
                BotCommand(command="id", description="Показать мой Telegram ID"),
            ])
        except Exception as e:
            self.log.warning("Telegram: не удалось setMyCommands: %r", e)

    # ------------------------------------------------------------------ send helpers
    async def _send(self, chat_id: int, text: str, kb: InlineKeyboardMarkup | None = None):
        assert self.bot is not None
        try:
            return await self.bot.send_message(chat_id, text, reply_markup=kb)
        except TelegramForbiddenError:
            self.log.info("Telegram: чат %s недоступен (бот заблокирован пользователем?)", chat_id)
        except TelegramBadRequest as e:
            self.log.warning("Telegram: sendMessage в %s не удался: %s", chat_id, e.message)
        return None

    async def _delete(self, chat_id: int, message_id: int) -> bool:
        assert self.bot is not None
        try:
            await self.bot.delete_message(chat_id, message_id)
            return True
        except TelegramBadRequest as e:
            self.log.info("Telegram: delete %s/%s не удался: %s", chat_id, message_id, e.message)
        except Exception as e:
            self.log.info("Telegram: delete %s/%s не удался: %r", chat_id, message_id, e)
        return False

    async def _edit(self, chat_id: int, message_id: int, text: str, kb: InlineKeyboardMarkup | None = None) -> bool:
        assert self.bot is not None
        try:
            await self.bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id, reply_markup=kb)
            return True
        except TelegramBadRequest as e:
            if "message is not modified" in str(e.message).lower():
                return True
            self.log.info("Telegram: edit %s/%s не удался: %s", chat_id, message_id, e.message)
        except Exception as e:
            self.log.info("Telegram: edit %s/%s не удался: %r", chat_id, message_id, e)
        return False

    # ------------------------------------------------------------------ cards
    def _card_text(self, v: dict) -> str:
        tg_name = " ".join(x for x in [v.get("tg_first_name"), v.get("tg_last_name")] if x) or "—"
        tg_user = f"@{v['tg_username']}" if v.get("tg_username") else "без username"
        lines = [
            f"🆕 <b>Заявка на верификацию №{v['id']}</b>",
            "",
            "<b>Telegram</b>",
            f"• Имя: {_esc(tg_name)}",
            f"• Username: {_esc(tg_user)}",
            f"• ID: <code>{v['tg_user_id']}</code>",
            f"• Аккаунт создан: <b>{_esc(v.get('tg_created_est') or '—')}</b> <i>(оценка по ID)</i>",
            f"• Впервые в боте: {_esc(fmt_iso(v.get('tg_first_seen')))}",
            "",
            "<b>Discord</b>",
            f"• Имя: {_esc(v.get('discord_name') or '—')}",
            f"• ID: <code>{v['discord_user_id']}</code>",
            f"• Аккаунт создан: {_esc(fmt_iso(v.get('discord_created_at')))}",
            "",
            f"<b>Заявка создана:</b> {_esc(fmt_iso(v.get('created_at')))}",
        ]
        return "\n".join(lines)

    def _decided_text(self, v: dict) -> str:
        base = self._card_text(v)
        who = v.get("decided_by_name") or (f"id {v['decided_by']}" if v.get("decided_by") else "—")
        note = v.get("decision_note") or ""
        when = fmt_iso(v.get("decided_at"))
        if v["status"] == "approved":
            tail = f"\n\n✅ <b>Подтверждено</b> · {_esc(who)} · {_esc(when)}"
        elif v["status"] == "rejected":
            tail = f"\n\n⛔ <b>Отклонено</b> · {_esc(who)} · {_esc(when)}"
        else:
            tail = ""
        if note:
            tail += f"\n<i>{_esc(note)}</i>"
        return base + tail

    def _card_kb(self, vid: int) -> InlineKeyboardMarkup:
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"v:ok:{vid}:c"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"v:noask:{vid}:c"),
        )
        return kb.as_markup()

    def _confirm_kb(self, vid: int, ctx: str, tg_user_id: int) -> InlineKeyboardMarkup:
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text="⛔ Да, отклонить и забанить", callback_data=f"v:no:{vid}:{ctx}"),
            InlineKeyboardButton(text="↩️ Отмена", callback_data=f"v:cancel:{vid}:{ctx}"),
        )
        return kb.as_markup()

    # ------------------------------------------------------------------ admin notify
    async def _notify_admins(self, v: dict) -> None:
        card_chat = _as_int(self.cfg.get("telegram_admin_chat_id"))
        targets = [card_chat] if card_chat else sorted(self.admin_ids)
        if not targets:
            self.log.warning("Заявка №%s создана, но telegram_admin_ids/telegram_admin_chat_id не настроены", v["id"])
            return
        text, kb = self._card_text(v), self._card_kb(int(v["id"]))
        first = None
        for t in targets:
            sent = await self._send(t, text, kb)
            if sent is not None and first is None:
                first = sent
        if first is not None:
            self.store.verif_set_card(int(v["id"]), int(first.chat.id), int(first.message_id))

    async def _notify_user(self, tg_user_id: int, text: str) -> None:
        await self._send(int(tg_user_id), text)

    async def _purge_approved_cards(self) -> None:
        """Подчищает карточки уже подтверждённых заявок, оставшиеся в чате с прошлых запусков."""
        for v in self.store.verif_list("approved", limit=500):
            chat_id, msg_id = _as_int(v.get("card_chat_id")), _as_int(v.get("card_message_id"))
            if chat_id and msg_id:
                await self._delete(chat_id, msg_id)
                self.store.verif_clear_card(int(v["id"]))

    # ------------------------------------------------------------------ list view
    def _list_view(self, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
        pending = self.store.verif_list("pending")
        if not pending:
            return "📋 <b>Заявки на верификацию</b>\n\nЗаявок, ожидающих решения, нет.", None
        pages = max(1, (len(pending) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        chunk = pending[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        lines = [f"📋 <b>Заявки на верификацию</b> · ожидают: {len(pending)} · стр. {page + 1}/{pages}", ""]
        kb = InlineKeyboardBuilder()
        for i, v in enumerate(chunk, start=page * PAGE_SIZE + 1):
            tg_user = f"@{v['tg_username']}" if v.get("tg_username") else "без username"
            tg_name = " ".join(x for x in [v.get("tg_first_name"), v.get("tg_last_name")] if x)
            lines.append(
                f"{i}. <b>№{v['id']}</b> · TG {_esc(tg_user)}"
                + (f" ({_esc(tg_name)})" if tg_name else "")
                + f" · ID <code>{v['tg_user_id']}</code>"
                + f" · акк. Telegram: <b>{_esc(v.get('tg_created_est') or '—')}</b> (оценка)"
                + f"\n    Discord: {_esc(v.get('discord_name') or '—')} · ID <code>{v['discord_user_id']}</code>"
                + f" · заявка {_esc(fmt_iso(v.get('created_at')))}"
            )
            kb.row(
                InlineKeyboardButton(text=f"✅ №{v['id']}", callback_data=f"v:ok:{v['id']}:{page}"),
                InlineKeyboardButton(text=f"❌ №{v['id']}", callback_data=f"v:noask:{v['id']}:{page}"),
            )
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"l:p:{page - 1}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"l:p:{page + 1}"))
        if nav:
            kb.row(*nav)
        return "\n".join(lines), kb.as_markup()

    # ------------------------------------------------------------------ binding
    async def _bind(self, message: Message, discord_user_id: int, guild_id: int | None,
                    code: str | None = None) -> None:
        tg = message.from_user
        assert tg is not None
        tg_id = int(tg.id)
        latest = self.store.verif_latest_for_tg(tg_id)
        if latest and latest["status"] == "pending":
            await message.answer(f"⏳ У тебя уже есть заявка <b>№{latest['id']}</b> на рассмотрении. Дождись решения администратора.")
            return
        if latest and latest["status"] == "approved":
            await message.answer("✅ Ты уже верифицирован.")
            return
        dban = self.store.discord_ban_get(int(discord_user_id))
        if dban is not None:
            await message.answer("⛔ Этот Discord-аккаунт забанен после отклонённой верификации.")
            return
        other = self.store.verif_latest_for_discord(int(discord_user_id))
        if other and other["status"] == "approved":
            await message.answer("⛔ Этот Discord-аккаунт уже верифицирован с другого Telegram-аккаунта.")
            return
        if other and other["status"] == "pending":
            await message.answer(f"⏳ На этот Discord-аккаунт уже подана заявка <b>№{other['id']}</b> с другого Telegram-аккаунта.")
            return
        try:
            duser = await self.hooks.resolve_user(int(discord_user_id))
        except Exception as e:
            self.log.warning("resolve_user(%s): %r", discord_user_id, e)
            duser = None
        if not duser:
            await message.answer("❌ Discord-пользователь с таким ID не найден на сервере. Проверь ID и попробуй ещё раз.")
            return

        tg_user_row = self.store.tg_user_touch(tg_id, tg.username, tg.first_name)
        ym, _note = estimate_tg_creation(tg_id, self.milestones)
        v = self.store.verif_create(
            guild_id, tg_id, tg.username, tg.first_name, tg.last_name, ym,
            tg_user_row.get("first_seen"), int(discord_user_id), duser.get("name"),
            duser.get("created_at"),
        )
        if code:
            self.store.tg_code_mark_used(code, tg_id)
        self.log.info("Верификация №%s: TG %s -> Discord %s (%s)", v["id"], tg_id, discord_user_id, duser.get("name"))
        await message.answer(
            f"📨 Заявка <b>№{v['id']}</b> отправлена на проверку.\n"
            f"• Telegram ID: <code>{tg_id}</code> · аккаунт создан: <b>{_esc(ym)}</b> <i>(оценка по ID)</i>\n"
            f"• Discord: {_esc(duser.get('name') or '—')} · ID <code>{discord_user_id}</code>\n\n"
            "Администратор проверит заявку — результат придёт сюда."
        )
        await self._notify_admins(v)

    async def _bind_by_query(self, message: Message, query: str) -> None:
        """Пользователь прислал Discord username / ник (после кнопки-ссылки в канал)."""
        q = str(query or "").strip().lstrip("@")
        if not q or self.hooks.search_users is None:
            await message.answer("Отправь свой Discord ID числом или username.")
            return
        try:
            hits = await self.hooks.search_users(q) or []
        except Exception as e:
            self.log.warning("search_users(%r): %r", q, e)
            hits = []
        ql = q.lower()
        exact = [h for h in hits
                 if (str(h.get("username") or "").lower() == ql or str(h.get("name") or "").lower() == ql)]
        if len(exact) == 1:
            hit = exact[0]
        elif len(hits) == 1:
            hit = hits[0]
        elif not hits:
            await message.answer(
                "❌ Не нашёл такой Discord-аккаунт на сервере.\n"
                "Отправь свой <b>Discord ID</b> числом: Discord → Настройки → Advanced → Developer Mode → "
                "правый клик по себе → Copy User ID."
            )
            return
        else:
            opts = "\n".join(f"• {_esc(h.get('name') or '—')} (@{_esc(h.get('username') or '—')})" for h in hits[:5])
            await message.answer(f"Нашёл несколько аккаунтов:\n{opts}\n\nОтправь свой Discord ID числом, чтобы выбрать точно.")
            return
        await self._bind(message, int(hit["id"]), _as_int(self.cfg.get("guild_id")) or None)

    def _verify_secret(self) -> str:
        """Секрет подписи диплинков: VERIFY_SECRET или Discord-токен (есть на обоих хостах)."""
        import os
        return ((os.environ.get("VERIFY_SECRET") or "").strip()
                or str(self.cfg.get("discord_token") or "").strip()
                or str(self.cfg.get("token") or "").strip())

    async def _bind_signed(self, message: Message, payload: str) -> None:
        """Диплинк ?start=v1... — Discord ID и время внутри подписаны HMAC, ввод руками не нужен."""
        ttl = _as_int(self.cfg.get("verification_code_ttl_minutes")) or 30
        parsed = core.parse_verify_token(payload, self._verify_secret(), max_age_seconds=ttl * 60)
        if parsed is None:
            await message.answer(
                "❌ Ссылка верификации недействительна или устарела.\n"
                "Нажми кнопку «✅ Пройти верификацию» в Discord ещё раз."
            )
            return
        discord_user_id, _issued = parsed
        await self._bind(message, int(discord_user_id), _as_int(self.cfg.get("guild_id")) or None)

    async def _bind_with_code(self, message: Message, raw_code: str) -> None:
        code = raw_code.strip().upper()
        row = self.store.tg_code_get(code)
        if not row:
            await message.answer("❌ Код не найден. Получи новый код в Discord командой <code>/verify</code>.")
            return
        if row.get("used_at"):
            await message.answer("❌ Этот код уже использован. Получи новый в Discord командой <code>/verify</code>.")
            return
        if row.get("expires_at", "") < core.now_iso():
            await message.answer("❌ Код истёк. Получи новый в Discord командой <code>/verify</code>.")
            return
        await self._bind(message, int(row["discord_user_id"]), row.get("guild_id"), code)

    # ------------------------------------------------------------------ router
    def _build_router(self) -> Router:
        router = Router(name="verify")

        @router.message(CommandStart())
        async def cmd_start(message: Message, command: CommandObject):
            u = message.from_user
            if u is None:
                return
            self.store.tg_user_touch(int(u.id), u.username, u.first_name)
            if self.store.tg_ban_get(int(u.id)):
                await message.answer("⛔ Доступ к боту ограничен.")
                return
            payload = (command.args or "").strip()
            if payload.startswith(core.VERIFY_TOKEN_PREFIX):
                await self._bind_signed(message, payload)
                return
            if payload.startswith("verify_"):
                await self._bind_with_code(message, payload[len("verify_"):])
                return
            if payload and payload.lower() not in ("panel", "verify", "start", "menu"):
                # диплинк с кодом без префикса — тоже пробуем как код
                if self.store.tg_code_get(payload):
                    await self._bind_with_code(message, payload)
                    return
                await self._bind_by_query(message, payload)
                return
            latest = self.store.verif_latest_for_tg(int(u.id))
            if latest:
                st = latest["status"]
                if st == "pending":
                    await message.answer(
                        f"⏳ Твоя заявка <b>№{latest['id']}</b> на рассмотрении у администратора.\n"
                        "Результат придёт сюда."
                    )
                elif st == "approved":
                    await message.answer("✅ Ты верифицирован.")
                else:
                    await message.answer("⛔ Твоя заявка отклонена.")
                return
            await message.answer(
                "👋 <b>Верификация</b>\n\n"
                "Отправь сюда свой <b>Discord ID</b> (числом) или <b>@username</b> — заявка сразу уйдёт администратору.\n"
                "Результат придёт в этот чат.\n\n"
                "<i>Где взять Discord ID: Discord → Настройки → Advanced → Developer Mode → "
                "правый клик по себе → Copy User ID.</i>"
            )

        @router.message(Command("id"))
        async def cmd_id(message: Message):
            await message.answer(f"Telegram ID: <code>{message.from_user.id}</code>\nChat ID: <code>{message.chat.id}</code>")

        @router.message(Command("pending"))
        async def cmd_pending(message: Message):
            if int(message.from_user.id) not in self.admin_ids:
                await message.answer("⛔ Команда только для администраторов.")
                return
            text, kb = self._list_view(0)
            await message.answer(text, reply_markup=kb)

        @router.message(Command("stats"))
        async def cmd_stats(message: Message):
            if int(message.from_user.id) not in self.admin_ids:
                await message.answer("⛔ Команда только для администраторов.")
                return
            c = self.store.verif_count()
            await message.answer(
                "📊 <b>Верификация</b>\n"
                f"• Ожидают: <b>{c.get('pending', 0)}</b>\n"
                f"• Подтверждено: <b>{c.get('approved', 0)}</b>\n"
                f"• Отклонено: <b>{c.get('rejected', 0)}</b>"
            )

        @router.message(F.text)
        async def on_text(message: Message):
            u = message.from_user
            if u is None:
                return
            self.store.tg_user_touch(int(u.id), u.username, u.first_name)
            if self.store.tg_ban_get(int(u.id)):
                await message.answer("⛔ Доступ к боту ограничен.")
                return
            text = (message.text or "").strip()
            if text.isdigit() and 15 <= len(text) <= 21:
                await self._bind(message, int(text), _as_int(self.cfg.get("guild_id")) or None)
                return
            if 6 <= len(text) <= 16 and text.replace("-", "").replace("_", "").isalnum() and not text.isdigit() \
                    and self.store.tg_code_get(text):
                await self._bind_with_code(message, text)
                return
            if 2 <= len(text) <= 40:
                await self._bind_by_query(message, text)
                return
            await message.answer("Отправь свой Discord ID числом или <b>@username</b> — либо получи код в Discord командой <code>/verify</code>.")

        @router.callback_query(F.data.startswith("l:p:"))
        async def on_list_page(cb: CallbackQuery):
            if int(cb.from_user.id) not in self.admin_ids:
                return await cb.answer("Нет доступа", show_alert=True)
            text, kb = self._list_view(_as_int(cb.data.split(":")[2]))
            await self._edit(cb.message.chat.id, cb.message.message_id, text, kb)
            await cb.answer()

        @router.callback_query(F.data.startswith("v:"))
        async def on_decision(cb: CallbackQuery):
            if int(cb.from_user.id) not in self.admin_ids:
                return await cb.answer("Нет доступа", show_alert=True)
            parts = cb.data.split(":")
            action = parts[1] if len(parts) > 1 else ""
            vid = _as_int(parts[2] if len(parts) > 2 else 0)
            ctx = parts[3] if len(parts) > 3 else "c"
            v = self.store.verif_get(vid)
            if v is None:
                return await cb.answer("Заявка не найдена", show_alert=True)
            if action in ("noask", "cancel"):
                if v["status"] != "pending":
                    return await cb.answer(f"Заявка №{vid} уже обработана: {STATUS_RU.get(v['status'], v['status'])}", show_alert=True)
                if action == "noask":
                    text = self._card_text(v) + "\n\n⚠️ <b>Подтверди отклонение:</b> участник будет забанен в Discord и в Telegram-боте."
                    await self._edit(cb.message.chat.id, cb.message.message_id, text,
                                     self._confirm_kb(vid, ctx, int(v["tg_user_id"])))
                elif ctx == "c":
                    await self._edit(cb.message.chat.id, cb.message.message_id, self._card_text(v), self._card_kb(vid))
                else:
                    text, kb = self._list_view(_as_int(ctx))
                    await self._edit(cb.message.chat.id, cb.message.message_id, text, kb)
                return await cb.answer()
            if action not in ("ok", "no"):
                return await cb.answer()
            if v["status"] != "pending":
                return await cb.answer(f"Заявка №{vid} уже обработана: {STATUS_RU.get(v['status'], v['status'])}", show_alert=True)

            admin = cb.from_user
            admin_name = f"@{admin.username}" if admin.username else (admin.full_name or str(admin.id))

            if action == "ok":
                try:
                    ok, note = await self.hooks.approve(int(v["discord_user_id"]), v.get("guild_id"))
                except Exception as e:
                    self.log.exception("approve hook упал")
                    ok, note = False, f"ошибка: {e!r}"
                if not ok:
                    return await cb.answer(f"Не удалось подтвердить: {note}", show_alert=True)
                v2 = self.store.verif_set_decision(vid, "approved", int(admin.id), admin_name, note)
                self.log.info("Верификация №%s подтверждена админом %s", vid, admin_name)
                await cb.answer("✅ Подтверждено")
                await self._notify_user(int(v2["tg_user_id"]),
                                        f"✅ <b>Верификация одобрена</b>\nЗаявка №{vid}. Доступ выдан.")
            else:
                try:
                    d_ok, note = await self.hooks.reject(int(v["discord_user_id"]), v.get("guild_id"),
                                                         "Верификация отклонена администратором")
                except Exception as e:
                    self.log.exception("reject hook упал")
                    d_ok, note = False, f"Discord: ошибка {e!r}"
                self.store.tg_ban_add(int(v["tg_user_id"]), int(v["discord_user_id"]), "Верификация отклонена")
                ban_chat = _as_int(self.cfg.get("telegram_ban_chat_id"))
                if ban_chat:
                    try:
                        await self.bot.ban_chat_member(ban_chat, int(v["tg_user_id"]), revoke_messages=True)
                        note = (note + "; Telegram-чат: забанен").strip("; ")
                    except Exception as e:
                        self.log.warning("Не удалось забанить TG %s в чате %s: %r", v["tg_user_id"], ban_chat, e)
                        note = (note + f"; Telegram-чат: ошибка ({e})").strip("; ")
                else:
                    note = (note + "; Telegram-бот: забанен").strip("; ")
                v2 = self.store.verif_set_decision(vid, "rejected", int(admin.id), admin_name, note)
                self.log.info("Верификация №%s отклонена админом %s: %s", vid, admin_name, note)
                await cb.answer("⛔ Отклонено")
                await self._notify_user(int(v2["tg_user_id"]),
                                        f"⛔ <b>Верификация отклонена</b>\nЗаявка №{vid}.")
            await self._refresh_after(v2, cb, ctx, delete_card=(action == "ok"))
            return None

        return router

    async def _refresh_after(self, v: dict, cb: CallbackQuery, ctx: str, delete_card: bool = False) -> None:
        if delete_card:
            # подтверждённая заявка убирается из чата: карточка удаляется, список перерисовывается без неё
            card_chat, card_msg = _as_int(v.get("card_chat_id")), _as_int(v.get("card_message_id"))
            cb_chat, cb_msg = int(cb.message.chat.id), int(cb.message.message_id)
            if card_chat and card_msg and (card_chat, card_msg) != (cb_chat, cb_msg):
                await self._delete(card_chat, card_msg)
            if ctx == "c":
                await self._delete(cb_chat, cb_msg)
            else:
                text, kb = self._list_view(_as_int(ctx))
                await self._edit(cb_chat, cb_msg, text, kb)
            return
        decided_text = self._decided_text(v)
        # карточка в админ-чате (если решение принято из списка — обновляем и её)
        card_chat, card_msg = _as_int(v.get("card_chat_id")), _as_int(v.get("card_message_id"))
        cb_chat, cb_msg = int(cb.message.chat.id), int(cb.message.message_id)
        if card_chat and card_msg and (card_chat, card_msg) != (cb_chat, cb_msg):
            await self._edit(card_chat, card_msg, decided_text, None)
        if ctx == "c":
            await self._edit(cb_chat, cb_msg, decided_text, None)
        else:
            text, kb = self._list_view(_as_int(ctx))
            await self._edit(cb_chat, cb_msg, text, kb)
