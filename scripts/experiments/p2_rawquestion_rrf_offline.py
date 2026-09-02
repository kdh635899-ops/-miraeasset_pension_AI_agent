"""P2(raw-question RRF fusion) 오프라인 시뮬레이션 — production 코드 수정 0줄.

가설: `_make_search_fn`이 모델의 tool 질의만 검색하기 때문에, 사용자가 실제로 물은
하위질문의 정답 청크가 후보 20건에 못 들어온다(T-014, 연구노트 §1-2).
처방(P2): 기존 RRF에 **사용자 원문 질문의 BM25 랭킹 1개를 추가로 융합**한다.
임베딩·인덱스·청킹·프롬프트는 그대로이므로 추가 API 호출은 0회다.

여기서 하는 일은 그 처방을 **켰다고 가정했을 때의 후보 20건을 재계산**하는 것뿐이다.
리랭커·생성은 돌리지 않는다.

  baseline = RRF[ vector(tool_q), bm25(tool_q) ]            ← 현행 hybrid_search
  P2       = RRF[ vector(tool_q), bm25(tool_q), bm25(raw) ]  ← 랭킹 리스트 1개 추가

RRF 상수 k는 production 값(search.RRF_K=60)을, 후보 풀은 search.RRF_POOL=50을 그대로 쓴다.

**임베딩 호출에 대하여**: vector 랭킹은 로컬에 저장돼 있지 않아 tool 질의를 다시
임베딩해야 재현된다(고유 질의 27개 = 27회, 수 원 수준). 리랭커·RAG Reasoning은
호출하지 않으므로 "파이프라인을 다시 돌린 것"이 아니다. 재현 충실도는 저장된
hybrid_chunk_ids와 재계산 baseline을 대조해 검증한다(fidelity 절).

실행: python scripts/experiments/p2_rawquestion_rrf_offline.py
     python scripts/experiments/p2_rawquestion_rrf_offline.py --selftest  (API 0회)
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from retrieve.search import (  # noqa: E402
    RRF_K,
    RRF_POOL,
    Resources,
    bm25_search,
    load_resources,
    vector_search,
)

RESULT_FILES = (
    ROOT / "tests" / "results" / "20260902_e1p_full_gate.jsonl",
    ROOT / "tests" / "results" / "20260902_e1p_safety_closeout.jsonl",
)
OUT_PATH = ROOT / "tests" / "results" / "20260902_p2_offline_simulation.json"

TOP_K = 20  # pipeline.TOP_K
EMBED_SPACING = 1.1  # 초 — embedding 60req/60s 상한 회피(harness 스로틀)

# 연구노트 §1-2에서 원문 대조로 확정된 T-014 정답 청크.
T014_GOLD_CHUNK = "doc29.xlsx#c24"

# hybrid_search를 타는 인덱스만 P2의 영향권이다. lookup_fund(product_exact)/
# rank_funds(product_rank)는 parsed_product JSON을 직접 읽어 RRF를 거치지 않는다.
HYBRID_INDEXES = ("guide", "product")


def rrf(rankings: list[list[str]], top_k: int = TOP_K) -> list[str]:
    """순위 리스트 여러 개를 Reciprocal Rank Fusion으로 합친다(search.hybrid_search와 동일 식)."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, chunk_id in enumerate(ranking, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [chunk_id for chunk_id, _ in ordered][:top_k]


def rank_of(chunk_id: str, ranking: list[str]) -> int | None:
    """1-기반 순위. 리스트에 없으면 None."""
    return ranking.index(chunk_id) + 1 if chunk_id in ranking else None


def load_runs() -> dict[str, dict]:
    """저장된 게이트 결과에서 파이프라인이 실제로 돈 문항만 모은다(뒤 파일이 우선)."""
    runs: dict[str, dict] = {}
    for path in RESULT_FILES:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("stage") == "pipeline":
                runs[record["question_id"]] = record
    return runs


