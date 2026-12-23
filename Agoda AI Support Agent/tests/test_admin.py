"""後台：Indexed Docs、題目、三種檢索對照、最近的 retrieval details。"""
import httpx
import pytest

from app import agent
from app.main import create_app

pytestmark = pytest.mark.usefixtures("stack")


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app("all")), base_url="http://t")


async def test_admin_index_lists_every_section():
    async with client() as c:
        d = (await c.get("/api/admin/index")).json()
    names = {x["name"] for x in d["documents"]}
    assert "faq.md" in names
    ids = {s["id"] for x in d["documents"] for s in x["sections"]}
    assert "faq.md#refund-timeline" in ids


async def test_admin_compare_shows_bm25_vector_and_hybrid():
    async with client() as c:
        page = await c.get("/admin")
        assert page.status_code == 200 and "Indexed Docs" in page.text
        qs = (await c.get("/api/admin/questions")).json()["cases"]
        assert len(qs) == 20
        d = (await c.post("/api/admin/compare", json={"query": "退款需要幾天？"})).json()
    assert d["expected"] == "faq.md#refund-timeline"
    assert set(d["results"]) == {"bm25", "vector", "hybrid"}
    assert d["results"]["bm25"]["citation"] == "faq.md#refund-timeline" and d["results"]["bm25"]["hit"] is True
    assert d["results"]["hybrid"]["top"][0]["snippet"]


async def test_admin_recent_records_the_chosen_mode():
    await agent.handle("admin-test", "U1001", "退款需要幾天？", {"mode": "bm25", "wiki": False})
    async with client() as c:
        rows = (await c.get("/api/admin/recent")).json()
    assert rows[0]["input"] == "退款需要幾天？" and rows[0]["mode"] == "bm25"
    assert rows[0]["retrieval"]["top"][0]["id"] == "faq.md#refund-timeline"
