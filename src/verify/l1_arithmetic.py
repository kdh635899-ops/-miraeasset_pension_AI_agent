"""L1 검증 — 답변 속 산술 계산식을 재검증하고, 불일치 시 태그 밖에 계산 근거를 덧붙인다.

계기 (docs/decisions.md #12·#13): 근거 문서(doc41.docx#c1) 자체의 산술 오타
("148만 5천만원")가 인용 태그를 타고 최종 답변까지 그대로 전파됐다.
check_arithmetic()으로 탐지는 되므로, 여기서는 (b)안 — 원문 표기는 그대로 두고
<doc-id> 태그 바깥에 "계산식 = 결과" 형태의 정정 근거만 덧붙인다.

문구는 원문을 "틀렸다"고 단정하지 않는다. 단위 표기 방식일 가능성을 배제할 수
없고, 부정 표현은 근거 문서를 훼손하는 인상을 주기 때문에 계산식과 결과만 제시한다.
unverifiable(애매한 표기)은 오탐 방지를 위해 그대로 둔다.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from verify.arithmetic import check_arithmetic  # noqa: E402
from verify.tag_normalize import TAG_RE  # noqa: E402


@dataclass
class ArithmeticAnnotation:
    """think_trace 재료 — 어떤 계산을 검증해서 어떤 근거를 덧붙였는지."""
    tag: str
    expression: str
    base_text: str
    percent_text: str
    claimed_krw: int
    computed_krw: int
    inserted_text: str


def _annotation_text(check) -> str:
    return f" ({check.base_text} × {check.percent_text} = {check.computed_krw:,}원 기준)"


def annotate_arithmetic(answer: str) -> tuple[str, list[ArithmeticAnnotation]]:
    """<doc-id> 태그 안 계산식을 재검증해 불일치 시 태그 바로 뒤에 계산 근거를 붙인다."""
    insertions: list[tuple[int, str]] = []  # (원문 기준 삽입 위치, 삽입 텍스트)
    annotations: list[ArithmeticAnnotation] = []

    for m in TAG_RE.finditer(answer):
        tag_name, content = m.group(1), m.group(2)
        for check in check_arithmetic(content):
            if check.status != "mismatch":
                continue
            text = _annotation_text(check)
            insertions.append((m.end(), text))  # m.end() = 태그 바깥, 문장 직후
            annotations.append(ArithmeticAnnotation(
                tag=tag_name,
                expression=check.expression,
                base_text=check.base_text,
                percent_text=check.percent_text,
                claimed_krw=check.claimed_krw,
                computed_krw=check.computed_krw,
                inserted_text=text,
            ))

    if not insertions:
        return answer, []

    # 뒤에서부터 삽입해야 앞쪽 삽입이 뒤쪽 위치(오프셋)를 어긋나게 하지 않는다
    result = answer
    for pos, text in sorted(insertions, key=lambda x: x[0], reverse=True):
        result = result[:pos] + text + result[pos:]

    return result, annotations


def _demo() -> None:
    bad = (
        "세액공제 납입한도인 연900만원까지 납입하면 최대 "
        "<doc41.docx>148만 5천만원(=900만원 x 16.5%) 세금을 줄일 수 있습니다.</doc41.docx>"
    )
    annotated, annotations = annotate_arithmetic(bad)
    assert len(annotations) == 1
    assert annotations[0].computed_krw == 1_485_000
    assert "(900만원 × 16.5% = 1,485,000원 기준)" in annotated
    assert annotated.index("</doc41.docx>") < annotated.index("(900만원 × 16.5%")
    assert "148만 5천만원" in annotated  # 원문 값은 그대로 유지(단정하지 않음)

    good = "<doc41.docx>900만원의 16.5%는 148만 5천원입니다.</doc41.docx>"
    annotated_good, annotations_good = annotate_arithmetic(good)
    assert annotated_good == good
    assert annotations_good == []

    vague = "<doc1>세액공제는 대략 150만원 정도입니다.</doc1>"
    annotated_vague, annotations_vague = annotate_arithmetic(vague)
    assert annotated_vague == vague
    assert annotations_vague == []

    print("ok")


if __name__ == "__main__":
    _demo()
