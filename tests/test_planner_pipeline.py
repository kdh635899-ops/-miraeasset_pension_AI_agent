"""Answer Planner v1 [8] Execution Router — pipeline 분기 오프라인 검증 (API 0회).

run_rag_reasoning()과 검색 도구를 가짜로 갈아끼워, run_pipeline()의 라우터 세 갈래가
실제로 어떤 답변을 내는지 확인한다. 라이브 게이트에서만 밟히는 경로(잘림·L2 실패)를
크레딧 없이 재현하는 것이 목적이다.

  MODE C  plan 없음                     → 기존 동작 그대로
  MODE B  plan 있고 HCX 답변 살아있음      → HCX 답변 유지 (+ 누락 claim만 부착)
  MODE A  plan 있고 HCX 답변 폐기됨        → 결정론 렌더로 대체, HCX 생성 0회

실행: python tests/test_planner_pipeline.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)

import pipeline as P  # noqa: E402
from generate.rag_reasoning import RagReasoningOutcome  # noqa: E402
from verify import SAFE_FALLBACK  # noqa: E402

# 실제 코퍼스의 스키마 예외 상품(조건→값 dict를 가진 유일한 건). 펀드명·question_id가
# 아니라 "조건→값 dict"라는 스키마 형태가 활성화 조건이므로, 여기서는 그 형태를 실제로
# 들고 있는 ISIN을 evidence로 넣어 파이프라인 배선을 검증한다.
ISIN = "KR5147430065"
CHUNK = f"R2_{ISIN}.pdf#exact"
SOURCE = f"R2_{ISIN}.pdf"
QUESTION = "이 상품 위험등급이 어떻게 되나요?"


class _FakeResources:
    """검색 함수를 전부 대체하므로 인덱스 내용은 쓰이지 않는다 — index_name만 있으면 된다."""
    index_name = "product"


def _install(monkey: dict, outcome: RagReasoningOutcome) -> None:
    """run_rag_reasoning을 가로채, production과 같은 순서(도구 실행 → contract_fn 1회
    주입)를 재현한 뒤 미리 정한 outcome을 돌려준다."""
    def fake_run(question, search_fns, tools=None, max_tokens=2048,
                 system_prompt=None, contract_fn=None):
        search_fns["lookup_fund"](question)          # all_cited / retrieval_steps 채우기
        monkey["instruction"] = (
            contract_fn([CHUNK]) if contract_fn is not None else None)
        return outcome

    P.run_rag_reasoning = fake_run
    P.lookup_fund = lambda q: (
        [{"chunk_id": CHUNK, "text": "위험등급 4등급(운용전환일 이후 5등급)"}], [])
    P.rank_funds = lambda q: ([], [])
    P.reset_usage = lambda: None
    P.start_request = lambda: None
    P.get_usage = lambda: {}
    P.estimate_cost = lambda u: {"total": 0.0}


def _outcome(answer: str, *, truncated: bool = False) -> RagReasoningOutcome:
    return RagReasoningOutcome(
        answer=answer, thinking_content=None, tool_call_log=[], rounds_used=1,
        input_tokens=0, output_tokens=0, total_tokens=0, truncated=truncated,
        retry_note="응답 잘림 감지 → 재시도 소진" if truncated else None,
        failure_reason="truncated" if truncated else None,
    )


def _run(outcome: RagReasoningOutcome, question: str = QUESTION):
    monkey: dict = {}
    _install(monkey, outcome)
    return P.run_pipeline(question, _FakeResources(), None), monkey


def test_mode_a_replaces_safe_fallback_on_truncation():
    """T-024 production 실패 경로: 잘림 판정으로 답변이 폐기된 자리."""
    result, _ = _run(_outcome("", truncated=True))
    assert result.answer != SAFE_FALLBACK, "MODE A가 SAFE_FALLBACK을 대체하지 못했다"
    assert "4등급" in result.answer and "5등급" in result.answer
    assert f"<{SOURCE}>" in result.answer and f"</{SOURCE}>" in result.answer
    assert result.failure_reason is None
    assert "MODE_A" in result.verify_summary
    print("  MODE A(잘림 복구):", result.answer.replace("\n", " ")[:90])


def test_mode_a_replaces_safe_fallback_on_l2_failure():
    """L2 실패(allowlist 밖 인용)로 답변이 폐기된 자리 — T-024의 두 번째 실패 층."""
    result, _ = _run(_outcome("위험등급은 <4등급>입니다."))
    assert result.answer != SAFE_FALLBACK
    assert "4등급" in result.answer and "5등급" in result.answer
    assert "MODE_A" in result.verify_summary
    print("  MODE A(L2 복구):", result.answer.replace("\n", " ")[:90])


def test_mode_b_keeps_full_hcx_answer_untouched():
    """HCX가 두 claim을 다 쓴 경우 — 코드가 답변에 손대지 않는다."""
    hcx = (f"<{SOURCE}>운용전환일 이전에는 4등급</{SOURCE}>이고, "
           f"<{SOURCE}>운용전환일 이후에는 5등급</{SOURCE}>입니다.")
    result, monkey = _run(_outcome(hcx))
    assert result.answer == hcx, "MODE B에서 완전한 답변이 변형됐다"
    assert "MODE_B(contract_constrained_hcx) required_claims 2/2" in result.verify_summary
    assert "덧붙여" not in result.answer
    # MODE B 지시문이 실제로 주입됐다(API 호출 수는 늘지 않는다 — 기존 messages에 1건 추가)
    assert monkey["instruction"] and "4등급" in monkey["instruction"]
    print("  MODE B(무변형):", result.verify_summary[-60:])


def test_mode_b_appends_only_missing_claim():
    """조건 collapse — 살아있는 답변은 유지하고 빠진 claim만 결정론적으로 부착한다."""
    hcx = f"<{SOURCE}>이 상품의 위험등급은 운용전환일 이전 기준 4등급</{SOURCE}>입니다."
    result, _ = _run(_outcome(hcx))
    assert result.answer.startswith(hcx), "기존 답변 본문이 보존되지 않았다"
    assert "5등급" in result.answer and "운용전환일 이후" in result.answer
    assert "required_claims 1/2" in result.verify_summary
    assert "부착" in result.verify_summary
    print("  MODE B+부착:", result.answer.replace("\n", " ")[-70:])


def test_mode_c_untouched_when_plan_absent():
    """지원 유형이 아닌 질의 — Planner는 아무것도 하지 않는다(432a10 동작 그대로)."""
    hcx = f"<{SOURCE}>총보수는 연 0.95%</{SOURCE}>입니다."
    result, monkey = _run(_outcome(hcx), question="이 상품 총보수가 얼마인가요?")
    assert result.answer == hcx
    assert monkey["instruction"] is None, "지원 유형이 아닌데 지시문이 주입됐다"
    assert "Answer Planner" not in result.verify_summary
    print("  MODE C(미개입):", result.verify_summary[:60])


def test_mode_c_safe_fallback_still_reachable():
    """plan이 없으면 SAFE_FALLBACK 경로가 그대로 살아 있어야 한다(안전성 회귀 방지)."""
    result, _ = _run(_outcome("", truncated=True), question="이 상품 총보수가 얼마인가요?")
    assert result.answer == SAFE_FALLBACK
    assert result.failure_reason == "truncated"
    print("  MODE C(SAFE_FALLBACK 유지): OK")


if __name__ == "__main__":
    for fn in [
        test_mode_a_replaces_safe_fallback_on_truncation,
        test_mode_a_replaces_safe_fallback_on_l2_failure,
        test_mode_b_keeps_full_hcx_answer_untouched,
        test_mode_b_appends_only_missing_claim,
        test_mode_c_untouched_when_plan_absent,
        test_mode_c_safe_fallback_still_reachable,
    ]:
        print(f"[{fn.__name__}]")
        fn()
    print("\nok — 라우터 6분기 PASS (API 0회)")
