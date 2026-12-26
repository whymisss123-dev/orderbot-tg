# -*- coding: utf-8 -*-
"""Storage + state machine for the Discord orders bot. No discord imports here, so it is unit-testable offline."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

# --------------------------------------------------------------------------------------
# Signed Telegram deep-link tokens for verification (shared by Discord and Telegram bots)
# Payload fits Telegram's 64-char ?start= limit and needs no shared database:
#   v1<discord_id>_<unix_ts_base36>_<hmac_sha256_8b_base64url>
# The secret is VERIFY_SECRET if set, otherwise the Discord bot token (present on both hosts).
# --------------------------------------------------------------------------------------
VERIFY_TOKEN_PREFIX = "v1"
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _int36(n: int) -> str:
    n = int(n)
    if n == 0:
        return "0"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = _B36[r] + out
    return out


def verify_token_sig(discord_user_id: int, ts: int, secret: str) -> str:
    msg = f"{int(discord_user_id)}:{int(ts)}".encode("ascii")
    sig = hmac.new(str(secret).encode("utf-8"), msg, hashlib.sha256).digest()[:8]
    return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")


def make_verify_token(discord_user_id: int, secret: str, ttl_seconds: int = 1800,
                      now: int | None = None) -> str:
    if not secret:
        raise ValueError("verify secret is empty")
    ts = int(time.time() if now is None else now)
    return f"{VERIFY_TOKEN_PREFIX}{int(discord_user_id)}_{_int36(ts)}_{verify_token_sig(discord_user_id, ts, secret)}"


def parse_verify_token(payload: str, secret: str, max_age_seconds: int = 1800,
                       now: int | None = None) -> tuple[int, int] | None:
    """Return (discord_user_id, issued_ts) if the signature is valid and the token is not expired."""
    if not secret:
        return None
    p = str(payload or "").strip()
    if not p.startswith(VERIFY_TOKEN_PREFIX):
        return None
    parts = p[len(VERIFY_TOKEN_PREFIX):].split("_")
    if len(parts) != 3:
        return None
    uid_s, ts_s, sig = parts
    if not uid_s.isdigit() or not ts_s or not sig:
        return None
    try:
        ts = int(ts_s, 36)
    except ValueError:
        return None
    uid = int(uid_s)
    if not hmac.compare_digest(sig, verify_token_sig(uid, ts, secret)):
        return None
    cur = int(time.time() if now is None else now)
    if ts > cur + 300:
        return None
    if cur - ts > int(max_age_seconds):
        return None
    return uid, ts


STATUS_OPEN = "open"
STATUS_PENDING = "pending"
STATUS_TAKEN = "taken"
STATUS_DONE = "done"
STATUSES = (STATUS_OPEN, STATUS_PENDING, STATUS_TAKEN, STATUS_DONE)
KIND_REGULAR = "regular"
KIND_RESELLER = "reseller"
KINDS = (KIND_REGULAR, KIND_RESELLER)
# statuses an admin can set from the admin card; "pending" is only produced by an executor pressing "Взять"
ADMIN_SETTABLE = (STATUS_OPEN, STATUS_TAKEN, STATUS_DONE)

STATUS_LABEL = {
    STATUS_OPEN: "Свободен",
    STATUS_PENDING: "Ожидает подтверждения",
    STATUS_TAKEN: "Взят",
    STATUS_DONE: "Выполнен",
}
STATUS_EMOJI = {
    STATUS_OPEN: "🟢",
    STATUS_PENDING: "🟡",
    STATUS_TAKEN: "🟠",
    STATUS_DONE: "🔴",
}

_FIELDS = (
    "guild_id", "kind", "title", "description", "amount", "status", "created_by", "created_at",
    "taken_by", "taken_at", "done_at", "ticket_channel_id", "public_channel_id",
    "public_message_id", "admin_channel_id", "admin_message_id", "claimants", "updated_at",
)


class OrderError(Exception):
    """User-facing error (bad amount, order already taken, unknown status...)."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_amount(text: str) -> str:
    """'1 500,50 ₽' -> '1500.50'; '1500' -> '1500'. Raises OrderError on garbage."""
    raw = str(text or "").strip()
    if "-" in raw:
        raise OrderError("Сумма должна быть больше нуля")
    cleaned = raw.replace("\u00a0", " ").replace(" ", "").replace(",", ".")
    cleaned = re.sub(r"[^0-9.]", "", cleaned)
    if cleaned.count(".") > 1 or not cleaned or cleaned == ".":
        raise OrderError("Сумма указана неверно — введи число, например 1500")
    try:
        value = float(cleaned)
    except ValueError:
        raise OrderError("Сумма указана неверно — введи число, например 1500")
    if value <= 0:
        raise OrderError("Сумма должна быть больше нуля")
    if value == int(value):
        return str(int(value))
    return f"{value:.2f}"


