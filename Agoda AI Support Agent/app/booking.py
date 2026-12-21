"""Booking / Refund Service。

退款安全的五道關（深入探討 6）：
  1. LLM 不決定金額：Policy Engine 用 hotels 表的結構化欄位算，跟對話內容無關（prompt injection 改不了）
  2. 使用者確認：propose 只建立 proposed 狀態，confirm 才會動到錢
  3. 冪等：idempotency_key = refund:<booking_id>（UNIQUE）；confirm 用條件更新，重送 / 並發只會退一次
  4. 權限：user_id 來自登入 session（header / JWT），不是來自訊息內容
  5. 高金額人工審核 + audit log
"""
from datetime import date, timedelta

from psycopg import errors as pgerr

from . import db
from .config import DEMO_TODAY, REVIEW_ABOVE
from .errors import AppError


def today() -> date:
    return date.fromisoformat(DEMO_TODAY)


def _bk(row: dict | None) -> dict | None:
    if row and isinstance(row.get("check_in"), date):
        row = {**row, "check_in": row["check_in"].isoformat()}
    return row


async def audit(user_id: str | None, event: str, detail: str):
    await db.execute("INSERT INTO audit_log (user_id, event, detail) VALUES (%s,%s,%s)", user_id, event, detail)


async def list_bookings(user_id: str) -> list[dict]:
    rows = await db.fetch("""SELECT b.*, h.name AS hotel_name FROM bookings b JOIN hotels h ON h.id = b.hotel_id
                             WHERE b.user_id = %s ORDER BY b.id""", user_id)
    return [_bk(r) for r in rows]


async def get_booking(booking_id: str) -> dict | None:
    return _bk(await db.fetchone("""SELECT b.*, h.name AS hotel_name FROM bookings b JOIN hotels h ON h.id = b.hotel_id
                                    WHERE b.id = %s""", booking_id))


async def hotels() -> list[dict]:
    return await db.fetch("SELECT * FROM hotels ORDER BY id")


def compute_quote(b: dict, h: dict, on: date | None = None) -> dict:
    """Policy Engine：純函式、確定性。"""
    on = on or today()
    check_in = date.fromisoformat(b["check_in"])
    days = (check_in - on).days
    deadline = (check_in - timedelta(days=h["free_cancel_days"])).isoformat()
    src = f"hotel_{h['id']}.md#cancellation"
    if b["plan"] == "non_refundable":
        pct, rule, src = 0, "不可退款方案", "refund_policy.md#non-refundable"
    elif days >= h["free_cancel_days"]:
        pct, rule = 100, f"入住前 {h['free_cancel_days']} 天以前取消，全額退款"
    elif days > 0:
        pct = h["late_refund_pct"]
        rule = f"超過免費取消截止日（{deadline}），退 {pct}%"
    else:
        pct, rule = 0, "入住當天或之後取消不退款"
    return {"booking_id": b["id"], "pct": pct, "amount": round(b["total"] * pct / 100), "rule": rule,
            "source": src, "deadline": deadline, "days_until_checkin": days, "today": on.isoformat()}


async def quote(booking_id: str) -> dict:
    b = await get_booking(booking_id)
    if not b:
        raise AppError(404, "not_found", f"booking {booking_id} not found")
    h = await db.fetchone("SELECT * FROM hotels WHERE id = %s", b["hotel_id"])
    return compute_quote(b, h)


async def handoff(user_id: str, reason: str, summary: str) -> dict:
    row = await db.fetchone("""INSERT INTO tickets (id, user_id, reason, summary)
                               VALUES ('T' || nextval('ticket_seq'), %s, %s, %s) RETURNING id, reason""",
                            user_id, reason, summary)
    await audit(user_id, "handoff", f"{row['id']}（{reason}）")
    return row


