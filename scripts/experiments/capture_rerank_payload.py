"""maxTokens A/B 실험 — 1단계: T-012 round1 reranker payload를 실제 API 호출 전에 캡처.

docs/decisions.md #53의 "다음 단계"를 준비하는 스크립트. #51(capture_finalize_payload.py)과
동일한 패턴 — T-012 pipeline을 실행하다가 reranker 호출이 "만들어지는" 순간(실제
clova.client.rerank() 호출 직전)에 그 인자(query/documents/maxTokens)를 파일에 저장하고,
저장 즉시 예외를 던져 pipeline을 중단한다. round1의 reranker 호출 자체는 이 스크립트로는
실행되지 않는다(비용 0) — 다만 round1에 도달하려면 RAG Reasoning이 search_guide tool을
호출하겠다고 판단하는 실제 API 호출 1회는 필요하다(finalize payload 캡처와 동일한 구조).

⚠️ 이 스크립트는 준비용이며 이번 라운드(docs/decisions.md #53)에는 실행하지 않는다.
지시받은 뒤에만 실행한다.

시도 상한: 최대 3회(MAX_ATTEMPTS). 3회 내 round1 reranker 호출이 트리거되지 않으면
payload_capture_failed로 종료하고, 상한을 늘리지 않는다([[51]]과 동일 원칙).

실행(향후): python scripts/experiments/capture_rerank_payload.py
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
import retrieve.rerank as rerank_module  # noqa: E402
from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402

# T-012(tests/testset.jsonl) — round1에서 doc55 "의무이전" 청크가 reranker input에
# 도달하는 것이 docs/decisions.md #53으로 확정된 문항.
QUESTION = "DC형 가입자인데 퇴직하면 IRP로 옮겨야 하나요? 옮기면 세액공제는 어떻게 되나요?"
OUT_PATH = ROOT / "tests" / "results" / "rerank_live_frozen_payload_round1.json"
MAX_ATTEMPTS = 3


class PayloadCaptured(Exception):
    """round1 reranker payload를 확보했으니 pipeline을 더 진행하지 말라는 신호(정상 종료 경로)."""


def _capturing_rerank_call(query: str, documents: list[dict], max_tokens: int = 1024):
    """retrieve.rerank._rerank_call(=clova.client.rerank)을 대체하는 monkeypatch.

    rerank_search_results()가 build_documents()로 토큰예산 절단까지 마친 뒤 넘기는
    실제 인자를 그대로 가로챈다 — 이 함수 자체가 "실제 API 호출 지점"이므로 여기서
    멈추면 reranker 비용은 전혀 발생하지 않는다. Authorization/API key는 이 인자들에
    애초에 포함되지 않는다(client.py가 헤더 생성 시에만 별도로 붙임 — build_headers()).
    """
    payload = {
        "evidence_level": "live_frozen_payload",
        "round": 1,
        "query": query,
        "documents": documents,
        "maxTokens": max_tokens,  # production 경로가 실제로 쓰는 값(rerank_search_results 기본 1024) 그대로 기록
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    raise PayloadCaptured(f"round1 reranker payload 저장 완료 → {OUT_PATH}")


def main() -> None:
    if OUT_PATH.exists():
        print(f"이미 캡처된 payload가 있습니다: {OUT_PATH}")
        print("재캡처하려면 이 파일을 지우고 다시 실행하세요.")
        return

    guide_resources = load_resources("guide")
    product_resources = try_load_product_resources()

    original = rerank_module._rerank_call
    rerank_module._rerank_call = _capturing_rerank_call
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            print(f"[시도 {attempt}/{MAX_ATTEMPTS}] T-012 pipeline 실행...")
            try:
                run_pipeline(QUESTION, guide_resources, product_resources)
            except PayloadCaptured as e:
                print(f"  성공: {e}")
                return
            except Exception as e:  # noqa: BLE001 — 이번 시도만 실패 처리, 다음 시도로 넘어간다(평가 중 크래시 방지 원칙과 동일)
                print(f"  이번 시도 실패(오류): {e}")
                continue
            else:
                print("  이번 시도는 round1 reranker 호출 없이 정상 종료됨 — 재시도")

        print(f"payload_capture_failed — {MAX_ATTEMPTS}회 내 round1 reranker payload를 확보하지 못했습니다.")
        print("→ 실험을 실행하지 않습니다. 시도 상한을 늘리지 마세요(사전 지시).")
    finally:
        rerank_module._rerank_call = original


if __name__ == "__main__":
    main()