def format_amount(amount: str, currency: str = "₽") -> str:
    s = str(amount or "0")
    whole, _, frac = s.partition(".")
    neg = whole.startswith("-")
    digits = whole.lstrip("-") or "0"
    groups = []
    while digits:
        groups.insert(0, digits[-3:])
        digits = digits[:-3]
    out = " ".join(groups)
    if frac:
        out += "," + frac
    return f"{'-' if neg else ''}{out} {currency}".strip()


class Store:
    """SQLite-backed order store. Thread-safe enough for discord.py's single event loop + worker threads."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'regular',
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_by INTEGER,
                    created_at TEXT NOT NULL,
                    taken_by INTEGER,
                    taken_at TEXT,
                    done_at TEXT,
                    ticket_channel_id INTEGER,
                    public_channel_id INTEGER,
                    public_message_id INTEGER,
                    admin_channel_id INTEGER,
                    admin_message_id INTEGER,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS verifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER,
                    tg_user_id INTEGER NOT NULL,
                    tg_username TEXT,
                    tg_first_name TEXT,
                    tg_last_name TEXT,
                    tg_created_est TEXT,
                    tg_first_seen TEXT,
                    discord_user_id INTEGER NOT NULL,
                    discord_name TEXT,
                    discord_created_at TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by INTEGER,
                    decided_by_name TEXT,
                    decision_note TEXT,
                    card_chat_id INTEGER,
                    card_message_id INTEGER
                );
                CREATE TABLE IF NOT EXISTS tg_users (
                    tg_user_id INTEGER PRIMARY KEY,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT,
                    username TEXT,
                    first_name TEXT
                );
                CREATE TABLE IF NOT EXISTS tg_bans (
                    tg_user_id INTEGER PRIMARY KEY,
                    discord_user_id INTEGER,
                    reason TEXT,
                    banned_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS discord_bans (
                    discord_user_id INTEGER PRIMARY KEY,
                    tg_user_id INTEGER,
                    reason TEXT,
                    banned_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tg_codes (
                    code TEXT PRIMARY KEY,
                    discord_user_id INTEGER NOT NULL,
                    guild_id INTEGER,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_by INTEGER,
                    used_at TEXT
                );
                """
            )
            self._conn.commit()
            self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after the first release (old DBs keep working)."""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(orders)").fetchall()}
        if "kind" not in cols:
            self._conn.execute("ALTER TABLE orders ADD COLUMN kind TEXT NOT NULL DEFAULT 'regular'")
        if "claimants" not in cols:
            # JSON list of executors who pressed «Взять» while the order waits for admin confirmation:
            # [{"user_id": 1, "ticket_channel_id": 2, "at": "2026-.."}]
            self._conn.execute("ALTER TABLE orders ADD COLUMN claimants TEXT")
        self._conn.commit()

    # --- low level -----------------------------------------------------------------
    def _row(self, row) -> dict | None:
        return dict(row) if row is not None else None

    def get(self, order_id: int) -> dict | None:
        with self._lock:
            return self._row(self._conn.execute("SELECT * FROM orders WHERE id=?", (int(order_id),)).fetchone())

    def list_orders(self, guild_id: int | None = None, status: str | None = None,
                    kind: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM orders", []
        where = []
        if guild_id is not None:
            where.append("guild_id=?")
            args.append(int(guild_id))
        if status:
            where.append("status=?")
            args.append(status)
        if kind:
            where.append("kind=?")
            args.append(str(kind))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC"
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def update(self, order_id: int, **fields) -> dict:
        bad = [k for k in fields if k not in _FIELDS]
        if bad:
            raise OrderError(f"Неизвестные поля: {bad}")
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            cur = self._conn.execute(f"UPDATE orders SET {cols} WHERE id=?", (*fields.values(), int(order_id)))
            self._conn.commit()
            if cur.rowcount == 0:
                raise OrderError(f"Заказ #{order_id} не найден")
            return self.get(order_id)  # type: ignore[return-value]

    def delete(self, order_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM orders WHERE id=?", (int(order_id),))
            self._conn.commit()
            return cur.rowcount > 0

    # --- state machine ---------------------------------------------------------------
    def create_order(self, guild_id: int, title: str, description: str, amount: str, created_by: int,
                     kind: str = KIND_REGULAR) -> dict:
        if kind not in KINDS:
            raise OrderError(f"Неизвестный тип заказа: {kind}")
        title = str(title or "").strip()
        description = str(description or "").strip()
        if not title:
            raise OrderError("Укажи название заказа")
        if not description:
            raise OrderError("Укажи описание заказа")
        amount_norm = parse_amount(amount)
        ts = now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO orders (guild_id, kind, title, description, amount, status, created_by, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (int(guild_id), kind, title[:200], description[:3800], amount_norm, STATUS_OPEN, int(created_by), ts, ts),
            )
            self._conn.commit()
            return self.get(cur.lastrowid)  # type: ignore[return-value]

    def take_order(self, order_id: int, user_id: int, ticket_channel_id: int | None = None) -> dict:
        """Executor pressed 'Взять': open -> pending (atomic, only one executor can win)."""
        ts = now_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE orders SET status=?, taken_by=?, taken_at=?, done_at=NULL, ticket_channel_id=?, updated_at=?"
                " WHERE id=? AND status=?",
                (STATUS_PENDING, int(user_id), ts, ticket_channel_id, ts, int(order_id), STATUS_OPEN),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                order = self.get(order_id)
                if order is None:
                    raise OrderError("Заказ не найден")
                raise OrderError("Этот заказ уже нельзя взять")
            return self.get(order_id)  # type: ignore[return-value]

    # --- «ждут подтверждения»: пока админ не подтвердил взятие, заказ могут брать другие --------
    def claimants(self, order_id: int) -> list[dict]:
        """List of executors who pressed «Взять» and are waiting for the admin to confirm."""
        order = self.get(order_id)
        if not order:
            return []
        raw = order.get("claimants")
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    return [c for c in data if isinstance(c, dict)]
            except Exception:
                pass
        # legacy rows: pending with a single taken_by and no claimants column value
        if order["status"] == STATUS_PENDING and order.get("taken_by"):
            return [{"user_id": int(order["taken_by"]),
                     "ticket_channel_id": order.get("ticket_channel_id"),
                     "at": order.get("taken_at") or order.get("updated_at") or ""}]
        return []

    def claim_order(self, order_id: int, user_id: int, ticket_channel_id: int | None = None) -> dict:
        """Executor pressed 'Взять'. Allowed while the order is open OR pending (admin not confirmed yet).
        Adds the executor to the claimants list; the first claimant stays the primary taken_by.
        Raises OrderError when the order is taken/done or this executor already claimed it.
        """
        ts = now_iso()
        uid = int(user_id)
        with self._lock:
            order = self.get(order_id)
            if order is None:
                raise OrderError("Заказ не найден")
            if order["status"] not in (STATUS_OPEN, STATUS_PENDING):
                raise OrderError("Этот заказ уже нельзя взять")
            current = self.claimants(order_id)
            if any(int(c.get("user_id") or 0) == uid for c in current):
                raise OrderError("Ты уже взял этот заказ — ждёшь подтверждения администратора")
            current.append({"user_id": uid, "ticket_channel_id": ticket_channel_id, "at": ts})
            status = order["status"]
            primary = order.get("taken_by")
            ticket = order.get("ticket_channel_id")
            if status == STATUS_OPEN:
                status = STATUS_PENDING
                primary = uid
                ticket = ticket_channel_id
            cur = self._conn.execute(
                "UPDATE orders SET status=?, taken_by=?, taken_at=COALESCE(taken_at, ?), done_at=NULL,"
                " ticket_channel_id=?, claimants=?, updated_at=?"
                " WHERE id=? AND status IN (?, ?)",
                (status, int(primary) if primary else uid, ts, ticket, json.dumps(current, ensure_ascii=False), ts,
                 int(order_id), STATUS_OPEN, STATUS_PENDING),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise OrderError("Этот заказ уже нельзя взять")
            return self.get(order_id)  # type: ignore[return-value]

    def set_ticket(self, order_id: int, channel_id: int) -> dict:
        return self.update(order_id, ticket_channel_id=int(channel_id))

    def reopen(self, order_id: int) -> dict:
        """Rollback helper: if ticket creation failed right after take_order()."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE orders SET status=?, taken_by=NULL, taken_at=NULL, ticket_channel_id=NULL, claimants=NULL,"
                " updated_at=? WHERE id=? AND status=?",
                (STATUS_OPEN, now_iso(), int(order_id), STATUS_PENDING),
            )
            self._conn.commit()
            order = self.get(order_id)
            if order is None:
                raise OrderError("Заказ не найден")
            return order

    def set_status(self, order_id: int, status: str) -> dict:
        """Admin action. Allowed: open / taken / done."""
        if status not in ADMIN_SETTABLE:
            raise OrderError(f"Недопустимый статус: {status}")
        order = self.get(order_id)
        if order is None:
            raise OrderError("Заказ не найден")
        ts = now_iso()
        if status == STATUS_OPEN:
            # back to open: drop executor + ticket link so a new executor can take it
            return self.update(order_id, status=STATUS_OPEN, taken_by=None, taken_at=None,
                               ticket_channel_id=None, done_at=None, claimants=None)
        if status == STATUS_TAKEN:
            fields = {"status": STATUS_TAKEN, "done_at": None}
            if not order.get("taken_at"):
                fields["taken_at"] = ts
            return self.update(order_id, **fields)
        # done
        return self.update(order_id, status=STATUS_DONE, done_at=ts)

    # --- meta ------------------------------------------------------------------------
    def meta_get(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def meta_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    def meta_del(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM meta WHERE key=?", (key,))
            self._conn.commit()

    # --- verification (Telegram <-> Discord) ------------------------------------------
    def tg_user_touch(self, tg_user_id: int, username: str | None, first_name: str | None) -> dict:
        ts = now_iso()
        uid = int(tg_user_id)
        with self._lock:
            self._conn.execute(
                "INSERT INTO tg_users (tg_user_id, first_seen, last_seen, username, first_name) VALUES (?,?,?,?,?)"
                " ON CONFLICT(tg_user_id) DO UPDATE SET last_seen=excluded.last_seen,"
                " username=excluded.username, first_name=excluded.first_name",
                (uid, ts, ts, username, first_name),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM tg_users WHERE tg_user_id=?", (uid,)).fetchone()
            return dict(row)

    def tg_user_get(self, tg_user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tg_users WHERE tg_user_id=?", (int(tg_user_id),)).fetchone()
            return self._row(row)

    def tg_ban_add(self, tg_user_id: int, discord_user_id: int | None, reason: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO tg_bans (tg_user_id, discord_user_id, reason, banned_at) VALUES (?,?,?,?)"
                " ON CONFLICT(tg_user_id) DO UPDATE SET discord_user_id=excluded.discord_user_id,"
                " reason=excluded.reason, banned_at=excluded.banned_at",
                (int(tg_user_id), int(discord_user_id) if discord_user_id else None, str(reason or ""), now_iso()),
            )
            self._conn.commit()

    def tg_ban_get(self, tg_user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tg_bans WHERE tg_user_id=?", (int(tg_user_id),)).fetchone()
            return self._row(row)

    def discord_ban_add(self, discord_user_id: int, tg_user_id: int | None, reason: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO discord_bans (discord_user_id, tg_user_id, reason, banned_at) VALUES (?,?,?,?)"
                " ON CONFLICT(discord_user_id) DO UPDATE SET tg_user_id=excluded.tg_user_id,"
                " reason=excluded.reason, banned_at=excluded.banned_at",
                (int(discord_user_id), int(tg_user_id) if tg_user_id else None, str(reason or ""), now_iso()),
            )
            self._conn.commit()

    def discord_ban_get(self, discord_user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM discord_bans WHERE discord_user_id=?", (int(discord_user_id),)).fetchone()
            return self._row(row)

    def tg_code_create(self, code: str, discord_user_id: int, guild_id: int | None, ttl_minutes: int = 30) -> dict:
        from datetime import timedelta
        ts = datetime.now(timezone.utc)
        used = (ts - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            # housekeeping: drop stale one-time codes so the table never grows unbounded
            self._conn.execute("DELETE FROM tg_codes WHERE expires_at < ?", (used,))
            code = str(code).strip().upper()
            self._conn.execute(
                "INSERT INTO tg_codes (code, discord_user_id, guild_id, created_at, expires_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(code) DO UPDATE SET discord_user_id=excluded.discord_user_id,"
                " guild_id=excluded.guild_id, created_at=excluded.created_at, expires_at=excluded.expires_at,"
                " used_by=NULL, used_at=NULL",
                (code, int(discord_user_id), int(guild_id) if guild_id else None,
                 ts.strftime("%Y-%m-%dT%H:%M:%SZ"), (ts + timedelta(minutes=int(ttl_minutes))).strftime("%Y-%m-%dT%H:%M:%SZ")),
            )
            self._conn.commit()
            return self.tg_code_get(code)  # type: ignore[return-value]

    def tg_code_get(self, code: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tg_codes WHERE code=?", (str(code).strip().upper(),)).fetchone()
            return self._row(row)

    def tg_code_mark_used(self, code: str, tg_user_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE tg_codes SET used_by=?, used_at=? WHERE code=?",
                               (int(tg_user_id), now_iso(), str(code).strip().upper()))
            self._conn.commit()

    def verif_create(self, guild_id: int | None, tg_user_id: int, tg_username: str | None,
                     tg_first_name: str | None, tg_last_name: str | None, tg_created_est: str | None,
                     tg_first_seen: str | None, discord_user_id: int, discord_name: str | None,
                     discord_created_at: str | None) -> dict:
        ts = now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO verifications (guild_id, tg_user_id, tg_username, tg_first_name, tg_last_name,"
                " tg_created_est, tg_first_seen, discord_user_id, discord_name, discord_created_at, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(guild_id) if guild_id else None, int(tg_user_id), tg_username, tg_first_name, tg_last_name,
                 tg_created_est, tg_first_seen, int(discord_user_id), discord_name, discord_created_at, "pending", ts),
            )
            self._conn.commit()
            return self.verif_get(cur.lastrowid)  # type: ignore[return-value]

    def verif_get(self, verif_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM verifications WHERE id=?", (int(verif_id),)).fetchone()
            return self._row(row)

    def verif_list(self, status: str | None = None, limit: int = 200) -> list[dict]:
        sql, args = "SELECT * FROM verifications", []
        if status:
            sql += " WHERE status=?"
            args.append(str(status))
        sql += " ORDER BY id ASC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def verif_count(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS n FROM verifications GROUP BY status").fetchall()
            return {r["status"]: int(r["n"]) for r in rows}

    def verif_latest_for_tg(self, tg_user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM verifications WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
                                     (int(tg_user_id),)).fetchone()
            return self._row(row)

    def verif_latest_for_discord(self, discord_user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM verifications WHERE discord_user_id=? ORDER BY id DESC LIMIT 1",
                                     (int(discord_user_id),)).fetchone()
            return self._row(row)

    def verif_set_decision(self, verif_id: int, status: str, decided_by: int | None, decided_by_name: str | None,
                           note: str | None = None) -> dict:
        if status not in ("approved", "rejected", "pending"):
            raise OrderError(f"Недопустимый статус заявки: {status}")
        with self._lock:
            self._conn.execute(
                "UPDATE verifications SET status=?, decided_at=?, decided_by=?, decided_by_name=?, decision_note=?"
                " WHERE id=?",
                (status, now_iso() if status != "pending" else None, decided_by, decided_by_name, note, int(verif_id)),
            )
            self._conn.commit()
            return self.verif_get(verif_id)  # type: ignore[return-value]

    def verif_clear_card(self, verif_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE verifications SET card_chat_id=NULL, card_message_id=NULL WHERE id=?",
                               (int(verif_id),))
            self._conn.commit()

    def verif_set_card(self, verif_id: int, chat_id: int, message_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE verifications SET card_chat_id=?, card_message_id=? WHERE id=?",
                               (int(chat_id), int(message_id), int(verif_id)))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
