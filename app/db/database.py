import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import settings


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, expected_hex = stored.split("$", 1)
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1)
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def _get_conn() -> sqlite3.Connection:
    return sqlite3.connect(settings.DB_PATH, timeout=10.0)


def init_db() -> None:
    conn = _get_conn()
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS studio_runs (
                run_id TEXT PRIMARY KEY,
                product_name TEXT NOT NULL,
                platform TEXT NOT NULL,
                result_json TEXT NOT NULL,
                owner_username TEXT DEFAULT 'admin',
                created_at TEXT NOT NULL
            )
            """
        )
        cols = [r[1] for r in conn.execute("PRAGMA table_info(studio_runs)").fetchall()]
        if "owner_username" not in cols:
            conn.execute("ALTER TABLE studio_runs ADD COLUMN owner_username TEXT DEFAULT 'admin'")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS studio_users (
                username TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'USER',
                credits INTEGER NOT NULL DEFAULT 20,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                change_amount INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                reason TEXT NOT NULL,
                ref_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ifdian_orders (
                out_trade_no TEXT PRIMARY KEY,
                plan_id TEXT,
                total_amount TEXT NOT NULL,
                credits_amount INTEGER NOT NULL,
                remark TEXT,
                status TEXT NOT NULL DEFAULT 'UNCLAIMED',
                claimed_by TEXT,
                raw_json TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS redeem_codes (
                code TEXT PRIMARY KEY,
                credits INTEGER NOT NULL,
                used_by TEXT,
                used_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )

        # 同步管理员账号（密码与 .env 保持同步）
        now = datetime.now(timezone.utc).isoformat()
        admin_row = conn.execute("SELECT username FROM studio_users WHERE username = ?", (settings.STUDIO_USER,)).fetchone()
        admin_hash = hash_password(settings.STUDIO_PASSWORD)
        if not admin_row:
            conn.execute(
                "INSERT INTO studio_users (username, password_hash, role, credits, created_at) VALUES (?, ?, 'ADMIN', 999999, ?)",
                (settings.STUDIO_USER, admin_hash, now),
            )
        else:
            conn.execute(
                "UPDATE studio_users SET password_hash = ?, role = 'ADMIN' WHERE username = ?",
                (admin_hash, settings.STUDIO_USER),
            )
    conn.close()


def create_user(username: str, password: str) -> tuple[bool, str]:
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT 1 FROM studio_users WHERE username = ?", (username,)).fetchone()
        if exists:
            conn.rollback()
            return False, "该用户名已被注册"
        free_credits = settings.NEW_USER_FREE_CREDITS
        conn.execute(
            "INSERT INTO studio_users (username, password_hash, role, credits, created_at) VALUES (?, ?, 'USER', ?, ?)",
            (username, hash_password(password), free_credits, now),
        )
        conn.execute(
            "INSERT INTO credit_ledger (username, change_amount, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (username, free_credits, free_credits, "新用户注册赠送体验积分", "SIGNUP", now),
        )
        conn.commit()
        return True, "注册成功"
    finally:
        conn.close()


def authenticate_user(username: str, password: str) -> dict | None:
    conn = _get_conn()
    row = conn.execute(
        "SELECT username, password_hash, role, credits FROM studio_users WHERE username = ?",
        (username,),
    ).fetchone()
    conn.close()
    if not row or not verify_password(password, row[1]):
        return None
    return {"username": row[0], "role": row[2], "credits": row[3]}


def get_user_info(username: str) -> dict | None:
    conn = _get_conn()
    row = conn.execute("SELECT username, role, credits FROM studio_users WHERE username = ?", (username,)).fetchone()
    conn.close()
    if not row:
        return None
    return {"username": row[0], "role": row[1], "credits": row[2]}


def atomic_deduct_credits(username: str, cost: int, reason: str, ref_id: str) -> tuple[bool, int]:
    """原子扣费：严格防范并发请求导致余额扣成负数"""
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE studio_users SET credits = credits - ? WHERE username = ? AND credits >= ?",
            (cost, username, cost),
        )
        if cur.rowcount == 0:
            row = conn.execute("SELECT credits FROM studio_users WHERE username = ?", (username,)).fetchone()
            conn.rollback()
            return False, (row[0] if row else 0)
        new_bal = conn.execute("SELECT credits FROM studio_users WHERE username = ?", (username,)).fetchone()[0]
        conn.execute(
            "INSERT INTO credit_ledger (username, change_amount, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (username, -cost, new_bal, reason, ref_id, now),
        )
        conn.commit()
        return True, new_bal
    finally:
        conn.close()


def add_credits(username: str, amount: int, reason: str, ref_id: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE studio_users SET credits = credits + ? WHERE username = ?", (amount, username))
        new_bal = conn.execute("SELECT credits FROM studio_users WHERE username = ?", (username,)).fetchone()[0]
        conn.execute(
            "INSERT INTO credit_ledger (username, change_amount, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (username, amount, new_bal, reason, ref_id, now),
        )
        conn.commit()
        return new_bal
    finally:
        conn.close()


def get_credit_ledger(username: str, limit: int = 20) -> list[dict]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT change_amount, balance_after, reason, ref_id, created_at FROM credit_ledger WHERE username = ? ORDER BY id DESC LIMIT ?",
        (username, limit),
    ).fetchall()
    conn.close()
    return [
        {"change": r[0], "balance": r[1], "reason": r[2], "ref_id": r[3], "created_at": r[4]}
        for r in rows
    ]


def generate_redeem_codes(credits: int, count: int) -> list[str]:
    now = datetime.now(timezone.utc).isoformat()
    codes = [f"ST-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}" for _ in range(count)]
    conn = _get_conn()
    with conn:
        for c in codes:
            conn.execute("INSERT INTO redeem_codes (code, credits, created_at) VALUES (?, ?, ?)", (c, credits, now))
    conn.close()
    return codes


def redeem_code_for_user(code: str, username: str) -> tuple[bool, str, int]:
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT credits, used_by FROM redeem_codes WHERE code = ?", (code.strip().upper(),)).fetchone()
        if not row:
            conn.rollback()
            return False, "兑换码不存在，请核对是否输入错误", 0
        if row[1] is not None:
            conn.rollback()
            return False, "该兑换码已被使用过", 0
        credits_amt = row[0]
        cur = conn.execute("UPDATE redeem_codes SET used_by = ?, used_at = ? WHERE code = ? AND used_by IS NULL", (username, now, code.strip().upper()))
        if cur.rowcount == 0:
            conn.rollback()
            return False, "兑换码已被并发核销", 0
        conn.execute("UPDATE studio_users SET credits = credits + ? WHERE username = ?", (credits_amt, username))
        new_bal = conn.execute("SELECT credits FROM studio_users WHERE username = ?", (username,)).fetchone()[0]
        conn.execute(
            "INSERT INTO credit_ledger (username, change_amount, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (username, credits_amt, new_bal, "卡密兑换充值", code.strip().upper(), now),
        )
        conn.commit()
        return True, f"兑换成功！已到账 {credits_amt} 积分", new_bal
    finally:
        conn.close()


def save_run(run_id: str, product_name: str, platform: str, payload: dict, owner_username: str = "admin") -> None:
    conn = _get_conn()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO studio_runs (run_id, product_name, platform, result_json, owner_username, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, product_name, platform, json.dumps(payload, ensure_ascii=False), owner_username, datetime.now(timezone.utc).isoformat()),
        )
    conn.close()


def list_runs(username: str, role: str, limit: int = 15) -> list[dict]:
    if not Path(settings.DB_PATH).exists():
        return []
    conn = _get_conn()
    if role == "ADMIN":
        rows = conn.execute(
            "SELECT run_id, product_name, platform, created_at, owner_username FROM studio_runs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT run_id, product_name, platform, created_at, owner_username FROM studio_runs WHERE owner_username = ? ORDER BY created_at DESC LIMIT ?",
            (username, limit),
        ).fetchall()
    conn.close()
    return [{"run_id": r[0], "product_name": r[1], "platform": r[2], "created_at": r[3], "owner": r[4]} for r in rows]


def get_run(run_id: str, username: str, role: str) -> dict | None:
    if not Path(settings.DB_PATH).exists():
        return None
    conn = _get_conn()
    row = conn.execute("SELECT result_json, owner_username FROM studio_runs WHERE run_id = ?", (run_id,)).fetchone()
    conn.close()
    if not row:
        return None
    if role != "ADMIN" and row[1] != username:
        return None
    return json.loads(row[0])
