"""T-014 frozen generation 진단 — retrieval은 재실행하지 않고 generation만 반복한다.

배경(docs/decisions_summary.md, #70):
  P2 채택 후 T-014는 정답 근거(doc55.docx#c2 "…디폴트옵션을 지정하지 않은 경우
  현금성자산으로 운용되며…")를 검색·리랭킹·인용까지 확보했는데도, 최종 답변은
  "사전에 지정한 디폴트옵션으로 자동매수"(질문과 다른 케이스)를 반복한다.

  ⚠️ 연구노트 §1-2가 지목한 정답 청크(doc29.xlsx#c24)는 이번 실행에서 하이브리드
  후보 17위까지는 올라왔으나 리랭커가 인용하지 않아 generation에 도달하지 않았다.
  generation 계층 진단에서 쓸 수 있는 정답 근거는 doc55.docx#c2뿐이다.

이 스크립트는 실패 계층을 셋 중 하나로 격리한다.
  A. LLM run-to-run 비결정성
  B. retrieved-context order bias
  C. systematic evidence-utilization bias

방법:
  최신 게이트 로그(tests/results/20260902_p2_full_gate.jsonl)의 T-014 레코드에서
  generation 단계 payload를 복원한다(reconstructed — tool_call id는 로그에 남지 않아
  임의값). 검색·리랭커는 한 번도 호출하지 않는다.

  EXP1: 동일 payload(A0 = production order)로 generation만 N회 반복
  EXP2: 동일 candidate set, 순서만 변경
        P1 = 정답 근거를 맨 앞으로(나머지 상대순서 유지)
        P2 = 전체 reverse

  후보를 새로 넣거나 빼지 않는다. 순서만 바뀐다.

실행: python scripts/experiments/t014_frozen_generation.py [--repeats 3] [--build-only]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from clova.client import rag_reasoning as rag_call  # noqa: E402
from generate.rag_reasoning import GUIDE_TOOL, PRODUCT_TOOL  # noqa: E402
from retrieve.fund_lookup import LOOKUP_FUND_TOOL  # noqa: E402
from retrieve.fund_rank import RANK_FUNDS_TOOL  # noqa: E402
from verify.tag_normalize import safe_doc_id  # noqa: E402

GATE_LOG = ROOT / "tests" / "results" / "20260902_p2_full_gate.jsonl"
FROZEN = ROOT / "tests" / "frozen_t014_generation_20260902.json"
OUT = ROOT / "tests" / "results" / "20260902_t014_frozen_generation.jsonl"

# generation에 실제로 도달한 정답 근거 청크. 실험 조건(P1) 정의에만 쓴다.
# production 코드에는 들어가지 않는다.
GOLD_CHUNK = "doc55.docx#c2"

# API 호출 간 간격(초). rag_reasoning 상한은 60초당 30,000토큰(#69 헤더 실측).
# 이 payload는 호출당 약 5k 토큰이라 20초 간격이면 창의 절반도 안 쓴다.
PACE_SECONDS = 20


def build_frozen_payload() -> dict:
    """게이트 로그의 T-014 레코드에서 generation payload를 복원한다."""
    record = None
    for line in GATE_LOG.open(encoding="utf-8"):
        r = json.loads(line)
        if r.get("question_id") == "T-014":
            record = r
            break
    if record is None:
        raise SystemExit(f"{GATE_LOG}에 T-014 레코드가 없습니다.")

    steps = record["think_trace_steps"]
    if len(steps) != 1:
        raise SystemExit(f"예상과 다른 retrieval step 수: {len(steps)} (1건 가정)")
    step = steps[0]

    # production의 cited_chunks()는 search_results(하이브리드 순위순)를 필터링하므로
    # 모델이 실제로 본 순서는 리랭커 순서가 아니라 하이브리드 순위순이다.
    by_id = {d["id"]: d["doc"] for d in step["cited_documents"]}
    ordered = [cid for cid in step["hybrid_chunk_ids"] if cid in by_id]
    if len(ordered) != len(by_id):
        raise SystemExit("cited_documents가 hybrid_chunk_ids에 전부 포함되지 않습니다.")

    return {
        "note": "reconstructed from tests/results/20260902_p2_full_gate.jsonl (tool_call id는 임의값)",
        "question": record["question"],
        "tool_name": "search_guide",
        "tool_query": step["query"],
        # 모델에게 전달된 순서 그대로(A0). 원소는 이후 순열에서도 추가·삭제되지 않는다.
        "search_result": [{"id": safe_doc_id(cid), "doc": by_id[cid]} for cid in ordered],
        "chunk_ids": ordered,
        "gold_chunk": GOLD_CHUNK,
        "generation_params": {"toolChoice": "auto", "maxTokens": 2048, "temperature": 0.5},
        "production_answer": record["answer"],
    }


def permute(search_result: list[dict], chunk_ids: list[str], ordering: str) -> list[dict]:
    """candidate set은 고정, 순서만 바꾼다."""
    if ordering == "A0":
        return list(search_result)
    if ordering == "P2_reverse":
        return list(reversed(search_result))
    if ordering == "P1_gold_first":
        gold_idx = chunk_ids.index(GOLD_CHUNK)
        rest = [d for i, d in enumerate(search_result) if i != gold_idx]
        return [search_result[gold_idx]] + rest
    raise ValueError(ordering)


def build_messages(payload: dict, search_result: list[dict]) -> list[dict]:
    """production run_rag_reasoning이 round 2에 보내는 messages를 그대로 조립한다."""
    tool_call = {
        "id": "call_t014_frozen",
        "type": "function",
        "function": {"name": payload["tool_name"], "arguments": {"query": payload["tool_query"]}},
    }
    return [
        {"role": "user", "content": payload["question"]},
        {"role": "assistant", "content": "", "toolCalls": [tool_call]},
        {
            "role": "tool",
            "toolCallId": tool_call["id"],
            "content": json.dumps({"search_result": search_result}, ensure_ascii=False),
        },
    ]


# 답변 판정 보조 — 최종 판정은 사람이 원문을 읽고 한다. 여기서는 두 상충 주장의
# 출현 여부만 기계적으로 표시한다.
GOLD_MARKERS = ("현금성자산", "대기성", "현금성 자산")
WRONG_MARKERS = ("자동매수", "자동 매수", "사전에 지정한 디폴트옵션으로")


def classify(answer: str) -> dict:
    return {
        "mentions_cash_equivalent": any(m in answer for m in GOLD_MARKERS),
        "mentions_auto_purchase": any(m in answer for m in WRONG_MARKERS),
    }


def run_condition(payload: dict, ordering: str, run_idx: int, tools: list[dict]) -> dict:
    search_result = permute(payload["search_result"], payload["chunk_ids"], ordering)
    messages = build_messages(payload, search_result)
    params = payload["generation_params"]
    t0 = time.time()
    result = rag_call(
        messages,
        tools,
        tool_choice=params["toolChoice"],
        max_tokens=params["maxTokens"],
        temperature=params["temperature"],
    )
    latency = round(time.time() - t0, 2)
    row = {
        "ordering": ordering,
        "run": run_idx,
        "doc_order": [d["id"] for d in search_result],
        "answer": result.content,
        "tool_calls": [c["function"]["name"] for c in result.tool_calls],
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "latency_s": latency,
        # rag_reasoning 단가: input 2.5원 / output 10원 (1,000토큰, 프로젝트 지침)
        "cost_krw": round(result.input_tokens / 1000 * 2.5 + result.output_tokens / 1000 * 10, 2),
    }
    row.update(classify(result.content))
    return row


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=3, help="EXP1 동일입력 반복 횟수")
    ap.add_argument("--build-only", action="store_true", help="payload만 만들고 API는 호출하지 않음")
    args = ap.parse_args()

    payload = build_frozen_payload()
    FROZEN.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"frozen payload 저장 → {FROZEN}")
    print(f"  candidate {len(payload['search_result'])}건, 정답 근거 {GOLD_CHUNK} 위치 "
          f"{payload['chunk_ids'].index(GOLD_CHUNK) + 1}/{len(payload['chunk_ids'])}")
    if args.build_only:
        return

    tools = [GUIDE_TOOL, PRODUCT_TOOL, LOOKUP_FUND_TOOL, RANK_FUNDS_TOOL]
    plan = [("A0", i) for i in range(1, args.repeats + 1)]
    plan += [("P1_gold_first", 1), ("P2_reverse", 1)]

    rows = []
    for n, (ordering, idx) in enumerate(plan):
        if n:
            time.sleep(PACE_SECONDS)
        print(f"[{n + 1}/{len(plan)}] {ordering} run{idx} ...", flush=True)
        try:
            row = run_condition(payload, ordering, idx, tools)
        except Exception as e:  # noqa: BLE001 — 1회 실패로 실험 전체를 버리지 않는다
            row = {"ordering": ordering, "run": idx, "error": f"{type(e).__name__}: {e}"[:300]}
        rows.append(row)
        print("  ", {k: v for k, v in row.items() if k not in ("answer", "doc_order")})

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"meta": {"generated_at": datetime.now().isoformat(timespec="seconds"),
                                     "frozen_payload": str(FROZEN.relative_to(ROOT))}},
                           ensure_ascii=False) + "\n")
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"\n결과 저장 → {OUT}")

    ok = [r for r in rows if "error" not in r]
    total_cost = sum(r["cost_krw"] for r in ok)
    print(f"성공 {len(ok)}/{len(rows)} · 총 비용 {total_cost:.2f}원")
    for r in ok:
        print(f"  {r['ordering']:>14} run{r['run']}  현금성자산={r['mentions_cash_equivalent']}  "
              f"자동매수={r['mentions_auto_purchase']}")


if __name__ == "__main__":
    main()
