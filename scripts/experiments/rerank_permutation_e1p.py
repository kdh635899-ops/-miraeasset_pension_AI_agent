"""E1' — permutation reranking 검증. candidate 20개 고정, 순서만 바꿔 3회 호출.

가설: CLOVA 리랭커의 citedDocuments=0(false abstention)이 candidate 순서에 민감하며,
동일 후보를 순서만 바꿔 다시 물으면 관련 근거가 인용으로 살아난다.
(근거 논문: NAACL 2024 Found in the Middle / EMNLP 2025 Batched Self-Consistency /
 NAACL Findings 2025 MoI — 전부 우리 CLOVA 환경이 아니므로 production 효과로 가정하지 않는다.)

독립변수는 candidate order 하나뿐이다. 리랭커 request body는
{"documents", "query", "maxTokens"} 3개 필드뿐이므로(clova/client.py:176) query·candidate
집합·candidate text·maxTokens가 동일하면 order effect가 자동으로 격리된다.
system instruction / toolChoice 같은 필드는 이 API에 애초에 존재하지 않는다.

ordering(결정론적 고정, 난수 shuffle 금지):
  A0 production baseline : 1,2,...,20
  P1 reverse             : 20,19,...,1
  P2 odd-even            : 1,3,5,...,19, 2,4,6,...,20

frozen payload 선정 규칙(결과를 보기 전에 고정):
  대상 5문항(T-001/011/012/031/036) 각각에서 **step1**(첫 tool 호출)을 쓴다.
  5문항 전부 step1의 citedDocuments가 0건이라 E1'이 겨냥하는 false abstention 케이스에
  해당하고, "step1"이라는 규칙 자체가 결과와 무관하게 미리 결정된다.

evidence_level = historical_reconstructed_payload — 20260901_full_gate.jsonl의 저장된
hybrid_chunk_ids + 현재 chunks.jsonl 텍스트로 재구성한 것이지 당시 전송된 request body를
캡처한 것이 아니다([[53]]·[[54]]가 이미 기록한 한계를 그대로 승계).

  freeze(API 0회) : python scripts/experiments/rerank_permutation_e1p.py --freeze
  run  (API 15회) : python scripts/experiments/rerank_permutation_e1p.py --run
  analyze(API 0회): python scripts/experiments/rerank_permutation_e1p.py --analyze
  selftest(API 0회): python scripts/experiments/rerank_permutation_e1p.py --selftest
"""
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
import requests  # noqa: E402
import clova.client as clova_client  # noqa: E402
from pipeline import PRICE_PER_1K_KRW  # noqa: E402 — 단가 재사용(하드코딩 중복 금지)
from retrieve.rerank import build_documents  # noqa: E402 — production 로직 재사용(재구현 금지)
from retrieve.search import _chunks_path  # noqa: E402
from rerank_maxtokens_ab import _scrub_sensitive  # noqa: E402 — 인증정보 방어 로직 재사용

SOURCE_LOG = ROOT / "tests" / "results" / "20260901_full_gate.jsonl"  # 현재 baseline(30/38)
FROZEN_PATH = ROOT / "tests" / "frozen_reranker_payloads_20260902.jsonl"
RESULTS_PATH = ROOT / "tests" / "results" / "20260902_e1p_permutation.jsonl"

QUESTION_IDS = ("T-001", "T-011", "T-012", "T-031", "T-036")
FROZEN_STEP = 1  # 사전 고정: 각 문항의 첫 tool 호출(1-indexed)
MAX_TOKENS = 1024  # production 기본값(rerank.py rerank_search_results) — 이 실험에서 바꾸지 않는다


def permute(items: list, ordering: str) -> list:
    """1-indexed 순위 리스트를 ordering 이름에 따라 재배열한다. 난수 없음, 완전 결정론적."""
    if ordering == "A0":
        return list(items)
    if ordering == "P1":
        return list(reversed(items))
    if ordering == "P2":
        return items[0::2] + items[1::2]  # 1,3,5,...,19 다음 2,4,6,...,20
    raise ValueError(f"알 수 없는 ordering: {ordering}")


ORDERINGS = ("A0", "P1", "P2")


