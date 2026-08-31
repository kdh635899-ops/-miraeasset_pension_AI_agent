"""리랭커 0건 폴백(_apply_reranker_fallback) 회귀 검증 — API 호출 없음.

decisions.md #53~55(T-012 reranker_drop) 대응, 프로젝트 지침 후보 ②.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from pipeline import RERANKER_FALLBACK_TOP_N, _apply_reranker_fallback  # noqa: E402


def _fake_hits(n: int) -> list[dict]:
    return [{"chunk_id": f"doc{i}#c1", "text": f"본문{i}"} for i in range(n)]


def test_no_fallback_when_reranker_already_cited_something():
    hybrid = _fake_hits(5)
    hits, cited, used = _apply_reranker_fallback(hybrid, hits=hybrid[:1], cited_documents=[{"id": "doc0#c1", "doc": "본문0"}])
    assert used is False
    assert hits == hybrid[:1]


def test_no_fallback_when_hybrid_itself_empty():
    hits, cited, used = _apply_reranker_fallback([], hits=[], cited_documents=[])
    assert used is False
    assert hits == [] and cited == []


def test_fallback_fires_on_reranker_zero_with_hybrid_candidates():
    hybrid = _fake_hits(10)
    hits, cited, used = _apply_reranker_fallback(hybrid, hits=[], cited_documents=[])
    assert used is True
    assert len(hits) == RERANKER_FALLBACK_TOP_N
    assert hits == hybrid[:RERANKER_FALLBACK_TOP_N]
    assert cited == [{"id": r["chunk_id"], "doc": r["text"]} for r in hybrid[:RERANKER_FALLBACK_TOP_N]]


if __name__ == "__main__":
    test_no_fallback_when_reranker_already_cited_something()
    test_no_fallback_when_hybrid_itself_empty()
    test_fallback_fires_on_reranker_zero_with_hybrid_candidates()
    print("OK")
