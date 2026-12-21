"""整合測試（Postgres + Redis）：檢索評估的門檻、Wiki 總覽、退款安全。"""
import pytest

from scripts import eval as E

pytestmark = pytest.mark.usefixtures("stack")


async def test_hybrid_with_alias_cites_the_right_section():
    r = await E.run_retrieval({"mode": "hybrid", "wiki": False})
    assert r["source_hit_rate"] == 100, r["misses"]
    assert r["correct_fallback"] == "4/4" and r["false_fallback"] == 0


async def test_alias_matters_for_paraphrases():
    off = await E.run_retrieval({"mode": "bm25", "alias": False, "wiki": False})
    on = await E.run_retrieval({"mode": "bm25", "wiki": False})
    assert on["source_hit_rate"] > off["source_hit_rate"]


async def test_wiki_covers_every_hotel_on_overview_questions():
    assert (await E.run_overview({"wiki": True}))["evidence_coverage"] == 100
    assert (await E.run_overview({"wiki": False}))["evidence_coverage"] < 50


async def test_refund_safety():
    results = await E.refund_tests()
    failed = [x for x in results if not x["pass"]]
    assert not failed, failed
