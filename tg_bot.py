# -*- coding: utf-8 -*-
"""Отдельный Telegram-бот верификации для хостинга (без Discord-шлюза и без локального bot.py).

Работает с Discord через REST (та же bot-токен-связка):
  approve -> PUT /guilds/{g}/members/{u}/roles/{role}
  reject  -> PUT /guilds/{g}/bans/{u}
  resolve -> GET /users/{u}
  search  -> GET /guilds/{g}/members/search
Своя база SQLite (verify.db) — заявки, коды, баны.

Запуск: python tg_bot.py
ENV:
  TELEGRAM_TOKEN      токен Telegram-бота (или telegram_token из config.json)
  DISCORD_TOKEN       токен Discord-бота (или token из config.json)
  DISCORD_GUILD_ID    ID сервера (или guild_id из config.json)
  TG_ADMIN_IDS        TG ID админов через запятую
  TG_ADMIN_CHAT_ID    чат для карточек (0 -> ЛС админам)
  TG_BAN_CHAT_ID      чат, где банить отклонённых (0 -> только в боте)
  VERIFIED_ROLE_ID    роль, выдаваемая после подтверждения
  VERIFY_DB_PATH      путь к SQLite (по умолчанию verify.db рядом)
"""
from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import sys
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp

import orders_core as core
from telegram_verify import Hooks, TelegramVerifier

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
API = "https://discord.com/api/v10"
log = logging.getLogger("tg_verify_host")


def snowflake_iso(uid) -> str | None:
    """Дата создания Discord-аккаунта из snowflake ID (без discord.py)."""
    try:
        ms = (int(uid) >> 22) + 1420070400000
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


def _int_env(name: str, default=0) -> int:
    try:
        return int(_env(name, str(default)))
    except (TypeError, ValueError):
        return 0


def _int_list(text) -> list[int]:
    out: list[int] = []
    for p in str(text or "").replace(";", ",").split(","):
        p = p.strip()
        if p:
            try:
                out.append(int(p))
            except ValueError:
                pass
    return out


def _file_config() -> dict:
    path = os.path.join(BASE_DIR, "config.json")
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def build_config() -> dict:
    """Конфиг из ENV с откатом на config.json (env имеет приоритет)."""
    fc = _file_config()
    cfg = {
        "telegram_token": _env("TELEGRAM_TOKEN", _env("TG_TOKEN", str(fc.get("telegram_token") or ""))),
        "telegram_admin_ids": _int_list(_env("TG_ADMIN_IDS")) or list(fc.get("telegram_admin_ids") or []),
        "telegram_admin_chat_id": _int_env("TG_ADMIN_CHAT_ID", int(fc.get("telegram_admin_chat_id") or 0)),
        "telegram_ban_chat_id": _int_env("TG_BAN_CHAT_ID", int(fc.get("telegram_ban_chat_id") or 0)),
        "guild_id": _int_env("DISCORD_GUILD_ID", int(fc.get("guild_id") or 0)),
        "verified_role_id": _int_env("VERIFIED_ROLE_ID", int(fc.get("verified_role_id") or 0)),
        "tg_id_milestones": fc.get("tg_id_milestones"),
        "discord_token": _env("DISCORD_TOKEN", _env("DISCORD_BOT_TOKEN", str(fc.get("token") or ""))),
    }
    return cfg