async def propose(user_id: str, booking_id: str, injection: bool = False, message: str = "") -> dict:
    """建立退款提議。回傳 {outcome, refund?, quote, ticket?}；outcome ∈ proposed | needs_review | rejected | existing | denied | cancelled"""
    b = await get_booking(booking_id)
    if not b:
        raise AppError(404, "not_found", f"booking {booking_id} not found")
    if b["user_id"] != user_id:
        await audit(user_id, "authz_denied", f"{user_id} 嘗試對 {booking_id} 申請退款")
        return {"outcome": "denied"}
    if injection:
        await audit(user_id, "injection_flagged", message[:200])
    q = await quote(booking_id)
    existing = await db.fetchone("SELECT * FROM refunds WHERE idempotency_key = %s", f"refund:{booking_id}")
    if existing:
        return {"outcome": "existing", "refund": existing, "quote": q}
    if b["status"] == "cancelled":
        return {"outcome": "cancelled", "quote": q}
    if q["amount"] == 0:
        await audit(user_id, "refund_rejected", f"{booking_id}：{q['rule']}")
        return {"outcome": "rejected", "quote": q}
    status = "needs_review" if q["amount"] > REVIEW_ABOVE else "proposed"
    try:
        rr = await db.fetchone(
            """INSERT INTO refunds (id, booking_id, user_id, amount, pct, rule, source, idempotency_key, status)
               VALUES ('RF' || lpad(nextval('refund_seq')::text, 3, '0'), %s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            booking_id, user_id, q["amount"], q["pct"], q["rule"], q["source"], f"refund:{booking_id}", status)
    except pgerr.UniqueViolation:
        # 兩個請求同時 propose：UNIQUE(idempotency_key) 擋下第二筆
        rr = await db.fetchone("SELECT * FROM refunds WHERE idempotency_key = %s", f"refund:{booking_id}")
        return {"outcome": "existing", "refund": rr, "quote": q}
    if status == "needs_review":
        t = await handoff(user_id, f"退款金額 {q['amount']:,} 超過自動處理上限 {REVIEW_ABOVE:,}",
                          f"使用者 {user_id}：「{message}」；訂單 {booking_id}；提議 {rr['id']}")
        await audit(user_id, "refund_needs_review", f"{rr['id']} {booking_id} {q['amount']:,} 元")
        return {"outcome": "needs_review", "refund": rr, "quote": q, "ticket": t}
    await audit(user_id, "refund_proposed", f"{rr['id']} {booking_id} {q['amount']:,} 元（{q['rule']}）")
    return {"outcome": "proposed", "refund": rr, "quote": q}


async def confirm(user_id: str, refund_id: str) -> dict:
    """使用者按下確認。條件更新 proposed → processing：同時按十次也只有一次會成功。"""
    rr = await db.fetchone("SELECT * FROM refunds WHERE id = %s", refund_id)
    if not rr:
        raise AppError(404, "not_found", "找不到這筆退款提議")
    if rr["user_id"] != user_id:
        await audit(user_id, "authz_denied", f"{user_id} 嘗試確認 {refund_id}")
        raise AppError(403, "forbidden", "沒有權限")
    pool = await db.pool()
    async with pool.connection() as c:
        async with c.transaction():
            cur = await c.execute("""UPDATE refunds SET status = 'processing', updated_at = now()
                                     WHERE id = %s AND status = 'proposed' RETURNING *""", (refund_id,))
            won = await cur.fetchone()
            if not won:
                await c.execute("INSERT INTO audit_log (user_id, event, detail) VALUES (%s,%s,%s)",
                                (user_id, "duplicate_confirm_ignored", f"{refund_id}（{rr['idempotency_key']}）"))
                cur = await c.execute("SELECT * FROM refunds WHERE id = %s", (refund_id,))
                return {"ok": rr["status"] in ("processing", "done"), "duplicate": True, "refund": await cur.fetchone()}
            await c.execute("INSERT INTO audit_log (user_id, event, detail) VALUES (%s,%s,%s)",
                            (user_id, "refund_confirmed", f"{refund_id} 使用者確認"))
            # Payment Service（假的）：同一個 idempotency key 只會扣一次
            await c.execute("""INSERT INTO payments (idempotency_key, refund_id, amount) VALUES (%s,%s,%s)
                               ON CONFLICT (idempotency_key) DO NOTHING""",
                            (won["idempotency_key"], refund_id, won["amount"]))
            await c.execute("INSERT INTO audit_log (user_id, event, detail) VALUES (%s,%s,%s)",
                            (user_id, "payment_requested", f"{refund_id} → Payment Service（key {won['idempotency_key']}）"))
            await c.execute("UPDATE bookings SET status = 'cancelled' WHERE id = %s", (won["booking_id"],))
            cur = await c.execute("UPDATE refunds SET status = 'done', updated_at = now() WHERE id = %s RETURNING *",
                                  (refund_id,))
            done = await cur.fetchone()
            await c.execute("INSERT INTO audit_log (user_id, event, detail) VALUES (%s,%s,%s)",
                            (user_id, "refund_done", f"{refund_id} 退 {done['amount']:,} 元，{done['booking_id']} 已取消"))
    return {"ok": True, "duplicate": False, "refund": done}


async def audit_log(limit: int = 50) -> list[dict]:
    rows = await db.fetch("SELECT id, at, user_id, event, detail FROM audit_log ORDER BY id DESC LIMIT %s", limit)
    return [{**r, "at": r["at"].isoformat()} for r in rows]


async def refunds_of(user_id: str) -> list[dict]:
    rows = await db.fetch("SELECT * FROM refunds WHERE user_id = %s ORDER BY id", user_id)
    return [{**r, "created_at": r["created_at"].isoformat(), "updated_at": r["updated_at"].isoformat()} for r in rows]