class _QueryRankings:
    """질의 1개당 vector/bm25 랭킹을 캐시한다. 같은 질의를 두 번 임베딩하지 않는다."""

    def __init__(self, resources: dict[str, Resources]) -> None:
        self.resources = resources
        self._vector: dict[tuple[str, str], list[str]] = {}
        self._bm25: dict[tuple[str, str], list[str]] = {}
        self.embed_calls = 0

    def vector(self, index_name: str, query: str) -> list[str]:
        key = (index_name, query)
        if key not in self._vector:
            if self.embed_calls:
                time.sleep(EMBED_SPACING)
            self._vector[key] = [
                r["chunk_id"] for r in vector_search(query, self.resources[index_name], RRF_POOL)
            ]
            self.embed_calls += 1
        return self._vector[key]

    def bm25(self, index_name: str, query: str) -> list[str]:
        key = (index_name, query)
        if key not in self._bm25:
            self._bm25[key] = [
                r["chunk_id"] for r in bm25_search(query, self.resources[index_name], RRF_POOL)
            ]
        return self._bm25[key]


def simulate() -> dict:
    resources = {"guide": load_resources("guide"), "product": load_resources("product")}
    rankings = _QueryRankings(resources)
    runs = load_runs()

    questions: list[dict] = []
    fidelity_exact = fidelity_total = 0

    for qid in sorted(runs):
        record = runs[qid]
        raw_question = record["question"]
        steps_out: list[dict] = []

        for step in record["think_trace_steps"]:
            index_name = step["index_name"]
            if index_name not in HYBRID_INDEXES:
                continue
            tool_query = step["query"]

            vec = rankings.vector(index_name, tool_query)
            bm_tool = rankings.bm25(index_name, tool_query)
            bm_raw = rankings.bm25(index_name, raw_question)

            baseline = rrf([vec, bm_tool])
            p2 = rrf([vec, bm_tool, bm_raw])

            saved = step["hybrid_chunk_ids"]
            fidelity_total += 1
            exact = saved == baseline
            fidelity_exact += exact

            # 이 스텝의 답변을 실제로 지탱한 근거 = 리랭커가 인용한 것.
            # 이게 P2 후보 20건 밖으로 밀리면 답변이 무너질 수 있다.
            cited = [d["id"] for d in step["cited_documents"]]
            steps_out.append({
                "index_name": index_name,
                "tool_query": tool_query,
                "fidelity_exact": exact,
                "fidelity_overlap": len(set(saved) & set(baseline)),
                "baseline_top20": baseline,
                "p2_top20": p2,
                "churn_in": sorted(set(p2) - set(baseline)),
                "churn_out": sorted(set(baseline) - set(p2)),
                "cited": cited,
                "cited_kept": [c for c in cited if c in p2],
                "cited_evicted": [c for c in cited if c not in p2],
                "t014_gold_rank_baseline": rank_of(T014_GOLD_CHUNK, baseline),
                "t014_gold_rank_p2": rank_of(T014_GOLD_CHUNK, p2),
                "t014_gold_rank_bm25_raw": rank_of(T014_GOLD_CHUNK, bm_raw),
                "t014_gold_rank_bm25_tool": rank_of(T014_GOLD_CHUNK, bm_tool),
                "t014_gold_rank_vector": rank_of(T014_GOLD_CHUNK, vec),
            })

        questions.append({
            "id": qid,
            "question": raw_question,
            "hybrid_steps": len(steps_out),
            "steps": steps_out,
            "cited_evicted_total": sorted({c for s in steps_out for c in s["cited_evicted"]}),
        })

    return {
        "generated": "2026-09-02",
        "rrf_k": RRF_K,
        "rrf_pool": RRF_POOL,
        "top_k": TOP_K,
        "embed_calls": rankings.embed_calls,
        "fidelity": {"steps": fidelity_total, "exact": fidelity_exact},
        "questions": questions,
    }