class DiscordREST:
    """Минимальный REST-клиент Discord (bot token)."""

    def __init__(self, token: str):
        self.token = (token or "").strip()
        self._session: aiohttp.ClientSession | None = None

    async def _s(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _headers(self, reason: str | None = None) -> dict:
        h = {"Authorization": f"Bot {self.token}", "User-Agent": "DiscordBot (https://example.com, 1.0)"}
        if reason:
            h["X-Audit-Log-Reason"] = quote(str(reason)[:400], safe="")
        return h

    async def get(self, path: str, params: dict | None = None) -> tuple[int, object]:
        if not self.token:
            return 0, "DISCORD_TOKEN не задан"
        try:
            s = await self._s()
            async with s.get(API + path, params=params, headers=self._headers()) as r:
                text = await r.text()
                try:
                    data = json.loads(text) if text else None
                except ValueError:
                    data = text
                return r.status, data
        except Exception as e:
            return 0, repr(e)

    async def put(self, path: str, json_body: dict | None = None, reason: str | None = None) -> tuple[int, object]:
        if not self.token:
            return 0, "DISCORD_TOKEN не задан"
        try:
            s = await self._s()
            async with s.put(API + path, json=json_body if json_body is not None else {}, headers=self._headers(reason)) as r:
                text = await r.text()
                try:
                    data = json.loads(text) if text else None
                except ValueError:
                    data = text
                return r.status, data
        except Exception as e:
            return 0, repr(e)


def make_hooks(rest: DiscordREST, cfg: dict, store: core.Store) -> Hooks:
    """Мосты Telegram-бота в Discord через REST (те же операции, что у локального bot.py)."""
    guild_default = int(cfg.get("guild_id") or 0)
    role_id = int(cfg.get("verified_role_id") or 0)

    async def resolve_user(discord_user_id: int) -> dict | None:
        uid = int(discord_user_id)
        created = snowflake_iso(uid)
        status, data = await rest.get(f"/users/{uid}")
        if status != 200 or not isinstance(data, dict):
            log.warning("resolve_user(%s): HTTP %s %s", uid, status, str(data)[:200])
            return None
        name = (data.get("global_name") or data.get("username") or "").strip() or f"user {uid}"
        return {"id": uid, "name": name, "created_at": created}

    async def search_users(query: str) -> list[dict]:
        gid = guild_default
        if not gid:
            return []
        status, data = await rest.get(f"/guilds/{gid}/members/search",
                                      params={"query": str(query)[:100], "limit": 5})
        if status != 200 or not isinstance(data, list):
            log.warning("search_users(%r): HTTP %s %s", query, status, str(data)[:200])
            return []
        out = []
        for m in data:
            u = (m or {}).get("user") or {}
            try:
                uid = int(u["id"])
            except (KeyError, TypeError, ValueError):
                continue
            out.append({"id": uid, "username": u.get("username") or "",
                        "name": m.get("nick") or u.get("global_name") or u.get("username") or ""})
        return out

    async def approve(discord_user_id: int, guild_id: int | None) -> tuple[bool, str]:
        gid = int(guild_id or guild_default or 0)
        if not gid:
            return False, "DISCORD_GUILD_ID не задан"
        if not role_id:
            return False, "VERIFIED_ROLE_ID не задан на хосте"
        status, data = await rest.put(f"/guilds/{gid}/members/{int(discord_user_id)}/roles/{role_id}",
                                      reason="Верификация подтверждена в Telegram")
        if status in (200, 204):
            log.info("Верификация: Discord %s получил роль %s", discord_user_id, role_id)
            return True, f"Discord: выдана роль {role_id}"
        if status == 404:
            return False, "участник не найден на сервере Discord — пусть зайдёт по инвайту и админ подтвердит ещё раз"
        if status == 403:
            return False, "у бота нет прав выдать роль (нужно Manage Roles, роль бота — выше выдаваемой)"
        return False, f"Discord: ошибка выдачи роли (HTTP {status})"

    async def reject(discord_user_id: int, guild_id: int | None, reason: str) -> tuple[bool, str]:
        gid = int(guild_id or guild_default or 0)
        if not gid:
            return False, "Discord: DISCORD_GUILD_ID не задан"
        uid = int(discord_user_id)
        status, data = await rest.put(f"/guilds/{gid}/bans/{uid}", json_body={"delete_message_seconds": 0},
                                      reason=reason)
        if status in (200, 204) or (status == 400 and "already" in str(data).lower()):
            store.discord_ban_add(uid, None, reason)
            log.info("Верификация: Discord %s забанен (%s)", uid, reason)
            return True, "Discord: забанен"
        if status == 403:
            return False, "Discord: нет прав на бан (нужно Ban Members)"
        return False, f"Discord: ошибка бана (HTTP {status})"

    return Hooks(resolve_user=resolve_user, approve=approve, reject=reject, search_users=search_users)


def setup_logging(level: str = "INFO") -> None:
    log.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    try:
        fh = logging.handlers.RotatingFileHandler(os.path.join(BASE_DIR, "tg_host.log"), maxBytes=2 * 1024 * 1024,
                                                  backupCount=2, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except Exception:
        pass


async def _amain(verifier: TelegramVerifier, store: core.Store, rest: DiscordREST) -> None:
    try:
        await verifier.run()
    finally:
        try:
            await verifier.stop()
        except Exception:
            pass
        await rest.close()
        try:
            store.close()
        except Exception:
            pass


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    cfg = build_config()
    token = cfg.get("telegram_token") or ""
    if not token:
        log.error("Не задан TELEGRAM_TOKEN (или telegram_token в config.json)")
        return 2
    if not cfg.get("discord_token"):
        log.warning("DISCORD_TOKEN не задан — подтверждение/отклонение не сможет выдать роль или забанить в Discord")
    if not cfg.get("telegram_admin_ids") and not cfg.get("telegram_admin_chat_id"):
        log.warning("TG_ADMIN_IDS не задан — подтверждать/отклонять заявки будет некому")
    db_path = _env("VERIFY_DB_PATH", os.path.join(BASE_DIR, "verify.db"))
    store = core.Store(db_path)
    rest = DiscordREST(cfg["discord_token"])
    verifier = TelegramVerifier(token=token, store=store, cfg=cfg, hooks=make_hooks(rest, cfg, store), log=log)
    log.info("tg_bot (host mode): db=%s, guild=%s, role=%s, admins=%s", db_path, cfg.get("guild_id"),
             cfg.get("verified_role_id"), cfg.get("telegram_admin_ids"))
    try:
        asyncio.run(_amain(verifier, store, rest))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
