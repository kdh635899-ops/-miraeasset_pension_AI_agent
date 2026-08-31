"""maxTokens A/B 실험 — 0단계: 저장 로그만으로 reranker payload 재구성 가능성 확인.

docs/decisions.md #53의 다음 단계("round1/2의 동일 query+documents 페이로드를 고정")를
준비하는 스크립트. #51의 원칙(payload를 실제 API 호출 없이 먼저 확보)을 그대로 따르되,
이번에는 살아있는 pipeline을 실행하지 않고 **이미 저장된 로그**(think_trace_steps의
hybrid_chunk_ids)와 **현재 chunks.jsonl**만으로 재구성을 시도한다. API 호출 0회
(FAISS/BM25 인덱스 로드도 로컬 파일 읽기일 뿐, 네트워크 호출 없음).

⚠️ 이 결과물은 `historical_reconstructed_payload`다 — 2차 benchmark
(`tests/results/20260827_204052.jsonl`) 실행 당시 리랭커에 실제로 전달된 request body와
**byte-level 동일성을 주장하지 않는다**. chunks.jsonl의 mtime이 두 benchmark 실행
시각보다 이전이라는 정황(아래 출력 참고)은 "실행 후 재생성되지 않았다"는 전제를
뒷받침하지만, git 이력 미추적이라 mtime만으로는 검증 불가하다는 한계는
docs/decisions.md #53에 이미 기록돼 있다 — 이 한계를 그대로 승계한다.

재구성 절차(round마다):
  1. 저장 로그에서 T-012의 해당 round query + hybrid_chunk_ids를 읽는다.
  2. chunks.jsonl(load_resources("guide").chunks)에서 각 chunk_id의 현재 text를 찾는다.
  3. retrieve.rerank.build_documents()(production 코드 그대로, 재구현 안 함)에 통과시켜
     documents를 만들고 dropped_count가 로그와 같은 0인지 대조한다.

실행: python scripts/experiments/reconstruct_rerank_payload.py
자체 점검(API 호출 0회): python scripts/experiments/reconstruct_rerank_payload.py --selftest
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from retrieve.rerank import build_documents  # noqa: E402 — production 로직 재사용(재구현 금지)
from retrieve.search import load_resources  # noqa: E402

SOURCE_LOG = ROOT / "tests" / "results" / "20260827_204052.jsonl"  # 2차 benchmark ([[53]] 기준)
CHUNKS_PATH = ROOT / "data" / "chunks" / "chunks.jsonl"
QUESTION_ID = "T-012"
ROUNDS = (1, 2)  # T-012 round1·2 — round3(doc41 5건 인용 성공)은 대조군이라 재구성 대상 아님
OUT_TEMPLATE = "rerank_historical_reconstructed_round{round}.json"


def _load_t012_steps() -> list[dict]:
    with SOURCE_LOG.open(encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("question_id") == QUESTION_ID:
                return rec["think_trace_steps"]
    raise ValueError(f"{QUESTION_ID}를 {SOURCE_LOG}에서 찾지 못했습니다.")


def reconstruct_round(round_num: int, step: dict, guide_resources) -> dict:
    """step(think_trace_steps 원소) 하나를 historical_reconstructed_payload로 변환한다."""
    query = step["query"]
    chunk_ids = step["hybrid_chunk_ids"]
    search_results = [
        {"chunk_id": cid, "text": guide_resources.chunks[cid]["text"]} for cid in chunk_ids
    ]
    documents, dropped = build_documents(search_results)

    if dropped != step["dropped_count"]:
        raise AssertionError(
            f"round{round_num}: 재구성된 dropped_count({dropped}) != 로그값({step['dropped_count']}) "
            "— chunks.jsonl이 로그 시점과 달라졌을 가능성. 재구성을 신뢰할 수 없다."
        )
    if [d["id"] for d in documents] != chunk_ids:
        raise AssertionError(f"round{round_num}: 재구성된 문서 순서가 로그의 hybrid_chunk_ids와 다릅니다.")

    return {
        "evidence_level": "historical_reconstructed_payload",
        "round": round_num,
        "query": query,
        "documents": documents,
        "maxTokens": 1024,  # production 기본값(rerank.py의 rerank_search_results 기본 인자) — 로그에 저장 안 됨, 코드 대조로 확정
        "reconstructed_at": datetime.now(timezone.utc).isoformat(),
        "source_log": str(SOURCE_LOG.relative_to(ROOT)),
        "chunks_source": str(CHUNKS_PATH.relative_to(ROOT)),
        "caveats": [
            "2차 benchmark 실행 이후 chunks.jsonl이 재생성되지 않았다는 전제는 mtime 정황(아래 출력)으로만 "
            "뒷받침되며 byte-level 동일성은 검증 불가 (docs/decisions.md #53에 이미 기록된 한계).",
            "이 payload는 저장된 chunk_id 순서 + 현재 chunks.jsonl 텍스트로 재구성한 것이지, "
            "당시 실제 전송된 request body를 캡처한 것이 아니다.",
        ],
    }


def main() -> None:
    steps = _load_t012_steps()
    guide_resources = load_resources("guide")

    log_mtime = datetime.fromtimestamp(SOURCE_LOG.stat().st_mtime)
    chunks_mtime = datetime.fromtimestamp(CHUNKS_PATH.stat().st_mtime)
    print(f"chunks.jsonl mtime : {chunks_mtime}")
    print(f"2차 benchmark mtime : {log_mtime}")
    if chunks_mtime < log_mtime:
        print("→ chunks.jsonl이 benchmark 실행보다 먼저 만들어짐(재생성 안 됐다는 전제와 정합적, 증명은 아님).")
    else:
        print("→ 경고: chunks.jsonl이 benchmark 실행보다 나중에 수정됨 — 재구성 신뢰도 낮음.")

    out_dir = ROOT / "tests" / "results"
    for round_num in ROUNDS:
        step = steps[round_num - 1]
        payload = reconstruct_round(round_num, step, guide_resources)
        out_path = out_dir / OUT_TEMPLATE.format(round=round_num)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"round{round_num}: 재구성 성공 (documents={len(payload['documents'])}개, dropped=0 대조 일치) → {out_path}")

    print("\n결론: 저장 로그(hybrid_chunk_ids) + 현재 chunks.jsonl만으로 historical_reconstructed_payload 재구성 가능.")
    print("단, byte-level 동일성은 주장하지 않음 — 깨끗한 인과 A/B가 필요하면 live_frozen_payload(캡처 필요)를 우선한다.")


def _demo() -> None:
    """reconstruct_round()의 정합성 검증 로직 자체 점검 — API/파일 접근 없이 실행 가능(0회)."""
    class _FakeResources:
        chunks = {"a": {"text": "hello"}, "b": {"text": "world"}}

    step = {"query": "q", "hybrid_chunk_ids": ["a", "b"], "dropped_count": 0}
    result = reconstruct_round(1, step, _FakeResources())
    assert result["documents"] == [{"id": "a", "doc": "hello"}, {"id": "b", "doc": "world"}]
    assert result["evidence_level"] == "historical_reconstructed_payload"

    try:
        reconstruct_round(1, {**step, "dropped_count": 1}, _FakeResources())
    except AssertionError:
        pass
    else:
        raise AssertionError("dropped_count 불일치를 탐지하지 못함")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _demo()
        print("selftest ok (API 호출 0회)")
    else:
        main()