def _call_sequence() -> list[tuple[str, str]]:
    """(question_id, ordering) 호출 순서. 문항마다 시작 ordering을 회전시켜 '항상 A0가
    먼저 호출된다'는 시간/세션 순서 confound를 줄인다. payload는 전혀 바뀌지 않는다."""
    seq = []
    for i, qid in enumerate(QUESTION_IDS):
        rotated = ORDERINGS[i % 3:] + ORDERINGS[:i % 3]
        seq.extend((qid, o) for o in rotated)
    return seq


# ---------------------------------------------------------------- freeze (API 0회)

def _load_chunks(index_name: str) -> dict:
    chunks = {}
    with _chunks_path(index_name).open(encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            chunks[c["chunk_id"]] = c
    return chunks


def freeze() -> None:
    records = {}
    with SOURCE_LOG.open(encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("question_id") in QUESTION_IDS:
                records[rec["question_id"]] = rec

    missing = set(QUESTION_IDS) - set(records)
    if missing:
        raise ValueError(f"{SOURCE_LOG.name}에서 찾지 못한 문항: {sorted(missing)}")

    chunk_cache: dict[str, dict] = {}
    payloads = []
    for qid in QUESTION_IDS:
        rec = records[qid]
        step = rec["think_trace_steps"][FROZEN_STEP - 1]
        index_name = step["index_name"]
        if index_name not in chunk_cache:
            chunk_cache[index_name] = _load_chunks(index_name)
        chunks = chunk_cache[index_name]

        chunk_ids = step["hybrid_chunk_ids"]
        search_results = [{"chunk_id": cid, "text": chunks[cid]["text"]} for cid in chunk_ids]
        documents, dropped = build_documents(search_results)

        # 재구성 정합성 — 하나라도 어긋나면 payload를 신뢰할 수 없으므로 즉시 중단한다.
        if dropped != step["dropped_count"]:
            raise AssertionError(f"{qid}: dropped_count {dropped} != 로그값 {step['dropped_count']}")
        if [d["id"] for d in documents] != chunk_ids:
            raise AssertionError(f"{qid}: 재구성 문서 순서가 로그의 hybrid_chunk_ids와 다름")
        if len(documents) != 20:
            raise AssertionError(f"{qid}: candidate가 20개가 아님({len(documents)}개)")

        payloads.append({
            "question_id": qid,
            "question": rec["question"],
            "evidence_level": "historical_reconstructed_payload",
            "frozen_step": FROZEN_STEP,
            "index_name": index_name,
            "query": step["query"],
            "documents": documents,
            "maxTokens": MAX_TOKENS,
            "baseline_cited_ids": [d["id"] for d in (step.get("cited_documents") or [])],
            "baseline_suggested_queries": step.get("suggested_queries") or [],
            "source_log": SOURCE_LOG.name,
            "chunks_source": str(_chunks_path(index_name).relative_to(ROOT)),
            "frozen_at": datetime.now(timezone.utc).isoformat(),
            "caveats": [
                "저장 로그의 hybrid_chunk_ids + 현재 chunks.jsonl 텍스트로 재구성한 payload다. "
                "당시 실제 전송된 request body를 캡처한 것이 아니며 byte-level 동일성은 주장하지 않는다.",
                "frozen 이후 결과를 보고 candidate를 수정하지 않는다(사전 지시).",
            ],
        })

    with FROZEN_PATH.open("w", encoding="utf-8") as f:
        for p in payloads:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")

    for p in payloads:
        print(f"{p['question_id']}: index={p['index_name']} docs={len(p['documents'])} "
              f"baseline_cited={len(p['baseline_cited_ids'])} query={p['query'][:45]!r}")
    print(f"\n→ {FROZEN_PATH}")


# ---------------------------------------------------------------- run (API 15회)

def _cost_krw(input_tokens: int, output_tokens: int) -> float:
    price = PRICE_PER_1K_KRW["reranker"]
    return round(input_tokens / 1000 * price["input"] + output_tokens / 1000 * price["output"], 2)


def _install_capturing_wrapper() -> dict:
    """post_with_retry를 max_retries=1로 강제하면서 파싱된 응답도 붙잡는다.
    production 코드(client.py)는 건드리지 않고 모듈 속성만 실행 중 교체한다."""
    original = clova_client.post_with_retry
    holder: dict = {}

    def _capturing_post(url, headers, body, timeout=60, max_retries=3):
        data = original(url, headers, body, timeout=timeout, max_retries=1)
        holder["api_response_json"] = data
        return data

    clova_client.post_with_retry = _capturing_post
    return holder


def _append(record: dict) -> None:
    with RESULTS_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def _completed_pairs() -> set[tuple[str, str]]:
    """이미 성공(200)으로 기록된 (question_id, ordering)을 읽는다. 429로 중단된 실험을
    재개할 때 같은 호출을 중복 결제하지 않기 위한 것 — payload는 frozen이라 재개해도
    독립변수가 바뀌지 않는다."""
    if not RESULTS_PATH.exists():
        return set()
    done = set()
    with RESULTS_PATH.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if r.get("http_status") == 200:
                done.add((r["question_id"], r["ordering"]))
    return done


def run(sleep_s: float = 0.0) -> None:
    payloads = {}
    with FROZEN_PATH.open(encoding="utf-8") as f:
        for line in f:
            p = json.loads(line)
            payloads[p["question_id"]] = p

    holder = _install_capturing_wrapper()
    done = _completed_pairs()
    print(f"결과 저장: {RESULTS_PATH}")
    if done:
        print(f"이미 완료된 호출 {len(done)}건은 건너뜁니다(중복 결제 방지).")

    for i, (qid, ordering) in enumerate(_call_sequence()):
        if (qid, ordering) in done:
            continue
        if i and sleep_s:  # rate limit(42901) 완화용 페이싱 — payload에는 영향 없음
            time.sleep(sleep_s)
        p = payloads[qid]
        documents = permute(p["documents"], ordering)
        document_ids = [d["id"] for d in documents]
        base = {
            "question_id": qid,
            "ordering": ordering,
            "query": p["query"],
            "index_name": p["index_name"],
            "evidence_level": p["evidence_level"],
            "candidate_ids": [d["id"] for d in p["documents"]],  # A0 기준 원래 순위
            "candidate_order": document_ids,                      # 실제 전송 순서
            "maxTokens": p["maxTokens"],
            "called_at": datetime.now(timezone.utc).isoformat(),
        }
        print(f"[{qid} / {ordering}] 호출...")
        started = time.perf_counter()
        try:
            result = clova_client.rerank(p["query"], documents, max_tokens=p["maxTokens"])
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            _append({**base, "http_status": status, "latency_s": round(time.perf_counter() - started, 2),
                     "raw_answer_text": None, "cited_documents": None, "cited_candidate_ids": None,
                     "suggested_queries": None, "token_usage": None, "cost_krw": None,
                     "api_response_json": None, "error": str(e)})
            if status == 429:
                print("  429 — 사전 지시대로 즉시 중단(무리한 재호출 금지).")
                return
            print(f"  HTTP {status} 실패 — 이 호출만 기록하고 계속.")
            continue
        except (requests.Timeout, requests.ConnectionError) as e:
            _append({**base, "http_status": None, "latency_s": round(time.perf_counter() - started, 2),
                     "raw_answer_text": None, "cited_documents": None, "cited_candidate_ids": None,
                     "suggested_queries": None, "token_usage": None, "cost_krw": None,
                     "api_response_json": None, "error": str(e)})
            print(f"  네트워크 실패({e}) — 이 호출만 기록하고 계속.")
            continue

        latency = round(time.perf_counter() - started, 2)
        cited_ids = [d["id"] for d in result.cited_documents]
        _append({
            **base,
            "http_status": 200,
            "latency_s": latency,
            "raw_answer_text": result.text,  # citedDocuments=0의 원인 구분에 필수(사전 지시 §8)
            "cited_documents": result.cited_documents,
            "cited_candidate_ids": cited_ids,
            "suggested_queries": result.suggested_queries,
            "token_usage": {"input_tokens": result.input_tokens,
                            "output_tokens": result.output_tokens,
                            "total_tokens": result.total_tokens},
            "cost_krw": _cost_krw(result.input_tokens, result.output_tokens),
            "api_response_json": _scrub_sensitive(holder.get("api_response_json")),
            "error": None,
        })
        print(f"  cited={len(cited_ids)}건 {cited_ids} / out_tokens={result.output_tokens} / {latency}s")

    print("완료. 판정은 --analyze 출력 + 근거 원문 대조로 사람이 내린다.")


# ---------------------------------------------------------------- analyze (API 0회)

def aggregate(cited_by_ordering: dict[str, list[str]]) -> dict[str, list[str]]:
    """같은 3개 output으로 Union과 Vote>=2를 동시에 계산한다(추가 API 호출 없음)."""
    counts: dict[str, int] = {}
    for ids in cited_by_ordering.values():
        for cid in set(ids):  # 한 호출 안의 중복은 1표
            counts[cid] = counts.get(cid, 0) + 1
    return {
        "union": sorted(counts),
        "vote2": sorted(c for c, n in counts.items() if n >= 2),
        "counts": counts,
    }


def analyze() -> None:
    rows: dict[str, dict[str, dict]] = {}
    with RESULTS_PATH.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            rows.setdefault(r["question_id"], {})[r["ordering"]] = r

    total_cost = 0.0
    print(f"{'ID':<8}{'A0':>6}{'P1(rev)':>10}{'P2(odd-even)':>15}{'Union':>8}{'Vote>=2':>9}")
    summary = {}
    for qid in QUESTION_IDS:
        by = rows.get(qid, {})
        cited = {o: (by[o].get("cited_candidate_ids") or []) for o in ORDERINGS if o in by}
        agg = aggregate(cited)
        summary[qid] = {"cited": cited, **agg}
        print(f"{qid:<8}{len(cited.get('A0', [])):>6}{len(cited.get('P1', [])):>10}"
              f"{len(cited.get('P2', [])):>15}{len(agg['union']):>8}{len(agg['vote2']):>9}")
        for o in ORDERINGS:
            if o in by and by[o].get("cost_krw"):
                total_cost += by[o]["cost_krw"]

    print(f"\n총 비용: {total_cost:.2f}원 / 호출 {sum(len(v) for v in rows.values())}회")
    print("\n--- 상세(인용 ID · 판정은 원문 대조 후 사람이) ---")
    for qid in QUESTION_IDS:
        s = summary.get(qid)
        if not s:
            continue
        print(f"\n{qid}")
        for o in ORDERINGS:
            print(f"  {o:<3} {s['cited'].get(o, [])}")
        print(f"  UNION  {s['union']}")
        print(f"  VOTE>=2 {s['vote2']}  (표수: {s['counts']})")

    out = RESULTS_PATH.with_name(RESULTS_PATH.stem + "_aggregation.json")
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n→ {out}")


def _demo() -> None:
    """permute()와 aggregate() 자체 점검 — API 호출 0회."""
    items = list(range(1, 21))
    assert permute(items, "A0") == items
    assert permute(items, "P1") == list(range(20, 0, -1))
    assert permute(items, "P2") == [1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20]
    # 어떤 ordering이든 candidate 집합은 절대 변하지 않는다(추가/삭제 금지 불변식).
    for o in ORDERINGS:
        assert sorted(permute(items, o)) == items

    agg = aggregate({"A0": [], "P1": ["a", "b"], "P2": ["b", "c"]})
    assert agg["union"] == ["a", "b", "c"]
    assert agg["vote2"] == ["b"]  # b만 2회
    agg2 = aggregate({"A0": ["x", "x"], "P1": [], "P2": []})
    assert agg2["vote2"] == [] and agg2["union"] == ["x"]  # 한 호출 내 중복은 1표

    seq = _call_sequence()
    assert len(seq) == 15 and len({(q, o) for q, o in seq}) == 15
    assert sorted(o for _, o in seq).count("A0") == 5


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _demo()
        print("selftest ok (API 호출 0회)")
    elif "--freeze" in sys.argv:
        freeze()
    elif "--run" in sys.argv:
        sleep_s = float(sys.argv[sys.argv.index("--sleep") + 1]) if "--sleep" in sys.argv else 0.0
        run(sleep_s)
    elif "--analyze" in sys.argv:
        analyze()
    else:
        print(__doc__)