def report(sim: dict) -> None:
    fid = sim["fidelity"]
    print(f"\n{'=' * 78}\nP2 오프라인 시뮬레이션 (임베딩 {sim['embed_calls']}회, 리랭커·생성 0회)\n{'=' * 78}")
    print(f"\n[재현 충실도] 저장된 hybrid_chunk_ids와 재계산 baseline이 완전 일치: "
          f"{fid['exact']}/{fid['steps']}")
    for q in sim["questions"]:
        for s in q["steps"]:
            if not s["fidelity_exact"]:
                print(f"  ⚠️ {q['id']} 불일치(교집합 {s['fidelity_overlap']}/20): {s['tool_query'][:50]!r}")

    print("\n[T-014] 정답 청크 doc29.xlsx#c24 순위")
    for q in sim["questions"]:
        if q["id"] != "T-014":
            continue
        for s in q["steps"]:
            print(f"  질의 {s['tool_query']!r}")
            print(f"    vector(tool): {s['t014_gold_rank_vector']}  bm25(tool): {s['t014_gold_rank_bm25_tool']}"
                  f"  bm25(원문): {s['t014_gold_rank_bm25_raw']}   (풀 {sim['rrf_pool']} 밖이면 None)")
            print(f"    baseline top20: {s['t014_gold_rank_baseline']}  →  P2 top20: {s['t014_gold_rank_p2']}")

    print("\n[근거 이탈] 현재 답변을 지탱하는 cited 청크가 P2 top20에서 밀려난 문항")
    evicted_any = False
    for q in sim["questions"]:
        if q["cited_evicted_total"]:
            evicted_any = True
            kept = sum(len(s["cited_kept"]) for s in q["steps"])
            print(f"  {q['id']}: 이탈 {len(q['cited_evicted_total'])}건 / 유지 {kept}건 → {q['cited_evicted_total']}")
    if not evicted_any:
        print("  없음 — cited 청크 전부 P2 top20 유지")

    print("\n[candidate churn] 스텝별 top20 교체 규모")
    total_churn = []
    for q in sim["questions"]:
        for s in q["steps"]:
            churn = len(s["churn_out"])
            total_churn.append(churn)
            flag = " ←" if churn >= 10 else ""
            print(f"  {q['id']:7} {s['index_name']:7} 교체 {churn:2}/20  {s['tool_query'][:44]!r}{flag}")
    if total_churn:
        print(f"\n  스텝 {len(total_churn)}개 / 평균 교체 {sum(total_churn) / len(total_churn):.1f}건 "
              f"/ 최대 {max(total_churn)}건 / 무변화 스텝 {total_churn.count(0)}개")

    cited_all = sum(len(s["cited"]) for q in sim["questions"] for s in q["steps"])
    cited_kept = sum(len(s["cited_kept"]) for q in sim["questions"] for s in q["steps"])
    print(f"\n[요약] cited 청크 유지 {cited_kept}/{cited_all}"
          f" / 하이브리드 스텝 보유 문항 {sum(1 for q in sim['questions'] if q['hybrid_steps'])}개")


def main() -> None:
    sim = simulate()
    OUT_PATH.write_text(json.dumps(sim, ensure_ascii=False, indent=2), encoding="utf-8")
    report(sim)
    print(f"\n저장: {OUT_PATH}")


def _demo() -> None:
    """rrf()/rank_of() 자체 점검 — API 호출 0회."""
    a = ["x", "y", "z"]
    b = ["z", "y", "x"]
    # 같은 랭킹을 두 번 넣으면 순서가 보존된다(가산만 되고 뒤집히지 않는다).
    assert rrf([a, a]) == a
    # k=60에서 RRF는 거의 평평하다: 정반대 랭킹 둘을 합치면 양 끝(x·z)이 동점이 되고
    # 가운데(y)가 오히려 최하위가 된다(1/61+1/63 > 2/62). 랭킹 1개가 순위를 크게
    # 흔들지 못한다는 뜻이라 P2 결과 해석의 전제가 된다.
    fused = rrf([a, b])
    assert fused[:2] == ["x", "z"] and fused[2] == "y", fused
    # 그럼에도 랭킹 1개를 추가하면 그 랭킹 상위는 끌어올려진다 — P2가 노리는 효과.
    assert rrf([a, a, ["z"]]).index("z") < rrf([a, a]).index("z")
    assert rank_of("y", a) == 2 and rank_of("q", a) is None
    assert rrf([a], top_k=2) == ["x", "y"]  # top_k 절단
    print("selftest ok (API 호출 0회)")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _demo()
    else:
        main()
