from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import aiosqlite

from .pricing import calculate_reseller_discount, calculate_volume_price, normalize_tiers
from .referrals import calculate_reseller_commission


def utc_now() -> datetime:
    return datetime.now(UTC)


def _stamp(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="seconds")


def _dict(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Database:
    """Small, single-process SQLite store with explicit write transactions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            # Windows ACLs control access on the target desktop; chmod is best effort.
            pass
        async with aiosqlite.connect(self.path, timeout=30) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("PRAGMA busy_timeout=30000")
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    phone_ciphertext TEXT,
                    bale_user_id INTEGER UNIQUE,
                    referred_by_reseller_user_id INTEGER REFERENCES resellers(user_id),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    price_toman INTEGER NOT NULL CHECK(price_toman > 0),
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
                    provider_key TEXT NOT NULL DEFAULT 'inventory',
                    duration_days INTEGER NOT NULL DEFAULT 30,
                    data_limit_gb INTEGER NOT NULL DEFAULT 0,
                    pricing_mode TEXT NOT NULL DEFAULT 'fixed' CHECK(pricing_mode IN ('fixed', 'per_gb')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pricing_tiers (
                    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
                    min_gb INTEGER NOT NULL CHECK(min_gb BETWEEN 1 AND 1000000),
                    rate_toman INTEGER NOT NULL CHECK(rate_toman > 0),
                    PRIMARY KEY(plan_id, min_gb)
                );

                CREATE TABLE IF NOT EXISTS coupons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    discount_percent INTEGER NOT NULL CHECK(discount_percent BETWEEN 1 AND 90),
                    max_redemptions INTEGER NOT NULL DEFAULT 0 CHECK(max_redemptions >= 0),
                    expires_at TEXT,
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reseller_applications (
                    user_id INTEGER PRIMARY KEY REFERENCES users(user_id),
                    status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected')),
                    submitted_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    reviewed_by INTEGER
                );

                CREATE TABLE IF NOT EXISTS resellers (
                    user_id INTEGER PRIMARY KEY REFERENCES users(user_id),
                    discount_percent INTEGER NOT NULL CHECK(discount_percent BETWEEN 1 AND 90),
                    commission_percent INTEGER NOT NULL DEFAULT 0 CHECK(commission_percent BETWEEN 0 AND 90),
                    referral_code TEXT,
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reseller_plan_discounts (
                    user_id INTEGER NOT NULL REFERENCES resellers(user_id) ON DELETE CASCADE,
                    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
                    discount_percent INTEGER NOT NULL CHECK(discount_percent BETWEEN 1 AND 90),
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
                    updated_by INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(user_id, plan_id)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(user_id),
                    plan_id INTEGER NOT NULL REFERENCES plans(id),
                    amount_toman INTEGER NOT NULL CHECK(amount_toman > 0),
                    discount_toman INTEGER NOT NULL DEFAULT 0,
                    coupon_id INTEGER REFERENCES coupons(id),
                    requested_gb INTEGER,
                    payment_method TEXT NOT NULL DEFAULT 'manual' CHECK(payment_method IN ('manual', 'bale')),
                    reseller_discount_toman INTEGER NOT NULL DEFAULT 0 CHECK(reseller_discount_toman >= 0),
                    commission_reseller_user_id INTEGER REFERENCES resellers(user_id),
                    commission_percent INTEGER NOT NULL DEFAULT 0 CHECK(commission_percent BETWEEN 0 AND 90),
                    commission_toman INTEGER NOT NULL DEFAULT 0 CHECK(commission_toman >= 0),
                    status TEXT NOT NULL CHECK(status IN (
                        'awaiting_payment', 'pending_review', 'paid', 'rejected', 'cancelled', 'expired'
                    )),
                    receipt_kind TEXT,
                    receipt_ciphertext TEXT,
                    receipt_note_ciphertext TEXT,
                    service_ciphertext TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    processed_at TEXT,
                    processed_by INTEGER
                );

                CREATE TABLE IF NOT EXISTS vpn_configs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL REFERENCES plans(id),
                    ciphertext TEXT NOT NULL,
                    fingerprint TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL DEFAULT 'available' CHECK(state IN ('available', 'reserved', 'delivered')),
                    order_id INTEGER UNIQUE REFERENCES orders(id),
                    created_at TEXT NOT NULL,
                    delivered_at TEXT
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS panel_jobs (
                    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
                    state TEXT NOT NULL CHECK(state IN ('in_progress', 'retry', 'ready')),
                    updated_at TEXT NOT NULL,
                    last_error_code TEXT
                );

                CREATE TABLE IF NOT EXISTS bale_link_codes (
                    code_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(user_id),
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bale_payment_intents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL REFERENCES orders(id),
                    payload_hash TEXT NOT NULL UNIQUE,
                    payload TEXT NOT NULL,
                    bale_user_id INTEGER NOT NULL,
                    expected_amount_irr INTEGER NOT NULL CHECK(expected_amount_irr > 0),
                    state TEXT NOT NULL CHECK(state IN ('pending', 'paid', 'late', 'suspicious', 'cancelled')),
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    telegram_charge_id TEXT UNIQUE,
                    provider_charge_id TEXT,
                    paid_at TEXT
                );

                CREATE TABLE IF NOT EXISTS reseller_commissions (
                    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
                    reseller_user_id INTEGER NOT NULL REFERENCES resellers(user_id),
                    buyer_user_id INTEGER NOT NULL REFERENCES users(user_id),
                    amount_toman INTEGER NOT NULL CHECK(amount_toman > 0),
                    status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available', 'reserved', 'paid')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reseller_payout_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reseller_user_id INTEGER NOT NULL REFERENCES resellers(user_id),
                    amount_toman INTEGER NOT NULL CHECK(amount_toman > 0),
                    iban_ciphertext TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected', 'paid')),
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    reviewed_by INTEGER
                );

                CREATE TABLE IF NOT EXISTS reseller_payout_commissions (
                    payout_request_id INTEGER NOT NULL REFERENCES reseller_payout_requests(id),
                    order_id INTEGER NOT NULL UNIQUE REFERENCES reseller_commissions(order_id),
                    PRIMARY KEY(payout_request_id, order_id)
                );

                CREATE TABLE IF NOT EXISTS support_tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(user_id),
                    status TEXT NOT NULL CHECK(status IN ('open', 'closed')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS support_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL REFERENCES support_tickets(id),
                    sender_id INTEGER NOT NULL,
                    body_ciphertext TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_orders_user_status ON orders(user_id, status);
                CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_configs_plan_state ON vpn_configs(plan_id, state);
                CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
                CREATE INDEX IF NOT EXISTS idx_tickets_user_status ON support_tickets(user_id, status, updated_at);
                CREATE INDEX IF NOT EXISTS idx_support_messages_ticket ON support_messages(ticket_id, id);
                CREATE INDEX IF NOT EXISTS idx_bale_intents_order_state ON bale_payment_intents(order_id, state);
                CREATE INDEX IF NOT EXISTS idx_reseller_applications_status ON reseller_applications(status, submitted_at);
                CREATE INDEX IF NOT EXISTS idx_reseller_commissions_balance ON reseller_commissions(reseller_user_id, status);
                CREATE INDEX IF NOT EXISTS idx_reseller_payouts_status ON reseller_payout_requests(status, created_at);
                """
            )
            await self._ensure_column(db, "plans", "provider_key", "TEXT NOT NULL DEFAULT 'inventory'")
            await self._ensure_column(db, "plans", "duration_days", "INTEGER NOT NULL DEFAULT 30")
            await self._ensure_column(db, "plans", "data_limit_gb", "INTEGER NOT NULL DEFAULT 0")
            await self._ensure_column(db, "plans", "pricing_mode", "TEXT NOT NULL DEFAULT 'fixed'")
            await self._ensure_column(db, "orders", "service_ciphertext", "TEXT")
            await self._ensure_column(db, "orders", "discount_toman", "INTEGER NOT NULL DEFAULT 0")
            await self._ensure_column(db, "orders", "coupon_id", "INTEGER REFERENCES coupons(id)")
            await self._ensure_column(db, "orders", "requested_gb", "INTEGER")
            await self._ensure_column(db, "users", "phone_ciphertext", "TEXT")
            await self._ensure_column(db, "users", "bale_user_id", "INTEGER")
            await self._ensure_column(db, "users", "referred_by_reseller_user_id", "INTEGER REFERENCES resellers(user_id)")
            await self._ensure_column(db, "orders", "payment_method", "TEXT NOT NULL DEFAULT 'manual'")
            await self._ensure_column(db, "orders", "reseller_discount_toman", "INTEGER NOT NULL DEFAULT 0")
            await self._ensure_column(db, "orders", "commission_reseller_user_id", "INTEGER REFERENCES resellers(user_id)")
            await self._ensure_column(db, "orders", "commission_percent", "INTEGER NOT NULL DEFAULT 0 CHECK(commission_percent BETWEEN 0 AND 90)")
            await self._ensure_column(db, "orders", "commission_toman", "INTEGER NOT NULL DEFAULT 0 CHECK(commission_toman >= 0)")
            await self._ensure_column(db, "resellers", "commission_percent", "INTEGER NOT NULL DEFAULT 0 CHECK(commission_percent BETWEEN 0 AND 90)")
            await self._ensure_column(db, "resellers", "referral_code", "TEXT")
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_bale_user ON users(bale_user_id)")
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_resellers_referral_code ON resellers(referral_code)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_users_referred_by ON users(referred_by_reseller_user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_orders_coupon_status ON orders(coupon_id, status)")
            missing_codes = await (await db.execute(
                "SELECT user_id FROM resellers WHERE active=1 AND referral_code IS NULL"
            )).fetchall()
            for reseller in missing_codes:
                for _ in range(10):
                    try:
                        code = secrets.token_hex(5).upper()
                        changed = await db.execute(
                            "UPDATE resellers SET referral_code=? WHERE user_id=? AND referral_code IS NULL",
                            (code, int(reseller[0])),
                        )
                        if changed.rowcount == 1:
                            break
                    except sqlite3.IntegrityError:
                        continue
            await db.commit()
        if self.path.exists():
            try:
                self.path.chmod(0o600)
            except OSError:
                # Windows ACLs control access on the target desktop; chmod is best effort.
                pass

    @staticmethod
    async def _ensure_column(db: aiosqlite.Connection, table: str, column: str, declaration: str) -> None:
        cursor = await db.execute(f"PRAGMA table_info({table})")
        columns = {str(row[1]) for row in await cursor.fetchall()}
        if column not in columns:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._write_lock:
            db = await aiosqlite.connect(self.path, timeout=30)
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("PRAGMA busy_timeout=30000")
            try:
                await db.execute("BEGIN IMMEDIATE")
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise
            finally:
                await db.close()

    @asynccontextmanager
    async def _reader(self) -> AsyncIterator[aiosqlite.Connection]:
        db = await aiosqlite.connect(self.path, timeout=30)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            await db.close()

    async def upsert_user(self, user_id: int, username: str | None) -> None:
        async with self._transaction() as db:
            await db.execute(
                """INSERT INTO users(user_id, username, created_at) VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET username=excluded.username""",
                (user_id, (username or "")[:64] or None, _stamp()),
            )

    async def attribute_referral(self, user_id: int, referral_code: str) -> str:
        normalized = referral_code.strip().upper()
        if not re.fullmatch(r"[A-F0-9]{10}", normalized):
            return "invalid_code"
        async with self._transaction() as db:
            user = await (await db.execute(
                "SELECT referred_by_reseller_user_id FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            if user is None:
                return "user_not_found"
            if user["referred_by_reseller_user_id"] is not None:
                return "already_attributed"
            reseller = await (await db.execute(
                "SELECT user_id FROM resellers WHERE referral_code=? AND active=1", (normalized,)
            )).fetchone()
            if reseller is None:
                return "invalid_code"
            reseller_id = int(reseller["user_id"])
            if reseller_id == user_id:
                return "self_referral"
            changed = await db.execute(
                "UPDATE users SET referred_by_reseller_user_id=? WHERE user_id=? AND referred_by_reseller_user_id IS NULL",
                (reseller_id, user_id),
            )
            if changed.rowcount != 1:
                return "already_attributed"
            await self._audit(db, user_id, "reseller.referral.attribute", "user", str(reseller_id))
            return "attributed"

    async def save_verified_phone(self, user_id: int, phone_ciphertext: str) -> None:
        async with self._transaction() as db:
            await db.execute(
                "UPDATE users SET phone_ciphertext=? WHERE user_id=?",
                (phone_ciphertext, user_id),
            )
            await self._audit(db, user_id, "user.phone.verify", "user", str(user_id))

    async def has_verified_phone(self, user_id: int) -> bool:
        async with self._reader() as db:
            row = await (await db.execute(
                "SELECT phone_ciphertext FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            return bool(row and row["phone_ciphertext"])

    async def bale_user_for_telegram_user(self, user_id: int) -> int | None:
        async with self._reader() as db:
            row = await (await db.execute(
                "SELECT bale_user_id FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            return int(row["bale_user_id"]) if row and row["bale_user_id"] is not None else None

    async def request_reseller(self, user_id: int) -> str:
        async with self._transaction() as db:
            user = await (await db.execute(
                "SELECT user_id FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            if user is None:
                return "user_not_found"
            reseller = await (await db.execute(
                "SELECT active FROM resellers WHERE user_id=?", (user_id,)
            )).fetchone()
            if reseller is not None and int(reseller["active"]):
                return "already_active"
            application = await (await db.execute(
                "SELECT status FROM reseller_applications WHERE user_id=?", (user_id,)
            )).fetchone()
            if application is not None and application["status"] == "pending":
                return "already_pending"
            now = _stamp()
            await db.execute(
                """INSERT INTO reseller_applications(user_id, status, submitted_at)
                   VALUES (?, 'pending', ?)
                   ON CONFLICT(user_id) DO UPDATE SET status='pending', submitted_at=excluded.submitted_at,
                       reviewed_at=NULL, reviewed_by=NULL""",
                (user_id, now),
            )
            await self._audit(db, user_id, "reseller.apply", "user", str(user_id))
            return "submitted"

    async def reseller_status(self, user_id: int) -> dict[str, Any]:
        async with self._reader() as db:
            row = await (await db.execute(
                """SELECT a.status AS application_status, r.active, r.discount_percent,
                          r.commission_percent, r.referral_code
                   FROM users u LEFT JOIN reseller_applications a ON a.user_id=u.user_id
                   LEFT JOIN resellers r ON r.user_id=u.user_id WHERE u.user_id=?""",
                (user_id,),
            )).fetchone()
            if row is None:
                return {"application_status": None, "active": False, "discount_percent": None, "plan_discounts": []}
            plan_discounts: list[dict[str, Any]] = []
            if bool(row["active"]):
                cursor = await db.execute(
                    """SELECT d.plan_id, d.discount_percent, p.name AS plan_name
                       FROM reseller_plan_discounts d JOIN plans p ON p.id=d.plan_id
                       WHERE d.user_id=? AND d.active=1 ORDER BY p.id""",
                    (user_id,),
                )
                plan_discounts = [dict(item) for item in await cursor.fetchall()]
            balances = await (await db.execute(
                """SELECT COALESCE(SUM(CASE WHEN status='available' THEN amount_toman ELSE 0 END), 0) AS available_toman,
                          COALESCE(SUM(CASE WHEN status='reserved' THEN amount_toman ELSE 0 END), 0) AS reserved_toman,
                          COALESCE(SUM(CASE WHEN status='paid' THEN amount_toman ELSE 0 END), 0) AS paid_toman
                   FROM reseller_commissions WHERE reseller_user_id=?""",
                (user_id,),
            )).fetchone()
            return {
                "application_status": row["application_status"],
                "active": bool(row["active"]),
                "discount_percent": int(row["discount_percent"]) if row["discount_percent"] is not None else None,
                "commission_percent": int(row["commission_percent"]) if row["commission_percent"] is not None else None,
                "referral_code": row["referral_code"],
                "plan_discounts": plan_discounts,
                "available_commission_toman": int(balances["available_toman"]),
                "reserved_commission_toman": int(balances["reserved_toman"]),
                "paid_commission_toman": int(balances["paid_toman"]),
            }

    async def reseller_applications(self, limit: int = 100) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT a.user_id, a.submitted_at, u.username
                   FROM reseller_applications a JOIN users u ON u.user_id=a.user_id
                   WHERE a.status='pending' ORDER BY a.submitted_at LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def active_resellers(self, limit: int = 200) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """WITH selected_resellers AS (
                       SELECT r.user_id, r.discount_percent, r.commission_percent, r.referral_code, r.created_at
                       FROM resellers r WHERE r.active=1 ORDER BY r.user_id LIMIT ?
                   ), commission_totals AS (
                       SELECT reseller_user_id,
                              SUM(CASE WHEN status='available' THEN amount_toman ELSE 0 END) AS available_toman,
                              SUM(CASE WHEN status='reserved' THEN amount_toman ELSE 0 END) AS reserved_toman,
                              SUM(CASE WHEN status='paid' THEN amount_toman ELSE 0 END) AS paid_toman
                       FROM reseller_commissions GROUP BY reseller_user_id
                   )
                   SELECT r.user_id, r.discount_percent, r.commission_percent, r.referral_code,
                          r.created_at, u.username,
                          COALESCE(t.available_toman, 0) AS available_commission_toman,
                          COALESCE(t.reserved_toman, 0) AS reserved_commission_toman,
                          COALESCE(t.paid_toman, 0) AS paid_commission_toman,
                          d.plan_id, d.discount_percent AS plan_discount_percent, p.name AS plan_name
                   FROM selected_resellers r JOIN users u ON u.user_id=r.user_id
                   LEFT JOIN commission_totals t ON t.reseller_user_id=r.user_id
                   LEFT JOIN reseller_plan_discounts d ON d.user_id=r.user_id AND d.active=1
                   LEFT JOIN plans p ON p.id=d.plan_id
                   ORDER BY r.user_id, d.plan_id""",
                (max(1, min(int(limit), 500)),),
            )
            grouped: dict[int, dict[str, Any]] = {}
            for row in await cursor.fetchall():
                user_id = int(row["user_id"])
                entry = grouped.setdefault(user_id, {
                    "user_id": user_id,
                    "username": row["username"],
                    "discount_percent": int(row["discount_percent"]),
                    "commission_percent": int(row["commission_percent"]),
                    "referral_code": row["referral_code"],
                    "created_at": row["created_at"],
                    "available_commission_toman": int(row["available_commission_toman"]),
                    "reserved_commission_toman": int(row["reserved_commission_toman"]),
                    "paid_commission_toman": int(row["paid_commission_toman"]),
                    "plan_discounts": [],
                })
                if row["plan_id"] is not None:
                    entry["plan_discounts"].append({
                        "plan_id": int(row["plan_id"]),
                        "plan_name": row["plan_name"],
                        "discount_percent": int(row["plan_discount_percent"]),
                    })
            return list(grouped.values())

    async def approve_reseller_application(
        self, user_id: int, admin_id: int, discount_percent: int
    ) -> bool:
        if not 1 <= discount_percent <= 90:
            raise ValueError("invalid_reseller_discount")
        async with self._transaction() as db:
            application = await (await db.execute(
                "SELECT status FROM reseller_applications WHERE user_id=?", (user_id,)
            )).fetchone()
            if application is None or application["status"] != "pending":
                return False
            now = _stamp()
            existing = await (await db.execute(
                "SELECT referral_code FROM resellers WHERE user_id=?", (user_id,)
            )).fetchone()
            code = str(existing["referral_code"]) if existing and existing["referral_code"] else None
            for _ in range(10):
                if code:
                    break
                candidate = secrets.token_hex(5).upper()
                collision = await (await db.execute(
                    "SELECT 1 FROM resellers WHERE referral_code=?", (candidate,)
                )).fetchone()
                if collision is None:
                    code = candidate
            if code is None:
                raise RuntimeError("could_not_generate_referral_code")
            await db.execute(
                """INSERT INTO resellers(user_id, discount_percent, active, created_by, created_at, updated_at, referral_code)
                   VALUES (?, ?, 1, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET discount_percent=excluded.discount_percent,
                       active=1, updated_at=excluded.updated_at, referral_code=COALESCE(resellers.referral_code, excluded.referral_code)""",
                (user_id, discount_percent, admin_id, now, now, code),
            )
            await db.execute(
                "UPDATE reseller_applications SET status='approved', reviewed_at=?, reviewed_by=? WHERE user_id=?",
                (now, admin_id, user_id),
            )
            await self._audit(db, admin_id, "reseller.approve", "user", str(user_id))
            return True

    async def reject_reseller_application(self, user_id: int, admin_id: int) -> bool:
        async with self._transaction() as db:
            changed = await db.execute(
                """UPDATE reseller_applications SET status='rejected', reviewed_at=?, reviewed_by=?
                   WHERE user_id=? AND status='pending'""",
                (_stamp(), admin_id, user_id),
            )
            if changed.rowcount != 1:
                return False
            await self._audit(db, admin_id, "reseller.reject", "user", str(user_id))
            return True

    async def set_reseller_plan_discount(
        self, user_id: int, plan_id: int, discount_percent: int, admin_id: int
    ) -> bool:
        if not 0 <= discount_percent <= 90:
            raise ValueError("invalid_reseller_discount")
        async with self._transaction() as db:
            reseller = await (await db.execute(
                "SELECT active FROM resellers WHERE user_id=?", (user_id,)
            )).fetchone()
            plan = await (await db.execute(
                "SELECT id FROM plans WHERE id=?", (plan_id,)
            )).fetchone()
            if reseller is None or not int(reseller["active"]) or plan is None:
                return False
            now = _stamp()
            if discount_percent == 0:
                await db.execute(
                    "UPDATE reseller_plan_discounts SET active=0, updated_by=?, updated_at=? WHERE user_id=? AND plan_id=?",
                    (admin_id, now, user_id, plan_id),
                )
                await self._audit(db, admin_id, "reseller.plan_discount_clear", "user", str(user_id))
                return True
            await db.execute(
                """INSERT INTO reseller_plan_discounts(user_id, plan_id, discount_percent, active, updated_by, updated_at)
                   VALUES (?, ?, ?, 1, ?, ?)
                   ON CONFLICT(user_id, plan_id) DO UPDATE SET discount_percent=excluded.discount_percent,
                       active=1, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
                (user_id, plan_id, discount_percent, admin_id, now),
            )
            await self._audit(db, admin_id, "reseller.plan_discount", "user", str(user_id))
            return True

    async def set_reseller_discount(self, user_id: int, discount_percent: int, admin_id: int) -> bool:
        if not 1 <= discount_percent <= 90:
            raise ValueError("invalid_reseller_discount")
        async with self._transaction() as db:
            changed = await db.execute(
                "UPDATE resellers SET discount_percent=?, updated_at=? WHERE user_id=? AND active=1",
                (discount_percent, _stamp(), user_id),
            )
            if changed.rowcount != 1:
                return False
            await self._audit(db, admin_id, "reseller.discount", "user", str(user_id))
            return True

    async def set_reseller_commission(self, user_id: int, commission_percent: int, admin_id: int) -> bool:
        if not 0 <= commission_percent <= 90:
            raise ValueError("invalid_reseller_commission")
        async with self._transaction() as db:
            changed = await db.execute(
                "UPDATE resellers SET commission_percent=?, updated_at=? WHERE user_id=? AND active=1",
                (commission_percent, _stamp(), user_id),
            )
            if changed.rowcount != 1:
                return False
            await self._audit(db, admin_id, "reseller.commission", "user", str(user_id))
            return True

    async def reseller_payout_balance(self, user_id: int) -> dict[str, int]:
        async with self._reader() as db:
            row = await (await db.execute(
                """SELECT COALESCE(SUM(CASE WHEN status='available' THEN amount_toman ELSE 0 END), 0) AS available_toman,
                          COALESCE(SUM(CASE WHEN status='reserved' THEN amount_toman ELSE 0 END), 0) AS reserved_toman,
                          COALESCE(SUM(CASE WHEN status='paid' THEN amount_toman ELSE 0 END), 0) AS paid_toman
                   FROM reseller_commissions WHERE reseller_user_id=?""",
                (user_id,),
            )).fetchone()
            return {
                "available_toman": int(row["available_toman"]),
                "reserved_toman": int(row["reserved_toman"]),
                "paid_toman": int(row["paid_toman"]),
            }

    async def request_reseller_payout(
        self, user_id: int, iban_ciphertext: str
    ) -> tuple[str, dict[str, Any] | None]:
        async with self._transaction() as db:
            reseller = await (await db.execute(
                "SELECT user_id FROM resellers WHERE user_id=?", (user_id,)
            )).fetchone()
            if reseller is None:
                return "not_active", None
            open_request = await (await db.execute(
                "SELECT id FROM reseller_payout_requests WHERE reseller_user_id=? AND status IN ('pending', 'approved') LIMIT 1",
                (user_id,),
            )).fetchone()
            if open_request is not None:
                return "request_exists", {"id": int(open_request["id"])}
            cursor = await db.execute(
                "SELECT order_id, amount_toman FROM reseller_commissions WHERE reseller_user_id=? AND status='available' ORDER BY created_at, order_id",
                (user_id,),
            )
            commissions = await cursor.fetchall()
            amount_toman = sum(int(row["amount_toman"]) for row in commissions)
            if amount_toman <= 0:
                return "no_balance", None
            now = _stamp()
            request_cursor = await db.execute(
                """INSERT INTO reseller_payout_requests(
                       reseller_user_id, amount_toman, iban_ciphertext, status, created_at
                   ) VALUES (?, ?, ?, 'pending', ?)""",
                (user_id, amount_toman, iban_ciphertext, now),
            )
            request_id = int(request_cursor.lastrowid)
            for commission in commissions:
                order_id = int(commission["order_id"])
                changed = await db.execute(
                    "UPDATE reseller_commissions SET status='reserved' WHERE order_id=? AND status='available'",
                    (order_id,),
                )
                if changed.rowcount != 1:
                    raise RuntimeError("reseller_commission_reservation_lost")
                await db.execute(
                    "INSERT INTO reseller_payout_commissions(payout_request_id, order_id) VALUES (?, ?)",
                    (request_id, order_id),
                )
            await self._audit(db, user_id, "reseller.payout.request", "payout", str(request_id))
            return "created", {"id": request_id, "amount_toman": amount_toman}

    async def reseller_payout_requests(
        self, *, user_id: int | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self._reader() as db:
            params: tuple[Any, ...]
            if user_id is None:
                query = """SELECT r.id, r.reseller_user_id, r.amount_toman, r.iban_ciphertext,
                                  r.status, r.created_at, r.reviewed_at, r.reviewed_by,
                                  u.username, s.referral_code
                           FROM reseller_payout_requests r JOIN users u ON u.user_id=r.reseller_user_id
                           JOIN resellers s ON s.user_id=r.reseller_user_id
                           ORDER BY CASE r.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                                    r.created_at DESC LIMIT ?"""
                params = (max(1, min(int(limit), 500)),)
            else:
                query = """SELECT id, amount_toman, status, created_at, reviewed_at
                           FROM reseller_payout_requests WHERE reseller_user_id=?
                           ORDER BY id DESC LIMIT ?"""
                params = (user_id, max(1, min(int(limit), 100)))
            cursor = await db.execute(query, params)
            return [dict(row) for row in await cursor.fetchall()]

    async def review_reseller_payout(
        self, request_id: int, admin_id: int, action: str
    ) -> bool:
        if action not in {"approve", "reject", "paid"}:
            raise ValueError("invalid_payout_action")
        async with self._transaction() as db:
            request = await (await db.execute(
                "SELECT reseller_user_id, status FROM reseller_payout_requests WHERE id=?",
                (request_id,),
            )).fetchone()
            if request is None:
                return False
            status = str(request["status"])
            now = _stamp()
            if action == "approve" and status == "pending":
                await db.execute(
                    "UPDATE reseller_payout_requests SET status='approved', reviewed_at=?, reviewed_by=? WHERE id=? AND status='pending'",
                    (now, admin_id, request_id),
                )
                event = "reseller.payout.approve"
            elif action == "reject" and status in {"pending", "approved"}:
                await db.execute(
                    "UPDATE reseller_payout_requests SET status='rejected', iban_ciphertext='', reviewed_at=?, reviewed_by=? WHERE id=? AND status=?",
                    (now, admin_id, request_id, status),
                )
                await db.execute(
                    """UPDATE reseller_commissions SET status='available'
                       WHERE order_id IN (SELECT order_id FROM reseller_payout_commissions WHERE payout_request_id=?)
                         AND status='reserved'""",
                    (request_id,),
                )
                event = "reseller.payout.reject"
            elif action == "paid" and status == "approved":
                await db.execute(
                    "UPDATE reseller_payout_requests SET status='paid', iban_ciphertext='', reviewed_at=?, reviewed_by=? WHERE id=? AND status='approved'",
                    (now, admin_id, request_id),
                )
                await db.execute(
                    """UPDATE reseller_commissions SET status='paid'
                       WHERE order_id IN (SELECT order_id FROM reseller_payout_commissions WHERE payout_request_id=?)
                         AND status='reserved'""",
                    (request_id,),
                )
                event = "reseller.payout.paid"
            else:
                return False
            await self._audit(db, admin_id, event, "payout", str(request_id))
            return True

    async def disable_reseller(self, user_id: int, admin_id: int) -> bool:
        async with self._transaction() as db:
            changed = await db.execute(
                "UPDATE resellers SET active=0, updated_at=? WHERE user_id=? AND active=1",
                (_stamp(), user_id),
            )
            if changed.rowcount != 1:
                return False
            await db.execute(
                "UPDATE reseller_plan_discounts SET active=0 WHERE user_id=?", (user_id,)
            )
            await self._audit(db, admin_id, "reseller.disable", "user", str(user_id))
            return True

    async def create_bale_link_code(self, user_id: int, code_hash: str, ttl_minutes: int = 10) -> str:
        async with self._transaction() as db:
            user = await (await db.execute(
                "SELECT bale_user_id FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            if user is None:
                return "user_not_found"
            if user["bale_user_id"] is not None:
                return "already_linked"
            await db.execute(
                "DELETE FROM bale_link_codes WHERE user_id=? AND consumed_at IS NULL", (user_id,)
            )
            await db.execute(
                "INSERT INTO bale_link_codes(code_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                (code_hash, user_id, _stamp(utc_now() + timedelta(minutes=max(1, min(ttl_minutes, 30)))), _stamp()),
            )
            return "created"

    async def consume_bale_link_code(self, code_hash: str, bale_user_id: int) -> tuple[str, int | None]:
        async with self._transaction() as db:
            code = await (await db.execute(
                "SELECT user_id FROM bale_link_codes WHERE code_hash=? AND consumed_at IS NULL AND expires_at>?",
                (code_hash, _stamp()),
            )).fetchone()
            if code is None:
                return "invalid", None
            user_id = int(code["user_id"])
            linked = await (await db.execute(
                "SELECT bale_user_id FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            if linked is None:
                return "invalid", None
            if linked["bale_user_id"] is not None:
                await db.execute(
                    "UPDATE bale_link_codes SET consumed_at=? WHERE code_hash=?",
                    (_stamp(), code_hash),
                )
                return "already_linked", user_id
            owner = await (await db.execute(
                "SELECT user_id FROM users WHERE bale_user_id=?", (bale_user_id,)
            )).fetchone()
            if owner is not None:
                return "bale_account_used", None
            await db.execute(
                "UPDATE users SET bale_user_id=? WHERE user_id=? AND bale_user_id IS NULL",
                (bale_user_id, user_id),
            )
            await db.execute(
                "UPDATE bale_link_codes SET consumed_at=? WHERE code_hash=?",
                (_stamp(), code_hash),
            )
            await self._audit(db, user_id, "bale.account.link", "user", str(user_id))
            return "linked", user_id

    async def create_bale_payment_intent(
        self, order_id: int, user_id: int, payload: str, payload_hash: str
    ) -> tuple[str, dict[str, Any] | None]:
        async with self._transaction() as db:
            order = await (await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.status, o.expires_at,
                          p.name AS plan_name
                   FROM orders o JOIN plans p ON p.id=o.plan_id WHERE o.id=? AND o.user_id=?""",
                (order_id, user_id),
            )).fetchone()
            if order is None:
                return "not_found", None
            if order["status"] != "awaiting_payment":
                return "not_waiting", None
            if str(order["expires_at"]) <= _stamp():
                await self._release_order(db, order_id, "expired", user_id)
                return "expired", None
            link = await (await db.execute(
                "SELECT bale_user_id FROM users WHERE user_id=?", (user_id,)
            )).fetchone()
            if link is None or link["bale_user_id"] is None:
                return "bale_unlinked", None
            amount_irr = int(order["amount_toman"]) * 10
            if amount_irr > 2_147_483_647:
                return "amount_too_large", None

            await db.execute(
                "UPDATE bale_payment_intents SET state='cancelled' WHERE order_id=? AND state='pending'",
                (order_id,),
            )
            try:
                await db.execute(
                    """INSERT INTO bale_payment_intents(order_id, payload_hash, payload, bale_user_id,
                              expected_amount_irr, state, created_at, expires_at)
                       VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)""",
                    (order_id, payload_hash, payload, int(link["bale_user_id"]), amount_irr, _stamp(), str(order["expires_at"])),
                )
            except sqlite3.IntegrityError:
                return "intent_conflict", None
            await db.execute(
                "UPDATE orders SET payment_method='bale' WHERE id=? AND status='awaiting_payment'",
                (order_id,),
            )
            return "created", {
                "order_id": order_id,
                "user_id": user_id,
                "bale_user_id": int(link["bale_user_id"]),
                "amount_toman": int(order["amount_toman"]),
                "amount_irr": amount_irr,
                "plan_name": str(order["plan_name"]),
                "payload": payload,
            }

    async def choose_manual_payment(self, order_id: int, user_id: int) -> bool:
        async with self._transaction() as db:
            row = await (await db.execute(
                "SELECT status FROM orders WHERE id=? AND user_id=?", (order_id, user_id)
            )).fetchone()
            if row is None or row["status"] != "awaiting_payment":
                return False
            await db.execute(
                "UPDATE bale_payment_intents SET state='cancelled' WHERE order_id=? AND state='pending'",
                (order_id,),
            )
            await db.execute(
                "UPDATE orders SET payment_method='manual' WHERE id=? AND status='awaiting_payment'",
                (order_id,),
            )
            return True

    async def validate_bale_pre_checkout(
        self, payload_hash: str, bale_user_id: int, currency: str, amount_irr: int
    ) -> bool:
        async with self._reader() as db:
            row = await (await db.execute(
                """SELECT i.bale_user_id, i.expected_amount_irr, i.state, i.expires_at,
                          o.status, o.expires_at AS order_expires_at
                   FROM bale_payment_intents i JOIN orders o ON o.id=i.order_id
                   WHERE i.payload_hash=?""",
                (payload_hash,),
            )).fetchone()
            now = _stamp()
            return bool(
                row
                and row["state"] == "pending"
                and row["status"] == "awaiting_payment"
                and str(row["expires_at"]) > now
                and str(row["order_expires_at"]) > now
                and int(row["bale_user_id"]) == bale_user_id
                and str(currency) == "IRR"
                and int(row["expected_amount_irr"]) == amount_irr
            )

    async def complete_bale_payment(
        self,
        payload_hash: str,
        bale_user_id: int,
        currency: str,
        amount_irr: int,
        telegram_charge_id: str,
        provider_charge_id: str | None,
    ) -> tuple[str, dict[str, Any] | None]:
        async with self._transaction() as db:
            row = await (await db.execute(
                """SELECT i.id AS intent_id, i.bale_user_id, i.expected_amount_irr,
                          i.state AS intent_state, i.expires_at AS intent_expires_at,
                          i.telegram_charge_id, o.id AS order_id, o.user_id, o.amount_toman,
                          o.status AS order_status, o.expires_at AS order_expires_at,
                          p.name AS plan_name
                   FROM bale_payment_intents i JOIN orders o ON o.id=i.order_id
                   JOIN plans p ON p.id=o.plan_id WHERE i.payload_hash=?""",
                (payload_hash,),
            )).fetchone()
            if row is None:
                return "not_found", None
            info = {
                "order_id": int(row["order_id"]),
                "user_id": int(row["user_id"]),
                "amount_toman": int(row["amount_toman"]),
                "plan_name": str(row["plan_name"]),
            }
            if row["intent_state"] == "paid":
                if row["telegram_charge_id"] == telegram_charge_id:
                    return "duplicate", info
                info["incoming_charge_id"] = telegram_charge_id[:128]
                await self._audit(db, int(row["user_id"]), "payment.bale.duplicate_charge", "order", str(row["order_id"]))
                return "suspicious", info
            if row["intent_state"] in {"late", "suspicious"}:
                return "already_processed", info
            duplicate_charge = await (await db.execute(
                "SELECT id FROM bale_payment_intents WHERE telegram_charge_id=? AND id<>?",
                (telegram_charge_id, int(row["intent_id"])),
            )).fetchone()
            if duplicate_charge is not None:
                await db.execute(
                    "UPDATE bale_payment_intents SET state='suspicious' WHERE id=?",
                    (int(row["intent_id"]),),
                )
                return "suspicious", info

            if row["intent_state"] == "cancelled":
                await db.execute(
                    """UPDATE bale_payment_intents SET state='suspicious', telegram_charge_id=?,
                              provider_charge_id=?, paid_at=? WHERE id=? AND state='cancelled'""",
                    (telegram_charge_id[:128], (provider_charge_id or "")[:128] or None,
                     _stamp(), int(row["intent_id"])),
                )
                await self._audit(db, int(row["user_id"]), "payment.bale.suspicious", "order", str(row["order_id"]))
                return "suspicious", info

            verified = (
                str(currency) == "IRR"
                and int(row["expected_amount_irr"]) == amount_irr
                and int(row["bale_user_id"]) == bale_user_id
            )
            if not verified:
                await db.execute(
                    """UPDATE bale_payment_intents SET state='suspicious', telegram_charge_id=?,
                              provider_charge_id=?, paid_at=? WHERE id=? AND state='pending'""",
                    (telegram_charge_id[:128], (provider_charge_id or "")[:128] or None,
                     _stamp(), int(row["intent_id"])),
                )
                await self._audit(db, int(row["user_id"]), "payment.bale.suspicious", "order", str(row["order_id"]))
                return "suspicious", info

            now = _stamp()
            if (
                row["order_status"] != "awaiting_payment"
                or str(row["order_expires_at"]) <= now
                or str(row["intent_expires_at"]) <= now
            ):
                await db.execute(
                    """UPDATE bale_payment_intents SET state='late', telegram_charge_id=?,
                              provider_charge_id=?, paid_at=? WHERE id=? AND state='pending'""",
                    (telegram_charge_id[:128], (provider_charge_id or "")[:128] or None,
                     now, int(row["intent_id"])),
                )
                if row["order_status"] == "awaiting_payment":
                    await self._release_order(db, int(row["order_id"]), "expired", int(row["user_id"]))
                await self._audit(db, int(row["user_id"]), "payment.bale.late", "order", str(row["order_id"]))
                return "late", info

            await db.execute(
                """UPDATE bale_payment_intents SET state='paid', telegram_charge_id=?,
                          provider_charge_id=?, paid_at=? WHERE id=? AND state='pending'""",
                (telegram_charge_id[:128], (provider_charge_id or "")[:128] or None,
                 now, int(row["intent_id"])),
            )
            await db.execute(
                """UPDATE orders SET status='pending_review', payment_method='bale'
                   WHERE id=? AND status='awaiting_payment'""",
                (int(row["order_id"]),),
            )
            await self._audit(db, int(row["user_id"]), "payment.bale.success", "order", str(row["order_id"]))
            return "paid", info

    async def add_plan(
        self,
        name: str,
        description: str,
        price_toman: int,
        actor_id: int,
        *,
        provider_key: str = "inventory",
        duration_days: int = 30,
        data_limit_gb: int = 0,
    ) -> int:
        async with self._transaction() as db:
            cursor = await db.execute(
                """INSERT INTO plans(name, description, price_toman, provider_key, duration_days,
                          data_limit_gb, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (name, description, price_toman, provider_key, duration_days, data_limit_gb, _stamp()),
            )
            plan_id = int(cursor.lastrowid)
            await self._audit(db, actor_id, "plan.create", "plan", str(plan_id))
            return plan_id

    async def add_volume_plan(
        self,
        name: str,
        description: str,
        actor_id: int,
        *,
        provider_key: str,
        duration_days: int,
        tiers: list[tuple[int, int]],
    ) -> int:
        normalized_tiers = normalize_tiers(tiers)
        if provider_key == "inventory" or not 1 <= duration_days <= 36500:
            raise ValueError("invalid_volume_plan")
        if not name.strip() or len(name.strip()) > 60 or len(description) > 350:
            raise ValueError("invalid_volume_plan")
        async with self._transaction() as db:
            cursor = await db.execute(
                """INSERT INTO plans(name, description, price_toman, provider_key,
                          duration_days, data_limit_gb, pricing_mode, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, 'per_gb', ?)""",
                (name.strip(), description.strip(), normalized_tiers[0][1], provider_key, duration_days, _stamp()),
            )
            plan_id = int(cursor.lastrowid)
            await db.executemany(
                "INSERT INTO pricing_tiers(plan_id, min_gb, rate_toman) VALUES (?, ?, ?)",
                [(plan_id, min_gb, rate_toman) for min_gb, rate_toman in normalized_tiers],
            )
            await self._audit(db, actor_id, "plan.volume.create", "plan", str(plan_id))
            return plan_id

    async def set_volume_plan_tiers(
        self, plan_id: int, tiers: list[tuple[int, int]], actor_id: int
    ) -> bool:
        normalized_tiers = normalize_tiers(tiers)
        async with self._transaction() as db:
            plan = await (await db.execute(
                "SELECT pricing_mode FROM plans WHERE id=?", (plan_id,)
            )).fetchone()
            if plan is None:
                raise LookupError("plan_not_found")
            if plan["pricing_mode"] != "per_gb":
                raise ValueError("not_volume_plan")
            await db.execute("DELETE FROM pricing_tiers WHERE plan_id=?", (plan_id,))
            await db.executemany(
                "INSERT INTO pricing_tiers(plan_id, min_gb, rate_toman) VALUES (?, ?, ?)",
                [(plan_id, min_gb, rate_toman) for min_gb, rate_toman in normalized_tiers],
            )
            await db.execute(
                "UPDATE plans SET price_toman=? WHERE id=?",
                (normalized_tiers[0][1], plan_id),
            )
            await self._audit(db, actor_id, "plan.volume.rates", "plan", str(plan_id))
            return True

    async def add_stock(
        self,
        plan_id: int,
        items: list[tuple[str, str]],
        actor_id: int,
    ) -> tuple[int, int]:
        added = duplicates = 0
        async with self._transaction() as db:
            row = await (await db.execute("SELECT id, provider_key FROM plans WHERE id=?", (plan_id,))).fetchone()
            if row is None:
                raise LookupError("plan_not_found")
            if row["provider_key"] != "inventory":
                raise ValueError("panel_backed_plan")
            for ciphertext, fingerprint in items:
                try:
                    await db.execute(
                        """INSERT INTO vpn_configs(plan_id, ciphertext, fingerprint, created_at)
                           VALUES (?, ?, ?, ?)""",
                        (plan_id, ciphertext, fingerprint, _stamp()),
                    )
                    added += 1
                except sqlite3.IntegrityError as exc:
                    if "fingerprint" in str(exc).lower() or "unique" in str(exc).lower():
                        duplicates += 1
                    else:
                        raise
            await self._audit(db, actor_id, "stock.add", "plan", str(plan_id))
        return added, duplicates

    async def list_plans(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        where = "" if include_inactive else "WHERE p.active=1"
        async with self._reader() as db:
            cursor = await db.execute(
                f"""SELECT p.id, p.name, p.description, p.price_toman, p.active,
                           p.provider_key, p.duration_days, p.data_limit_gb, p.pricing_mode,
                           SUM(CASE WHEN c.state='available' THEN 1 ELSE 0 END) AS stock
                    FROM plans p LEFT JOIN vpn_configs c ON c.plan_id=p.id
                    {where}
                    GROUP BY p.id ORDER BY p.id DESC"""
            )
            plans = [dict(row) for row in await cursor.fetchall()]
            for plan in plans:
                tier_cursor = await db.execute(
                    "SELECT min_gb, rate_toman FROM pricing_tiers WHERE plan_id=? ORDER BY min_gb",
                    (int(plan["id"]),),
                )
                plan["pricing_tiers"] = [dict(tier) for tier in await tier_cursor.fetchall()]
            return plans

    async def toggle_plan(self, plan_id: int, actor_id: int) -> bool:
        async with self._transaction() as db:
            row = await (await db.execute("SELECT active FROM plans WHERE id=?", (plan_id,))).fetchone()
            if row is None:
                raise LookupError("plan_not_found")
            new_value = 0 if int(row["active"]) else 1
            await db.execute("UPDATE plans SET active=? WHERE id=?", (new_value, plan_id))
            await self._audit(db, actor_id, "plan.toggle", "plan", str(plan_id))
            return bool(new_value)

    async def add_coupon(
        self,
        code: str,
        discount_percent: int,
        max_redemptions: int,
        valid_days: int | None,
        actor_id: int,
    ) -> int:
        normalized = code.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,32}", normalized):
            raise ValueError("invalid_coupon_code")
        if not 1 <= discount_percent <= 90:
            raise ValueError("invalid_coupon_percent")
        if max_redemptions < 0:
            raise ValueError("invalid_coupon_limit")
        if valid_days is not None and not 1 <= valid_days <= 3650:
            raise ValueError("invalid_coupon_days")
        now = utc_now()
        expires_at = _stamp(now + timedelta(days=valid_days)) if valid_days is not None else None
        async with self._transaction() as db:
            try:
                cursor = await db.execute(
                    """INSERT INTO coupons(code, discount_percent, max_redemptions, expires_at, created_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (normalized, discount_percent, max_redemptions, expires_at, actor_id, _stamp(now)),
                )
            except sqlite3.IntegrityError as exc:
                if "unique" in str(exc).lower():
                    raise ValueError("coupon_exists") from None
                raise
            coupon_id = int(cursor.lastrowid)
            await self._audit(db, actor_id, "coupon.create", "coupon", str(coupon_id))
            return coupon_id

    async def coupons_for_admin(self) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT c.id, c.code, c.discount_percent, c.max_redemptions, c.expires_at, c.active,
                          SUM(CASE WHEN o.status IN ('awaiting_payment','pending_review','paid') THEN 1 ELSE 0 END) AS reserved_uses,
                          SUM(CASE WHEN o.status='paid' THEN 1 ELSE 0 END) AS paid_uses
                   FROM coupons c LEFT JOIN orders o ON o.coupon_id=c.id
                   GROUP BY c.id ORDER BY c.id DESC LIMIT 100"""
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def disable_coupon(self, code: str, actor_id: int) -> bool:
        normalized = code.strip().upper()
        async with self._transaction() as db:
            row = await (await db.execute(
                "SELECT id, active FROM coupons WHERE code=?", (normalized,)
            )).fetchone()
            if row is None:
                return False
            if int(row["active"]):
                await db.execute("UPDATE coupons SET active=0 WHERE id=?", (int(row["id"]),))
                await self._audit(db, actor_id, "coupon.disable", "coupon", str(row["id"]))
            return True

    async def open_or_reply_ticket(self, user_id: int, body_ciphertext: str) -> tuple[int, bool]:
        async with self._transaction() as db:
            row = await (await db.execute(
                "SELECT id FROM support_tickets WHERE user_id=? AND status='open' ORDER BY updated_at DESC LIMIT 1",
                (user_id,),
            )).fetchone()
            created = row is None
            now = _stamp()
            if created:
                cursor = await db.execute(
                    "INSERT INTO support_tickets(user_id, status, created_at, updated_at) VALUES (?, 'open', ?, ?)",
                    (user_id, now, now),
                )
                ticket_id = int(cursor.lastrowid)
            else:
                ticket_id = int(row["id"])
            await db.execute(
                "INSERT INTO support_messages(ticket_id, sender_id, body_ciphertext, created_at) VALUES (?, ?, ?, ?)",
                (ticket_id, user_id, body_ciphertext, now),
            )
            await db.execute("UPDATE support_tickets SET updated_at=? WHERE id=?", (now, ticket_id))
            await self._audit(db, user_id, "support.message", "ticket", str(ticket_id))
            return ticket_id, created

    async def reply_to_ticket(self, ticket_id: int, user_id: int, body_ciphertext: str) -> bool:
        async with self._transaction() as db:
            ticket = await (await db.execute(
                "SELECT status FROM support_tickets WHERE id=? AND user_id=?", (ticket_id, user_id)
            )).fetchone()
            if ticket is None or ticket["status"] != "open":
                return False
            now = _stamp()
            await db.execute(
                "INSERT INTO support_messages(ticket_id, sender_id, body_ciphertext, created_at) VALUES (?, ?, ?, ?)",
                (ticket_id, user_id, body_ciphertext, now),
            )
            await db.execute("UPDATE support_tickets SET updated_at=? WHERE id=?", (now, ticket_id))
            await self._audit(db, user_id, "support.message", "ticket", str(ticket_id))
            return True

    async def reply_to_ticket_as_admin(
        self, ticket_id: int, admin_id: int, body_ciphertext: str
    ) -> dict[str, Any] | None:
        async with self._transaction() as db:
            ticket = await (await db.execute(
                "SELECT user_id, status FROM support_tickets WHERE id=?", (ticket_id,)
            )).fetchone()
            if ticket is None or ticket["status"] != "open":
                return None
            now = _stamp()
            await db.execute(
                "INSERT INTO support_messages(ticket_id, sender_id, body_ciphertext, created_at) VALUES (?, ?, ?, ?)",
                (ticket_id, admin_id, body_ciphertext, now),
            )
            await db.execute("UPDATE support_tickets SET updated_at=? WHERE id=?", (now, ticket_id))
            await self._audit(db, admin_id, "support.reply", "ticket", str(ticket_id))
            return {"id": ticket_id, "user_id": int(ticket["user_id"])}

    async def close_support_ticket(self, ticket_id: int, admin_id: int) -> dict[str, Any] | None:
        async with self._transaction() as db:
            ticket = await (await db.execute(
                "SELECT user_id, status FROM support_tickets WHERE id=?", (ticket_id,)
            )).fetchone()
            if ticket is None or ticket["status"] != "open":
                return None
            await db.execute(
                "UPDATE support_tickets SET status='closed', updated_at=? WHERE id=?",
                (_stamp(), ticket_id),
            )
            await self._audit(db, admin_id, "support.close", "ticket", str(ticket_id))
            return {"id": ticket_id, "user_id": int(ticket["user_id"])}

    async def open_support_tickets(self, limit: int = 30) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT t.id, t.user_id, t.created_at, t.updated_at, u.username,
                          (SELECT m.body_ciphertext FROM support_messages m WHERE m.ticket_id=t.id ORDER BY m.id DESC LIMIT 1) AS last_body_ciphertext,
                          (SELECT m.sender_id FROM support_messages m WHERE m.ticket_id=t.id ORDER BY m.id DESC LIMIT 1) AS last_sender_id,
                          (SELECT m.created_at FROM support_messages m WHERE m.ticket_id=t.id ORDER BY m.id DESC LIMIT 1) AS last_message_at
                   FROM support_tickets t JOIN users u ON u.user_id=t.user_id
                   WHERE t.status='open' ORDER BY t.updated_at LIMIT ?""",
                (limit,),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def my_support_tickets(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT t.id, t.status, t.created_at, t.updated_at,
                          (SELECT m.body_ciphertext FROM support_messages m WHERE m.ticket_id=t.id ORDER BY m.id DESC LIMIT 1) AS last_body_ciphertext
                   FROM support_tickets t WHERE t.user_id=? ORDER BY t.updated_at DESC LIMIT ?""",
                (user_id, limit),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def support_ticket_messages(
        self, ticket_id: int, *, user_id: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]] | None:
        limit = max(1, min(int(limit), 100))
        async with self._reader() as db:
            if user_id is None:
                ticket = await (await db.execute(
                    "SELECT id FROM support_tickets WHERE id=?", (ticket_id,)
                )).fetchone()
            else:
                ticket = await (await db.execute(
                    "SELECT id FROM support_tickets WHERE id=? AND user_id=?", (ticket_id, user_id)
                )).fetchone()
            if ticket is None:
                return None
            cursor = await db.execute(
                """SELECT sender_id, body_ciphertext, created_at FROM (
                       SELECT id, sender_id, body_ciphertext, created_at
                       FROM support_messages WHERE ticket_id=? ORDER BY id DESC LIMIT ?
                   ) ORDER BY id""",
                (ticket_id, limit),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def create_order(
        self,
        user_id: int,
        plan_id: int,
        ttl_minutes: int,
        coupon_code: str | None = None,
        requested_gb: int | None = None,
        expected_volume_rate_toman: int | None = None,
        require_verified_phone: bool = True,
    ) -> tuple[str, dict[str, Any] | None]:
        async with self._transaction() as db:
            user = await (await db.execute(
                "SELECT phone_ciphertext, referred_by_reseller_user_id FROM users WHERE user_id=?",
                (user_id,),
            )).fetchone()
            if user is None:
                return "user_not_found", None
            if require_verified_phone:
                if not user["phone_ciphertext"]:
                    return "phone_required", None
            open_row = await (await db.execute(
                """SELECT id, status, expires_at FROM orders
                   WHERE user_id=? AND status IN ('awaiting_payment','pending_review')
                   ORDER BY id DESC LIMIT 1""",
                (user_id,),
            )).fetchone()
            if open_row is not None:
                return "existing", dict(open_row)

            plan = await (await db.execute(
                "SELECT id, name, price_toman, provider_key, duration_days, data_limit_gb, pricing_mode FROM plans WHERE id=? AND active=1", (plan_id,)
            )).fetchone()
            if plan is None:
                return "plan_unavailable", None
            pricing_mode = str(plan["pricing_mode"])
            rate_per_gb: int | None = None
            if pricing_mode == "per_gb":
                if requested_gb is None:
                    return "volume_required", None
                if str(plan["provider_key"]) == "inventory":
                    return "plan_unavailable", None
                tier_rows = await (await db.execute(
                    "SELECT min_gb, rate_toman FROM pricing_tiers WHERE plan_id=? ORDER BY min_gb",
                    (plan_id,),
                )).fetchall()
                try:
                    rate_per_gb, original_amount = calculate_volume_price(
                        requested_gb, [(int(row["min_gb"]), int(row["rate_toman"])) for row in tier_rows]
                    )
                except ValueError:
                    return "invalid_volume", None
                if expected_volume_rate_toman is not None and rate_per_gb != expected_volume_rate_toman:
                    return "price_changed", None
            else:
                if requested_gb is not None or expected_volume_rate_toman is not None:
                    return "volume_not_applicable", None
                original_amount = int(plan["price_toman"])
            stock = None
            if str(plan["provider_key"]) == "inventory" and pricing_mode == "fixed":
                stock = await (await db.execute(
                    "SELECT id FROM vpn_configs WHERE plan_id=? AND state='available' ORDER BY id LIMIT 1",
                    (plan_id,),
                )).fetchone()
                if stock is None:
                    return "out_of_stock", None

            amount_toman = original_amount
            discount_toman = 0
            reseller_discount_toman = 0
            coupon_id: int | None = None
            normalized_coupon = coupon_code.strip().upper() if coupon_code else ""
            if normalized_coupon:
                if not re.fullmatch(r"[A-Z0-9_-]{3,32}", normalized_coupon):
                    return "invalid_coupon", None
                coupon = await (await db.execute(
                    "SELECT id, discount_percent, max_redemptions, expires_at, active FROM coupons WHERE code=?",
                    (normalized_coupon,),
                )).fetchone()
                if coupon is None or not int(coupon["active"]):
                    return "invalid_coupon", None
                now_stamp = _stamp()
                if coupon["expires_at"] and str(coupon["expires_at"]) <= now_stamp:
                    return "coupon_expired", None
                coupon_id = int(coupon["id"])
                user_uses = await (await db.execute(
                    """SELECT COUNT(*) FROM orders WHERE coupon_id=? AND user_id=?
                       AND status IN ('awaiting_payment','pending_review','paid')""",
                    (coupon_id, user_id),
                )).fetchone()
                if int(user_uses[0]) > 0:
                    return "coupon_used", None
                if int(coupon["max_redemptions"]) > 0:
                    total_uses = await (await db.execute(
                        """SELECT COUNT(*) FROM orders WHERE coupon_id=?
                           AND status IN ('awaiting_payment','pending_review','paid')""",
                        (coupon_id,),
                    )).fetchone()
                    if int(total_uses[0]) >= int(coupon["max_redemptions"]):
                        return "coupon_exhausted", None
                discount_toman = min(
                    max(0, original_amount - 1),
                    max(1, (original_amount * int(coupon["discount_percent"])) // 100),
                )
                if discount_toman <= 0:
                    return "coupon_not_applicable", None
                amount_toman = original_amount - discount_toman

            specific_discount = await (await db.execute(
                """SELECT discount_percent FROM reseller_plan_discounts
                   WHERE user_id=? AND plan_id=? AND active=1""",
                (user_id, plan_id),
            )).fetchone()
            if specific_discount is not None:
                reseller_percent = int(specific_discount["discount_percent"])
            else:
                reseller = await (await db.execute(
                    "SELECT discount_percent FROM resellers WHERE user_id=? AND active=1", (user_id,)
                )).fetchone()
                reseller_percent = int(reseller["discount_percent"]) if reseller else 0
            if reseller_percent:
                reseller_discount_toman = calculate_reseller_discount(amount_toman, reseller_percent)
                amount_toman -= reseller_discount_toman

            commission_reseller_user_id: int | None = None
            commission_percent = 0
            commission_toman = 0
            referred_by = user["referred_by_reseller_user_id"]
            if referred_by is not None and int(referred_by) != user_id:
                referral_reseller = await (await db.execute(
                    "SELECT commission_percent FROM resellers WHERE user_id=? AND active=1",
                    (int(referred_by),),
                )).fetchone()
                if referral_reseller is not None:
                    commission_reseller_user_id = int(referred_by)
                    commission_percent = int(referral_reseller["commission_percent"])
                    commission_toman = calculate_reseller_commission(amount_toman, commission_percent)

            now = utc_now()
            expires_at = now + timedelta(minutes=ttl_minutes)
            cursor = await db.execute(
                """INSERT INTO orders(user_id, plan_id, amount_toman, discount_toman, coupon_id,
                          requested_gb, reseller_discount_toman, commission_reseller_user_id,
                          commission_percent, commission_toman, status, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_payment', ?, ?)""",
                (user_id, plan_id, amount_toman, discount_toman, coupon_id, requested_gb,
                 reseller_discount_toman, commission_reseller_user_id, commission_percent,
                 commission_toman, _stamp(now), _stamp(expires_at)),
            )
            order_id = int(cursor.lastrowid)
            if stock is not None:
                reserved = await db.execute(
                    "UPDATE vpn_configs SET state='reserved', order_id=? WHERE id=? AND state='available'",
                    (order_id, int(stock["id"])),
                )
                if reserved.rowcount != 1:
                    raise RuntimeError("inventory reservation lost inside write transaction")
            return "created", {
                "id": order_id,
                "status": "awaiting_payment",
                "expires_at": _stamp(expires_at),
                "plan_name": str(plan["name"]),
                "amount_toman": amount_toman,
                "original_amount_toman": original_amount,
                "discount_toman": discount_toman,
                "reseller_discount_toman": reseller_discount_toman,
                "reseller_discount_percent": reseller_percent,
                "coupon_code": normalized_coupon or None,
                "provider_key": str(plan["provider_key"]),
                "pricing_mode": pricing_mode,
                "duration_days": int(plan["duration_days"]),
                "data_limit_gb": int(requested_gb if requested_gb is not None else plan["data_limit_gb"]),
                "requested_gb": requested_gb,
                "price_per_gb_toman": rate_per_gb,
            }

    async def submit_receipt(
        self,
        order_id: int,
        user_id: int,
        receipt_kind: str,
        receipt_ciphertext: str,
        receipt_note_ciphertext: str | None = None,
    ) -> str:
        async with self._transaction() as db:
            order = await (await db.execute(
                "SELECT status, expires_at, payment_method FROM orders WHERE id=? AND user_id=?",
                (order_id, user_id),
            )).fetchone()
            if order is None:
                return "not_found"
            if order["payment_method"] == "bale":
                return "payment_method_bale"
            if order["status"] != "awaiting_payment":
                return "not_waiting"
            if str(order["expires_at"]) <= _stamp():
                await self._release_order(db, order_id, "expired", user_id)
                return "expired"
            await db.execute(
                """UPDATE orders SET status='pending_review', receipt_kind=?, receipt_ciphertext=?,
                          receipt_note_ciphertext=?
                   WHERE id=? AND user_id=? AND status='awaiting_payment'""",
                (receipt_kind, receipt_ciphertext, receipt_note_ciphertext, order_id, user_id),
            )
            return "submitted"

    async def awaiting_order(self, user_id: int) -> dict[str, Any] | None:
        async with self._reader() as db:
            row = await (await db.execute(
                """SELECT id, status, expires_at FROM orders
                   WHERE user_id=? AND status='awaiting_payment' ORDER BY id DESC LIMIT 1""",
                (user_id,),
            )).fetchone()
            return _dict(row)

    async def cancel_order(self, order_id: int, user_id: int) -> bool:
        async with self._transaction() as db:
            row = await (await db.execute(
                "SELECT status FROM orders WHERE id=? AND user_id=?", (order_id, user_id)
            )).fetchone()
            if row is None or row["status"] != "awaiting_payment":
                return False
            await self._release_order(db, order_id, "cancelled", user_id)
            await db.execute(
                "UPDATE bale_payment_intents SET state='cancelled' WHERE order_id=? AND state='pending'",
                (order_id,),
            )
            return True

    async def pending_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.discount_toman, o.reseller_discount_toman,
                          o.payment_method, o.created_at,
                          p.name AS plan_name, p.provider_key, o.requested_gb,
                          CASE WHEN o.requested_gb IS NOT NULL
                               THEN (o.amount_toman + o.discount_toman + o.reseller_discount_toman) / o.requested_gb
                               ELSE NULL END AS price_per_gb_toman,
                          u.username
                   FROM orders o JOIN plans p ON p.id=o.plan_id JOIN users u ON u.user_id=o.user_id
                   WHERE o.status='pending_review' ORDER BY o.created_at LIMIT ?""",
                (limit,),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def order_for_admin(self, order_id: int) -> dict[str, Any] | None:
        async with self._reader() as db:
            row = await (await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.status, o.created_at,
                          o.receipt_kind, o.receipt_ciphertext, o.receipt_note_ciphertext,
                          o.discount_toman, o.reseller_discount_toman, o.requested_gb,
                          o.payment_method, cp.code AS coupon_code,
                          p.name AS plan_name, p.provider_key, p.duration_days, p.pricing_mode,
                          p.data_limit_gb, u.username,
                          CASE WHEN o.requested_gb IS NOT NULL
                               THEN (o.amount_toman + o.discount_toman + o.reseller_discount_toman) / o.requested_gb
                               ELSE NULL END AS price_per_gb_toman,
                          bi.state AS bale_payment_state,
                          bi.telegram_charge_id AS bale_telegram_charge_id,
                          bi.provider_charge_id AS bale_provider_charge_id,
                          bi.paid_at AS bale_paid_at
                   FROM orders o JOIN plans p ON p.id=o.plan_id JOIN users u ON u.user_id=o.user_id
                   LEFT JOIN coupons cp ON cp.id=o.coupon_id
                   LEFT JOIN bale_payment_intents bi ON bi.id=(
                       SELECT MAX(bi2.id) FROM bale_payment_intents bi2 WHERE bi2.order_id=o.id
                   )
                   WHERE o.id=?""",
                (order_id,),
            )).fetchone()
            return _dict(row)

    async def approve_order(self, order_id: int, admin_id: int) -> dict[str, Any] | None:
        async with self._transaction() as db:
            row = await (await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.commission_reseller_user_id,
                          o.commission_toman, o.status, p.name AS plan_name,
                          p.provider_key, p.duration_days, p.data_limit_gb,
                          c.id AS config_id, c.ciphertext
                   FROM orders o JOIN plans p ON p.id=o.plan_id
                   JOIN vpn_configs c ON c.order_id=o.id AND c.state='reserved'
                   WHERE o.id=? AND p.provider_key='inventory'""",
                (order_id,),
            )).fetchone()
            if row is None or row["status"] != "pending_review":
                return None
            changed = await db.execute(
                """UPDATE orders SET status='paid', processed_at=?, processed_by=?,
                          service_ciphertext=?,
                          receipt_ciphertext=NULL, receipt_note_ciphertext=NULL, receipt_kind=NULL
                   WHERE id=? AND status='pending_review'""",
                (_stamp(), admin_id, str(row["ciphertext"]), order_id),
            )
            if changed.rowcount != 1:
                return None
            await db.execute(
                "UPDATE vpn_configs SET state='delivered', delivered_at=? WHERE id=? AND state='reserved'",
                (_stamp(), int(row["config_id"])),
            )
            await self._record_reseller_commission(
                db, order_id, int(row["user_id"]), row["commission_reseller_user_id"],
                int(row["commission_toman"]), admin_id,
            )
            await self._audit(db, admin_id, "order.approve", "order", str(order_id))
            return dict(row)

    async def reject_order(self, order_id: int, admin_id: int) -> dict[str, Any] | None:
        async with self._transaction() as db:
            row = await (await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.status, o.payment_method,
                          p.name AS plan_name, p.provider_key
                   FROM orders o JOIN plans p ON p.id=o.plan_id WHERE o.id=?""",
                (order_id,),
            )).fetchone()
            if row is None or row["status"] != "pending_review":
                return None
            # Bale payments have already moved real money. Until a refund API and
            # reconciled refund state exist, a finance rejection must not release stock.
            if row["payment_method"] == "bale":
                return None
            job = await (await db.execute(
                "SELECT state FROM panel_jobs WHERE order_id=?", (order_id,)
            )).fetchone()
            if job is not None and job["state"] == "in_progress":
                return None
            await db.execute(
                """UPDATE orders SET status='rejected', processed_at=?, processed_by=?,
                          receipt_ciphertext=NULL, receipt_note_ciphertext=NULL, receipt_kind=NULL
                   WHERE id=? AND status='pending_review'""",
                (_stamp(), admin_id, order_id),
            )
            await db.execute(
                "UPDATE vpn_configs SET state='available', order_id=NULL WHERE order_id=? AND state='reserved'",
                (order_id,),
            )
            await self._audit(db, admin_id, "order.reject", "order", str(order_id))
            return dict(row)

    async def claim_panel_order(self, order_id: int, admin_id: int) -> dict[str, Any] | None:
        """Claim/reclaim a paid-review panel job using a stable per-order identity."""
        async with self._transaction() as db:
            row = await (await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.status, p.name AS plan_name,
                          p.provider_key, p.duration_days,
                          CASE WHEN o.requested_gb IS NOT NULL THEN o.requested_gb ELSE p.data_limit_gb END AS data_limit_gb,
                          o.requested_gb
                   FROM orders o JOIN plans p ON p.id=o.plan_id WHERE o.id=?""",
                (order_id,),
            )).fetchone()
            if row is None or row["status"] != "pending_review" or row["provider_key"] == "inventory":
                return None
            now = utc_now()
            job = await (await db.execute(
                "SELECT state, updated_at FROM panel_jobs WHERE order_id=?", (order_id,)
            )).fetchone()
            if job is not None:
                stale_before = _stamp(now - timedelta(minutes=5))
                if job["state"] == "ready" or (
                    job["state"] == "in_progress" and str(job["updated_at"]) > stale_before
                ):
                    return None
                await db.execute(
                    "UPDATE panel_jobs SET state='in_progress', updated_at=?, last_error_code=NULL WHERE order_id=?",
                    (_stamp(now), order_id),
                )
            else:
                await db.execute(
                    "INSERT INTO panel_jobs(order_id, state, updated_at) VALUES (?, 'in_progress', ?)",
                    (order_id, _stamp(now)),
                )
            await self._audit(db, admin_id, "panel.provision.claim", "order", str(order_id))
            result = dict(row)
            result["panel_username"] = f"u{int(row['user_id'])}_o{int(order_id)}"
            return result

    async def fail_panel_order(self, order_id: int, error_code: str) -> None:
        safe_code = "".join(ch for ch in error_code.lower() if ch.isalnum() or ch in "_.-")[:48] or "provider_error"
        async with self._transaction() as db:
            await db.execute(
                """UPDATE panel_jobs SET state='retry', updated_at=?, last_error_code=?
                   WHERE order_id=? AND state='in_progress'""",
                (_stamp(), safe_code, order_id),
            )

    async def complete_panel_order(
        self,
        order_id: int,
        admin_id: int,
        service_ciphertext: str,
    ) -> dict[str, Any] | None:
        async with self._transaction() as db:
            job = await (await db.execute(
                "SELECT state FROM panel_jobs WHERE order_id=?", (order_id,)
            )).fetchone()
            if job is None or job["state"] != "in_progress":
                return None
            row = await (await db.execute(
                """SELECT o.id, o.user_id, o.amount_toman, o.commission_reseller_user_id,
                          o.commission_toman, o.status, p.name AS plan_name, p.provider_key
                   FROM orders o JOIN plans p ON p.id=o.plan_id WHERE o.id=?""",
                (order_id,),
            )).fetchone()
            if row is None or row["status"] != "pending_review":
                return None
            changed = await db.execute(
                """UPDATE orders SET status='paid', processed_at=?, processed_by=?,
                          service_ciphertext=?, receipt_ciphertext=NULL,
                          receipt_note_ciphertext=NULL, receipt_kind=NULL
                   WHERE id=? AND status='pending_review'""",
                (_stamp(), admin_id, service_ciphertext, order_id),
            )
            if changed.rowcount != 1:
                return None
            await db.execute(
                "UPDATE panel_jobs SET state='ready', updated_at=?, last_error_code=NULL WHERE order_id=?",
                (_stamp(), order_id),
            )
            await self._record_reseller_commission(
                db, order_id, int(row["user_id"]), row["commission_reseller_user_id"],
                int(row["commission_toman"]), admin_id,
            )
            await self._audit(db, admin_id, "panel.provision.complete", "order", str(order_id))
            return dict(row)

    async def my_services(self, user_id: int) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT o.id AS order_id, o.created_at, o.amount_toman,
                          p.name AS plan_name, p.provider_key, o.service_ciphertext AS ciphertext
                   FROM orders o JOIN plans p ON p.id=o.plan_id
                   WHERE o.user_id=? AND o.status='paid' AND o.service_ciphertext IS NOT NULL
                   ORDER BY o.id DESC LIMIT 30""",
                (user_id,),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def my_orders(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        async with self._reader() as db:
            cursor = await db.execute(
                """SELECT o.id, o.status, o.amount_toman, o.discount_toman,
                          o.reseller_discount_toman, o.requested_gb,
                          o.payment_method, o.created_at, o.expires_at, p.name AS plan_name
                   FROM orders o JOIN plans p ON p.id=o.plan_id
                   WHERE o.user_id=? ORDER BY o.id DESC LIMIT ?""",
                (user_id, max(1, min(int(limit), 100))),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def expire_unpaid_orders(self) -> int:
        expired_count = 0
        async with self._transaction() as db:
            cursor = await db.execute(
                "SELECT id, user_id FROM orders WHERE status='awaiting_payment' AND expires_at<=?",
                (_stamp(),),
            )
            expired = await cursor.fetchall()
            for row in expired:
                await self._release_order(db, int(row["id"]), "expired", int(row["user_id"]))
                await db.execute(
                    "UPDATE bale_payment_intents SET state='cancelled' WHERE order_id=? AND state='pending'",
                    (int(row["id"]),),
                )
                expired_count += 1
        return expired_count

    async def stats(self) -> dict[str, int]:
        async with self._reader() as db:
            row = await (await db.execute(
                """SELECT
                    (SELECT COUNT(*) FROM users) AS users,
                    (SELECT COUNT(*) FROM orders WHERE status='paid') AS paid_orders,
                    (SELECT COALESCE(SUM(amount_toman), 0) FROM orders WHERE status='paid') AS revenue,
                    (SELECT COUNT(*) FROM orders WHERE status='pending_review') AS pending,
                    (SELECT COUNT(*) FROM vpn_configs WHERE state='available') AS stock"""
            )).fetchone()
            return dict(row) if row else {"users": 0, "paid_orders": 0, "revenue": 0, "pending": 0, "stock": 0}

    async def _record_reseller_commission(
        self,
        db: aiosqlite.Connection,
        order_id: int,
        buyer_user_id: int,
        reseller_user_id: int | None,
        amount_toman: int,
        admin_id: int,
    ) -> None:
        if reseller_user_id is None or amount_toman <= 0:
            return
        inserted = await db.execute(
            """INSERT OR IGNORE INTO reseller_commissions(
                   order_id, reseller_user_id, buyer_user_id, amount_toman, status, created_at
               ) VALUES (?, ?, ?, ?, 'available', ?)""",
            (order_id, int(reseller_user_id), buyer_user_id, amount_toman, _stamp()),
        )
        if inserted.rowcount == 1:
            await self._audit(db, admin_id, "reseller.commission.accrue", "order", str(order_id))

    async def _release_order(
        self,
        db: aiosqlite.Connection,
        order_id: int,
        status: str,
        actor_id: int,
    ) -> None:
        await db.execute(
            "UPDATE orders SET status=?, processed_at=? WHERE id=?",
            (status, _stamp(), order_id),
        )
        await db.execute(
            "UPDATE vpn_configs SET state='available', order_id=NULL WHERE order_id=? AND state='reserved'",
            (order_id,),
        )
        if status in {"cancelled", "expired"}:
            await self._audit(db, actor_id, f"order.{status}", "order", str(order_id))

    @staticmethod
    async def _audit(
        db: aiosqlite.Connection,
        actor_id: int,
        action: str,
        target_type: str,
        target_id: str,
    ) -> None:
        await db.execute(
            "INSERT INTO audit_log(actor_id, action, target_type, target_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (actor_id, action, target_type, target_id, _stamp()),
        )

