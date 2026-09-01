"""조건부 추천 질의에 answer_policy.md §3의 ①(전제 조건)·④(확인이 필요한 항목)를
코드로 부착한다.

왜 프롬프트가 아니라 코드인가 (docs/decisions.md #59):
  §2-마·§3·§1-1은 "조건을 먼저 제시하고, 역질문을 첫 답변에 함께 담는다"를 요구하는데,
  system 메시지로 이 행동을 지시한 A/B에서 목표 효과가 8회 중 0회였다. 모델 순응도에
  의존하지 않는 유일한 방법이 코드 조립이고, 프로젝트 지침도 "단정 추천 차단(지표 7)"을
  CLOVA가 해주지 않는 직접 구현 항목으로 분류한다.

무엇을 하지 않는가:
  - 모델이 쓴 본문은 한 글자도 고치지 않는다(사실 진술 재작성 금지).
  - 근거 태그를 만들거나 옮기지 않는다 — 이 모듈이 붙이는 문장은 전부 질문·고지이고
    사실 주장이 아니므로 인용이 필요 없다. 그래서 L0/L2 검증 이후에 실행한다.
  - SAFE_FALLBACK에는 붙이지 않는다(답변이 없는데 조건만 나열하면 §1-1 위반).
"""
from __future__ import annotations

import re

# 선택 의도 — "무엇을 고를지"를 묻는 질의. 이름이 명시된 두 상품의 사실 비교
# ("A와 B 중 총보수가 더 낮은 건?")과 구분해야 하므로 "더 ~한"류 비교급은 넣지 않고,
# 추천 동사와 최상급만 본다. 최상급은 단독으로 쓰면 "가장 일반적인 중도인출 사유"
# 같은 제도 질의까지 잡으므로 상품 축 단어와 근접할 때만 인정한다.
_RECOMMEND_RE = re.compile(r"추천|골라|고르|고를")
_SUPERLATIVE_RE = re.compile(r"(가장|제일|최고)[^.?!]{0,20}(펀드|상품|수익률|보수|등급|것|걸)")

# 계좌 종류가 질의에 이미 나왔으면 그 항목만 묻지 않는다. 나머지 4개는 "안정적",
# "수수료 낮은" 같은 상대적 표현이 있어도 그대로 묻는다 — 그 표현 자체가 기준이
# 아니라서, 기준을 확인하는 것이 §2-마가 요구하는 행동이기 때문이다.
_ACCOUNT_RE = re.compile(r"연금저축|IRP|DC형|DC |확정기여|DB형|확정급여")

_PREAMBLE = (
    "아래 답변은 질의에 명시되지 않은 조건(위험 성향·투자 기간·비용 기준 등)을 "
    "특정하지 않은 상태에서, 보유 데이터로 확인 가능한 범위만 정리한 것입니다. "
    "특정 상품을 권유하는 것이 아니며, 조건이 달라지면 결론도 달라집니다."
)

_CHECKLIST_HEADER = (
    "확인이 필요한 항목 — 아래를 알려주시면 조건에 맞는 후보로 좁혀 다시 안내드릴 수 있습니다."
)

_ACCOUNT_QUESTION = "어느 계좌에 편입할 상품인가요? (연금저축 / IRP / DC)"

_QUESTIONS = (
    "감수 가능한 위험 수준은 어느 정도인가요? (예: 위험등급 3등급 이하)",
    "예상 투자 기간 또는 연금 수령 시점은 언제인가요?",
    "총보수(수수료)는 어느 수준까지 허용 가능한가요? (예: 연 0.5% 이하)",
    "운용하실 금액 규모는 대략 어느 정도인가요?",
)


def is_selection_query(question: str) -> bool:
    """상품 선택·추천을 요청하는 질의인지 판정. 이름이 특정된 상품들의 사실 비교는
    제외한다(그건 §2-라 상품 비교이고, 조건을 되물으면 요구사항 초과가 된다)."""
    return bool(_RECOMMEND_RE.search(question) or _SUPERLATIVE_RE.search(question))


def clarification_block(question: str) -> str:
    """§3-④ 확인 항목 블록. 질의에 이미 나온 계좌 종류는 되묻지 않는다."""
    questions = list(_QUESTIONS)
    if not _ACCOUNT_RE.search(question):
        questions.append(_ACCOUNT_QUESTION)
    bullets = "\n".join(f"- {q}" for q in questions)
    return f"**{_CHECKLIST_HEADER}**\n{bullets}"


def apply_conditional_scaffold(question: str, answer: str) -> tuple[str, bool]:
    """선택 질의면 답변 앞뒤에 §3의 ①·④를 붙인다.

    Returns:
        (최종 답변, 부착 여부). 부착 여부는 think_trace에 기록해 "코드가 붙인 것"과
        "모델이 쓴 것"을 구분할 수 있게 한다.
    """
    if not is_selection_query(question):
        return answer, False
    return f"{_PREAMBLE}\n\n{answer}\n\n{clarification_block(question)}", True


def _demo() -> None:
    # 발동: 추천 요청
    assert is_selection_query("좋은 연금저축펀드 하나 추천해주세요.")
    assert is_selection_query("은퇴를 준비 중인 60대인데 연금 상품을 어떻게 골라야 하나요?")
    # 발동: 최상급 + 상품 축 단어
    assert is_selection_query("IRP에 편입 가능한 펀드 중에 수익률이 가장 높은 걸로 알려주세요.")

    # 미발동: 이름이 특정된 두 상품의 사실 비교(§2-라) — 조건을 되물으면 요구사항 초과
    assert not is_selection_query("A증권자투자신탁이랑 B증권자투자신탁 중에 총보수가 더 낮은 건 어느 쪽인가요?")
    assert not is_selection_query("스팍스한국엄선투자증권자투자신탁이랑 에셋플러스 중에 위험등급이 더 낮은 쪽은?")
    # 미발동: 열거형 제도 질의("어떤 게 있나요"는 선택 요청이 아니다)
    assert not is_selection_query("퇴직연금 중도인출이 가능한 사유가 어떤 게 있나요?")
    # 미발동: 최상급이지만 상품 축과 무관한 제도 질의
    assert not is_selection_query("중도인출 사유 중 가장 일반적인 경우는 언제 인정되나요?")

    # 계좌 종류가 이미 나오면 그 항목은 묻지 않는다
    assert _ACCOUNT_QUESTION not in clarification_block("좋은 연금저축펀드 추천해주세요")
    assert _ACCOUNT_QUESTION in clarification_block("수익률 가장 높은 펀드 추천해주세요")

    # 부착 결과: 원문 보존 + 앞뒤로만 추가 + 역질문("?") 포함
    body = "브이아이 스마일 증권 모투자신탁의 총보수는 <R2_X.pdf>0.282%</R2_X.pdf>입니다."
    out, applied = apply_conditional_scaffold("채권형 펀드로 추천해주세요.", body)
    assert applied and body in out and "?" in out
    assert out.startswith(_PREAMBLE) and out.rstrip().endswith(_ACCOUNT_QUESTION)
    # 인용 태그를 새로 만들거나 없애지 않는다(L2 불변식 — 검증 이후 실행 전제)
    assert out.count("<R2_X.pdf>") == 1 and out.count("</R2_X.pdf>") == 1

    # 선택 질의가 아니면 원문 그대로
    out, applied = apply_conditional_scaffold("DC형과 DB형의 차이가 뭔가요?", body)
    assert out == body and applied is False


if __name__ == "__main__":
    _demo()
    print("ok")
