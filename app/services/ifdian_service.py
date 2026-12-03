import hashlib
import json
import time
from datetime import datetime, timezone
import httpx

from app.core.config import settings
from app.db.database import _get_conn


def calc_credits_from_amount(total_amount_str: str) -> int:
    """金额映射积分档位：>=29元送400，>=9.9元送100，其余按 1元=10积分"""
    try:
        amt = float(total_amount_str)
    except Exception:
        amt = 0.0
    if amt >= 29.0:
        return 400
    if amt >= 9.0:
        return 100
    return max(int(amt * 10), 10) if amt > 0 else 0


def _build_ifdian_sign(user_id: str, token: str, params_json: str, ts: int) -> str:
    raw = f"{token}params{params_json}ts{ts}user_id{user_id}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def verify_order_via_ifdian_api(out_trade_no: str) -> dict | None:
    """使用 user_id + token 主动请求爱发电官方查单接口二次验真，彻底杜绝伪造 Webhook"""
    if not (settings.IFDIAN_USER_ID and settings.IFDIAN_TOKEN):
        return None
    params_json = json.dumps({"out_trade_no": out_trade_no}, separators=(",", ":"))
    ts = int(time.time())
    sign = _build_ifdian_sign(settings.IFDIAN_USER_ID, settings.IFDIAN_TOKEN, params_json, ts)
    try:
        resp = httpx.post(
            settings.IFDIAN_QUERY_ORDER_URL,
            json={"user_id": settings.IFDIAN_USER_ID, "params": params_json, "ts": ts, "sign": sign},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("ec") != 200:
            return None
        order_list = data.get("data", {}).get("list", [])
        for o in order_list:
            if o.get("out_trade_no") == out_trade_no and int(o.get("status", 2)) == 2:
                return o
    except Exception as exc:
        print(f"[IFDIAN_QUERY_WARN] 主动查单失败: {exc}")
    return None


def ingest_ifdian_webhook_order(order_obj: dict) -> tuple[bool, str]:
    """处理爱发电 Webhook 订单通知：支持自动按 remark 匹配用户名秒到账，或暂存等待用户凭单号核销"""
    out_trade_no = str(order_obj.get("out_trade_no", "")).strip()
    if not out_trade_no:
        return False, "缺少订单号"

    # 放行爱发电后台“发送测试”内置测试单号
    if out_trade_no == "202106232138371083454010626":
        return True, "测试 Webhook 连通成功"

    # 若配置了 IFDIAN_TOKEN，强制二次主动验真防伪造
    if settings.IFDIAN_TOKEN:
        verified = verify_order_via_ifdian_api(out_trade_no)
        if not verified:
            return False, "官方主动查单未核实到该已付款订单"
        order_obj = verified

    total_amount = str(order_obj.get("total_amount") or order_obj.get("show_amount") or "10.00")
    credits_amt = calc_credits_from_amount(total_amount)
    remark = str(order_obj.get("remark") or "").strip()
    plan_id = str(order_obj.get("plan_id") or "")
    now = datetime.now(timezone.utc).isoformat()

    conn = _get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT status FROM ifdian_orders WHERE out_trade_no = ?", (out_trade_no,)).fetchone()
        if exists:
            conn.rollback()
            return True, "订单已处理（幂等跳过）"

        # 检查 remark 是否正好填写了已注册用户名，若匹配则直接自动到账
        claimed_by = None
        status = "UNCLAIMED"
        if remark:
            user_row = conn.execute("SELECT username FROM studio_users WHERE username = ?", (remark,)).fetchone()
            if user_row and credits_amt > 0:
                claimed_by = remark
                status = "CLAIMED"
                conn.execute("UPDATE studio_users SET credits = credits + ? WHERE username = ?", (credits_amt, remark))
                new_bal = conn.execute("SELECT credits FROM studio_users WHERE username = ?", (remark,)).fetchone()[0]
                conn.execute(
                    "INSERT INTO credit_ledger (username, change_amount, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (remark, credits_amt, new_bal, f"爱发电付款自动到账(¥{total_amount})", out_trade_no, now),
                )

        conn.execute(
            "INSERT INTO ifdian_orders (out_trade_no, plan_id, total_amount, credits_amount, remark, status, claimed_by, raw_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (out_trade_no, plan_id, total_amount, credits_amt, remark, status, claimed_by, json.dumps(order_obj, ensure_ascii=False), now),
        )
        conn.commit()
        return True, f"订单已入库 (status={status})"
    finally:
        conn.close()


def claim_ifdian_order_for_user(out_trade_no: str, username: str) -> tuple[bool, str, int]:
    """用户凭爱发电订单号自助核销领取积分（支持 Webhook 预存单号 + 主动向爱发电 API 拉取单号）"""
    trade_no = out_trade_no.strip()
    if not trade_no or trade_no == "202106232138371083454010626":
        return False, "请输入真实有效的爱发电订单号", 0

    now = datetime.now(timezone.utc).isoformat()
    conn = _get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT credits_amount, status, total_amount FROM ifdian_orders WHERE out_trade_no = ?", (trade_no,)).fetchone()

        if not row:
            conn.rollback()
            # 本地尚未收到 Webhook 时，尝试直接用 token 去爱发电官方拉取订单
            verified = verify_order_via_ifdian_api(trade_no)
            if not verified:
                return False, "未查到该爱发电订单，请确认单号无误（或联系管理员核实 token 配置）", 0
            total_amount = str(verified.get("total_amount") or verified.get("show_amount") or "0")
            credits_amt = calc_credits_from_amount(total_amount)
            if credits_amt <= 0:
                return False, "订单金额异常，无法兑换积分", 0
            conn.execute("BEGIN IMMEDIATE")
            again = conn.execute("SELECT status FROM ifdian_orders WHERE out_trade_no = ?", (trade_no,)).fetchone()
            if again:
                conn.rollback()
                return False, "该订单已被核销处理", 0
            conn.execute(
                "INSERT INTO ifdian_orders (out_trade_no, plan_id, total_amount, credits_amount, remark, status, claimed_by, raw_json, created_at) VALUES (?, ?, ?, ?, ?, 'CLAIMED', ?, ?, ?)",
                (trade_no, str(verified.get("plan_id") or ""), total_amount, credits_amt, str(verified.get("remark") or ""), username, json.dumps(verified, ensure_ascii=False), now),
            )
        else:
            credits_amt, status, total_amount = row[0], row[1], row[2]
            if status == "CLAIMED":
                conn.rollback()
                return False, "该订单积分已被领取过，请勿重复核销", 0
            cur = conn.execute(
                "UPDATE ifdian_orders SET status = 'CLAIMED', claimed_by = ? WHERE out_trade_no = ? AND status = 'UNCLAIMED'",
                (username, trade_no),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return False, "订单核销冲突，请刷新重试", 0

        conn.execute("UPDATE studio_users SET credits = credits + ? WHERE username = ?", (credits_amt, username))
        new_bal = conn.execute("SELECT credits FROM studio_users WHERE username = ?", (username,)).fetchone()[0]
        conn.execute(
            "INSERT INTO credit_ledger (username, change_amount, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (username, credits_amt, new_bal, f"爱发电订单号核销(¥{total_amount})", trade_no, now),
        )
        conn.commit()
        return True, f"核销成功！爱发电订单 {trade_no} 已为您充值 {credits_amt} 积分", new_bal
    finally:
        conn.close()
