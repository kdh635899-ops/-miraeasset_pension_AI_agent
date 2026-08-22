"""답변 속 "금액 x 퍼센트 = 금액" 계산식을 코드로 재계산해 원문 표기 오류를 탐지한다.

계기 (docs/decisions.md #12): doc41.docx#c1 원문에 "148만 5천만원(=900만원 x 16.5%)"
오타(정답 148만 5천원)가 있었고, 근거에 충실한 답변이 이를 그대로 인용했다.
RAG는 환각(근거 없는 생성)은 막아도 근거 문서 자체의 산술 오류는 못 거른다 → 이 모듈로 보완.

탐지까지만 한다. 불일치를 어떻게 처리할지(치환/주석/제거)는 이 모듈의 책임이 아니다.
오탐이 누락보다 위험하므로, 금액 표기가 애매하면 "unverifiable"로 반환하고 손대지 않는다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# 큰 단위 → 작은 단위 순. fullmatch 특성상 겹치는 접두 단위(예: "천만"과 "천")가
# 있으면 먼저 나오는 alternative가 우선 매치되므로 순서가 정확성에 직결된다.
_UNITS: list[tuple[str, int]] = [
    ("천조", 10**15), ("백조", 10**14), ("십조", 10**13), ("조", 10**12),
    ("천억", 10**11), ("백억", 10**10), ("십억", 10**9), ("억", 10**8),
    ("천만", 10**7), ("백만", 10**6), ("십만", 10**5), ("만", 10**4),
    ("천", 10**3), ("백", 10**2), ("십", 10),
]
_UNIT_MAP = dict(_UNITS)
_UNIT_ALT = "|".join(u for u, _ in _UNITS)
_TOKEN_RE = re.compile(rf"(\d[\d,]*)({_UNIT_ALT})?")

# 답변/원문 안에서 "금액" 하나를 찾는 패턴: "148만 5천원", "900만원", "1,485,000원" 등
# 공백으로 이어진 여러 단위 조각이 하나의 금액을 이룰 수 있다.
AMOUNT_RE = re.compile(rf"\d[\d,]*(?:{_UNIT_ALT})?(?:\s\d[\d,]*(?:{_UNIT_ALT})?)*\s*원")
_PERCENT = r"\d+(?:\.\d+)?\s*%"

# "결과(=기준 x 퍼센트)" — 이번 실측 사례의 정확한 형태
_CALC_PAREN_RE = re.compile(
    rf"(?P<result>{AMOUNT_RE.pattern})\s*\(\s*=\s*(?P<base>{AMOUNT_RE.pattern})"
    rf"\s*[x×*]\s*(?P<pct>{_PERCENT})\s*\)"
)
# "기준의 퍼센트는/은/인 결과" — 요청서에 명시된 변형
_CALC_OF_RE = re.compile(
    rf"(?P<base>{AMOUNT_RE.pattern})\s*의\s*(?P<pct>{_PERCENT})\s*(?:는|은|인)?\s*(?P<result>{AMOUNT_RE.pattern})"
)


def parse_krw(text: str) -> int | None:
    """'900만원'/'148만 5천원'/'1,485,000원' 형태를 원 단위 정수로 변환. 애매하면 None."""
    s = text.strip()
    if not s.endswith("원"):
        return None
    s = s[:-1].strip()
    if not s:
        return None
    tokens = s.split()
    if not any(any(u in tok for u, _ in _UNITS) for tok in tokens):
        digits = s.replace(",", "")
        return int(digits) if digits.isdigit() else None

    total = 0
    for tok in tokens:
        m = _TOKEN_RE.fullmatch(tok)
        if not m:
            return None
        num = int(m.group(1).replace(",", ""))
        unit = m.group(2)
        total += num * _UNIT_MAP[unit] if unit else num
    return total


def parse_percent(text: str) -> float | None:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", text.strip())
    return float(m.group(1)) if m else None


@dataclass
class ArithmeticCheck:
    expression: str  # 매칭된 원문 조각 (사람이 눈으로 확인용)
    base_krw: int | None
    percent: float | None
    claimed_krw: int | None
    computed_krw: int | None
    status: str  # "match" | "mismatch" | "unverifiable"
    base_text: str = ""  # 원문 표기 그대로 (예: "900만원") — 정정 문구에 재사용
    percent_text: str = ""  # 원문 표기 그대로 (예: "16.5%")


def _build_check(expression: str, base_text: str, pct_text: str, result_text: str) -> ArithmeticCheck:
    base_text, pct_text = base_text.strip(), pct_text.strip()
    base = parse_krw(base_text)
    pct = parse_percent(pct_text)
    claimed = parse_krw(result_text)

    if base is None or pct is None or claimed is None:
        return ArithmeticCheck(expression, base, pct, claimed, None, "unverifiable", base_text, pct_text)

    computed = round(base * pct / 100)
    # 반올림 오차(원 단위 이하) 정도는 허용
    status = "match" if abs(computed - claimed) <= 1 else "mismatch"
    return ArithmeticCheck(expression, base, pct, claimed, computed, status, base_text, pct_text)


def check_arithmetic(text: str) -> list[ArithmeticCheck]:
    """텍스트에서 "금액 x 퍼센트 = 금액" 계산식을 찾아 재계산 결과와 대조한다."""
    results: list[ArithmeticCheck] = []
    seen_spans: set[tuple[int, int]] = set()

    for regex in (_CALC_PAREN_RE, _CALC_OF_RE):
        for m in regex.finditer(text):
            span = m.span()
            if span in seen_spans:
                continue
            seen_spans.add(span)
            results.append(_build_check(m.group(0), m.group("base"), m.group("pct"), m.group("result")))

    return results


def _demo() -> None:
    # 실측 사례: 원문 오타(148만 5천만원 != 900만원 x 16.5%)를 탐지해야 한다
    bad = "세액공제 납입한도인 연900만원까지 납입하면 최대 148만 5천만원(=900만원 x 16.5%) 세금을 줄일 수 있습니다."
    checks = check_arithmetic(bad)
    assert len(checks) == 1
    assert checks[0].status == "mismatch"
    assert checks[0].base_krw == 9_000_000
    assert checks[0].claimed_krw == 51_480_000
    assert checks[0].computed_krw == 1_485_000

    # 정상 계산식은 통과해야 한다
    good = "900만원 납입 시 최대 148만 5천원(=900만원 x 16.5%) 세액공제를 받습니다."
    checks_good = check_arithmetic(good)
    assert len(checks_good) == 1
    assert checks_good[0].status == "match"

    # "A의 B%는 C" 변형
    of_form = "900만원의 16.5%는 148만 5천원입니다."
    checks_of = check_arithmetic(of_form)
    assert len(checks_of) == 1
    assert checks_of[0].status == "match"

    # 계산식이 없으면 오탐이 없어야 한다
    assert check_arithmetic("연금저축은 연600만원까지 납입할 수 있습니다.") == []

    # 애매한 표현은 검증 불가로 두고 잘못 판정하지 않는다 (계산식 패턴 자체가 아예 없음)
    assert check_arithmetic("세액공제는 약 150만원 정도로 알려져 있습니다.") == []

    print("ok")


if __name__ == "__main__":
    _demo()
