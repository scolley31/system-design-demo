"""Chat Service → Retrieval / Booking Service。

RETRIEVAL_URL / BOOKING_URL 有設 → 走 HTTP（compose / AWS：獨立的服務，各自擴縮）；
沒設 → 同一個 process 直接呼叫（ROLE=all、測試）。兩條路回傳一樣的 JSON。
"""
import httpx

from .config import BOOKING_URL, INTERNAL_TOKEN, RETRIEVAL_URL
from .errors import AppError

_http: httpx.AsyncClient | None = None


def http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=2.0),
                                  headers={"x-internal-token": INTERNAL_TOKEN})
    return _http


async def _call(base: str, method: str, path: str, **kw):
    resp = await http().request(method, base.rstrip("/") + path, **kw)
    if resp.status_code >= 400:
        try:
            err = resp.json()["error"]
        except Exception:  # noqa: BLE001
            err = {"code": "upstream", "message": resp.text[:200]}
        raise AppError(resp.status_code, err["code"], err["message"])
    return resp.json()


class Retrieval:
    async def search(self, **kw) -> dict:
        if RETRIEVAL_URL:
            return await _call(RETRIEVAL_URL, "POST", "/internal/retrieve", json=kw)
        from . import retrieval
        return await retrieval.search(**kw)

    async def wiki(self, query: str, alias: bool = True) -> dict:
        if RETRIEVAL_URL:
            return await _call(RETRIEVAL_URL, "POST", "/internal/wiki", json={"query": query, "alias": alias})
        from . import retrieval
        return await retrieval.match_wiki(query, alias)

    async def index(self) -> dict:
        if RETRIEVAL_URL:
            return await _call(RETRIEVAL_URL, "GET", "/internal/index")
        from . import retrieval
        return await retrieval.index_overview()

    async def sources(self, ids: list[str]) -> list[dict]:
        if RETRIEVAL_URL:
            return await _call(RETRIEVAL_URL, "POST", "/internal/sources", json={"ids": ids})
        from . import retrieval
        return await retrieval.sources(ids)


class Booking:
    async def hotels(self) -> list[dict]:
        if BOOKING_URL:
            return await _call(BOOKING_URL, "GET", "/internal/hotels")
        from . import booking
        return await booking.hotels()

    async def list(self, user_id: str) -> list[dict]:
        if BOOKING_URL:
            return await _call(BOOKING_URL, "GET", "/internal/bookings", params={"user_id": user_id})
        from . import booking
        return await booking.list_bookings(user_id)

    async def get(self, booking_id: str) -> dict | None:
        if BOOKING_URL:
            try:
                return await _call(BOOKING_URL, "GET", f"/internal/bookings/{booking_id}")
            except AppError as e:
                if e.status == 404:
                    return None
                raise
        from . import booking
        return await booking.get_booking(booking_id)

    async def quote(self, booking_id: str) -> dict:
        if BOOKING_URL:
            return await _call(BOOKING_URL, "GET", f"/internal/bookings/{booking_id}/quote")
        from . import booking
        return await booking.quote(booking_id)

    async def propose(self, user_id: str, booking_id: str, injection: bool, message: str) -> dict:
        if BOOKING_URL:
            return await _call(BOOKING_URL, "POST", "/internal/refunds/propose",
                               json={"user_id": user_id, "booking_id": booking_id, "injection": injection,
                                     "message": message})
        from . import booking
        return await booking.propose(user_id, booking_id, injection, message)

    async def confirm(self, user_id: str, refund_id: str) -> dict:
        if BOOKING_URL:
            return await _call(BOOKING_URL, "POST", f"/internal/refunds/{refund_id}/confirm", json={"user_id": user_id})
        from . import booking
        return await booking.confirm(user_id, refund_id)

    async def handoff(self, user_id: str, reason: str, summary: str) -> dict:
        if BOOKING_URL:
            return await _call(BOOKING_URL, "POST", "/internal/handoff",
                               json={"user_id": user_id, "reason": reason, "summary": summary})
        from . import booking
        return await booking.handoff(user_id, reason, summary)

    async def audit(self, user_id: str | None, event: str, detail: str):
        if BOOKING_URL:
            return await _call(BOOKING_URL, "POST", "/internal/audit",
                               json={"user_id": user_id, "event": event, "detail": detail})
        from . import booking
        return await booking.audit(user_id, event, detail)


retrieval_client = Retrieval()
booking_client = Booking()
