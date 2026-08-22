"""arithmetic.py 스모크 테스트 — 실제 파이프라인 답변 텍스트로 오탐/누락 여부 확인.

실행: python scripts/test_arithmetic.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from verify.arithmetic import check_arithmetic  # noqa: E402

# 실제 파이프라인 실행 결과(질의: "연금저축이랑 IRP에 넣으면 세액공제 얼마까지 되나요? 다 합쳐서요.")
# 인용 근거 doc41.docx#c1의 오타가 그대로 옮겨진 답변 전문.
REAL_ANSWER = (
    "연금저축과 IRP는 합산해서 연1,800만원까지 입금이 가능하지만, 세액공제 받을 수 있는 "
    "납입한도는 따로 정해져 있습니다. 연금저축은 연600만원, IRP는 연금저축 납입액을 포함해서 "
    "연900만원입니다. 세액공제 납입한도인 연900만원까지 납입하면 최대 148만 5천만원"
    "(=900만원 x 16.5%) 세금을 줄일 수 있습니다."
)


def test_real_answer_flags_typo() -> None:
    checks = check_arithmetic(REAL_ANSWER)
    assert len(checks) == 1, f"계산식 1건이 탐지돼야 함, 실제 {len(checks)}건"
    c = checks[0]
    assert c.status == "mismatch", f"원문 오타를 mismatch로 탐지해야 함, 실제 {c.status}"
    assert c.base_krw == 9_000_000
    assert c.claimed_krw == 51_480_000  # 원문 오타값 그대로
    assert c.computed_krw == 1_485_000  # 코드로 재계산한 실제 정답


def test_correct_calc_passes() -> None:
    text = "900만원 납입 시 최대 148만 5천원(=900만원 x 16.5%) 세액공제를 받습니다."
    checks = check_arithmetic(text)
    assert len(checks) == 1
    assert checks[0].status == "match"


def test_no_calc_no_false_positive() -> None:
    text = "연금저축은 연600만원, IRP는 연900만원까지 세액공제 대상입니다. 소득이 낮을수록 유리합니다."
    assert check_arithmetic(text) == []


def test_vague_amount_no_false_positive() -> None:
    text = "세액공제는 대략 150만원 정도로 알려져 있고, 소득 구간에 따라 달라질 수 있습니다."
    assert check_arithmetic(text) == []


def main() -> None:
    test_real_answer_flags_typo()
    test_correct_calc_passes()
    test_no_calc_no_false_positive()
    test_vague_amount_no_false_positive()
    print("ok — 4/4 통과")


if __name__ == "__main__":
    main()
