"""toolChoice A/B 재실험 — 1단계: frozen finalize payload 캡처 전용.

docs/decisions.md #50이 지적한 설계 결함(payload를 재사용하지 않고 T-001 pipeline을
8회 재실행해 HCX upstream 비결정성이 독립변수(toolChoice)와 뒤섞여 들어감)을 피하기
위한 재설계다. T-027 pipeline을 실행하다가 finalize 요청이 "만들어지는" 순간(실제
finalize API 호출 직전)에 그 request body를 파일에 저장하고, 저장 즉시 예외를 던져
pipeline을 중단한다 — 이번 단계에서는 finalize API를 실제로 호출하지 않는다(비용 절감
+ upstream 비결정성 원천 차단). A/B 비교는 2단계(toolchoice_ab_compare.py)가 이
파일에 저장된 동일 payload로만 수행한다.

⚠️ 이 스크립트는 준비용이며 이번 라운드(docs/decisions.md #50/#51)에는 실행하지
않는다. 429가 풀린 뒤 지시받아 실행한다.

시도 상한: 최대 3회(MAX_ATTEMPTS). 3회 내 finalize가 트리거되지 않으면
payload_capture_failed로 종료하고, 상한을 늘리지 않는다(사전 지시).

실행(향후): python scripts/experiments/capture_finalize_payload.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
import generate.rag_reasoning as rag_reasoning  # noqa: E402
from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402

# T-027(tests/testset.jsonl) — 1번째 시도에서 즉시 finalize가 트리거됐던 문항([[50]] 실측).
QUESTION = (
    "스팍스한국엄선투자증권자투자신탁이랑 에셋플러스 코리아 리치투게더 연금 증권 "
    "자투자신탁 중에 위험등급이 더 낮은(안전한) 쪽은 어디인가요?"
)
OUT_PATH = ROOT / "tests" / "results" / "toolchoice_frozen_payload.json"
MAX_ATTEMPTS = 3


class PayloadCaptured(Exception):
    """finalize payload를 확보했으니 pipeline을 더 진행하지 말라는 신호(정상 종료 경로)."""


def _capturing_finalize_answer(messages: list[dict], tools: list[dict], max_tokens: int):
    """generate.rag_reasoning._finalize_answer를 대체하는 monkeypatch.

    production의 _finalize_answer와 완전히 동일한 방식으로 finalize_messages를
    조립하되, 실제 API(clova.client.rag_reasoning)는 호출하지 않는다 — request body만
    파일에 저장하고 즉시 PayloadCaptured를 던진다. Authorization/API key는 이 dict에
    애초에 포함되지 않는다(client.py가 헤더 생성 시에만 별도로 붙임 — build_headers()).
    """
    finalize_messages = messages + [{"role": "user", "content": rag_reasoning.FINALIZE_INSTRUCTION}]
    payload = {
        "messages": finalize_messages,
        "tools": tools,
        "toolChoice": "none",  # production 경로가 실제로 쓰는 값 — 캡처 시점 그대로 기록
        "maxTokens": max_tokens,
        "temperature": 0.5,  # clova.client.rag_reasoning 기본값(_finalize_answer가 override 안 함)
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    raise PayloadCaptured(f"finalize payload 저장 완료 → {OUT_PATH}")


def main() -> None:
    if OUT_PATH.exists():
        print(f"이미 캡처된 payload가 있습니다: {OUT_PATH}")
        print("재캡처하려면 이 파일을 지우고 다시 실행하세요.")
        return

    guide_resources = load_resources("guide")
    product_resources = try_load_product_resources()

    original = rag_reasoning._finalize_answer
    rag_reasoning._finalize_answer = _capturing_finalize_answer
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            print(f"[시도 {attempt}/{MAX_ATTEMPTS}] T-027 pipeline 실행...")
            try:
                run_pipeline(QUESTION, guide_resources, product_resources)
            except PayloadCaptured as e:
                print(f"  성공: {e}")
                return
            except Exception as e:  # noqa: BLE001 — 이번 시도만 실패 처리, 다음 시도로 넘어간다(평가 중 크래시 방지 원칙과 동일)
                print(f"  이번 시도 실패(오류): {e}")
                continue
            else:
                print("  이번 시도는 finalize 없이 정상 종료됨(tool을 안 부르거나 answer가 바로 나옴) — 재시도")

        print(f"payload_capture_failed — {MAX_ATTEMPTS}회 내 finalize payload를 확보하지 못했습니다.")
        print("→ 실험을 실행하지 않습니다. 시도 상한을 늘리지 마세요(사전 지시).")
    finally:
        rag_reasoning._finalize_answer = original


if __name__ == "__main__":
    main()
