"""조건 기반 상품 후보 탐색·정렬 — 결정론적 집계 도구.

왜 필요한가 (docs/decisions.md #47, #63):
  "수익률이 가장 높은 펀드", "수수료 낮은 채권형" 같은 질의는 어느 한 문서에도
  답이 없다. 100건을 가로질러 필터·정렬·커버리지 계산을 해야 하는데 이건 검색이
  아니라 집계다. 실제로 리랭커는 이런 질의에 citedDocuments를 0건 반환하고
  (T-031/T-034), 모델은 "수익률 정보는 확인할 수 없습니다"처럼 사실과 다른 진술을
  하거나(실제로는 100건 중 63건 보유) 총보수 단위를 뭉갠다.

  지시 §17: aggregate/sort가 필요한 질문은 prompt가 아니라 tool로 푼다.

무엇을 하지 않는가:
  - 추천하지 않는다. "조건에 맞는 후보 목록 + 정렬 축의 커버리지"만 돌려준다.
    단정 차단은 pipeline의 조건부 스캐폴드(generate/conditional.py)가 담당한다.
  - 값이 없는 상품을 추측으로 채우지 않는다. 정렬 축 값이 없으면 후보에서 빼고,
    "몇 건이 빠졌는지"를 명시해 전수 비교가 성립하지 않음을 드러낸다.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from retrieve.fund_lookup import _load_all, render_fund_doc  # noqa: E402

TOP_N = 5

# 정렬 축. (질의 키워드, 축 이름, extractor 키, 내림차순 여부)
# "낮을수록 좋다"를 판단하는 게 아니라 "질의가 그 축을 물었으니 그 축으로 줄
# 세운다"는 뜻이다 — 우열 판단은 하지 않는다.
_SORT_KEYS = (
    ("수익률", "3년 수익률(연평균 %)", "return_3y", True),
    ("총보수", "총보수 최저 클래스(%)", "min_fee", False),
    ("보수", "총보수 최저 클래스(%)", "min_fee", False),
    ("수수료", "총보수 최저 클래스(%)", "min_fee", False),
    ("위험", "위험등급", "risk", False),
)

# 상품분류 필터. parsed_product의 category 표기 흔들림("증권(채권형)" /
# "증권형(채권형)")을 부분 문자열로 흡수한다.
_CATEGORY_FILTERS = (
    ("채권", "채권형"),
    ("주식", "주식형"),
    ("혼합", "혼합"),
)


def _min_fee(pj: dict) -> float | None:
    vals = [v for v in (pj.get("fees") or {}).values() if isinstance(v, (int, float))]
    return min(vals) if vals else None


def _return_3y(pj: dict) -> float | None:
    vals = [v for v in ((pj.get("returns") or {}).get("3y") or {}).values()
            if isinstance(v, (int, float))]
    return max(vals) if vals else None


def _risk(pj: dict) -> int | None:
    v = (pj.get("risk_grade") or {}).get("value")
    # 스키마 예외(KR5147430065): 운용전환 전후 이중값 — 정렬에는 전환 전 값을 쓰되
    # 요약 본문(render_fund_doc)이 두 값을 모두 노출하므로 정보 손실은 없다.
    if isinstance(v, dict):
        return v.get("before")
    return v if isinstance(v, int) else None


_EXTRACTORS = {"min_fee": _min_fee, "return_3y": _return_3y, "risk": _risk}


def _pick_sort(query: str) -> tuple[str, str, bool]:
    """(축 이름, extractor 키, 내림차순). 어느 키워드도 없으면 위험등급 오름차순."""
    for kw, label, key, desc in _SORT_KEYS:
        if kw in query:
            return label, key, desc
    return "위험등급", "risk", False


def _pick_category(query: str) -> str | None:
    for kw, label in _CATEGORY_FILTERS:
        if kw in query:
            return label
    return None


def _in_category(pj: dict, label: str) -> bool:
    return any(label in c for c in (pj.get("category") or []))


def rank_funds(query: str) -> tuple[list[dict], list[str]]:
    """SearchFn과 동일한 (hits, suggested_queries) 형태.

    커버리지(정렬 축 값이 있는 상품 수 / 필터 통과 상품 수)를 각 hit 앞에 구조화
    메타로 붙인다 — 모델이 "전수 비교 불가"를 추측이 아니라 실제 수치로 말할 수
    있게 하려는 것이다(지표 7). lookup_fund의 [match_type: ...] 메타와 같은 방식.
    """
    label, key, desc = _pick_sort(query)
    category = _pick_category(query)
    extract = _EXTRACTORS[key]

    universe = [pj for pj in _load_all() if pj.get("fund_name")]
    pool = [pj for pj in universe if category is None or _in_category(pj, category)]
    scored = [(extract(pj), pj) for pj in pool]
    have = [(v, pj) for v, pj in scored if v is not None]
    missing = len(pool) - len(have)

    if not have:
        return [], [
            f"'{category or '전체'}' 조건으로 {len(pool)}건을 찾았지만 정렬 기준"
            f"({label})의 값이 추출된 상품이 0건입니다. 다른 축(위험등급/총보수)으로 다시 시도하세요."
        ]

    have.sort(key=lambda t: t[0], reverse=desc)
    top = have[:TOP_N]

    scope = (
        f"[정렬 기준: {label} {'내림차순' if desc else '오름차순'}] "
        f"[대상: {'상품분류 ' + category if category else '보유 상품 전체'} {len(pool)}건] "
        f"[{label} 값 확보 {len(have)}건 / 미확보 {missing}건]"
    )
    note = (
        "(미확보 상품은 정렬에서 제외됐습니다. 따라서 이 목록은 '값이 확인된 범위 내 순위'이며, "
        "보유 상품 전체를 대상으로 한 전수 비교가 아닙니다 — '가장 높다/낮다'로 단정하지 마세요.)"
        if missing else
        f"(이 조건에서는 {len(pool)}건 전부 {label} 값이 확인됐습니다.)"
    )

    hits = [
        {
            "chunk_id": f"{pj['source_file']}#exact",
            "text": f"{scope} [순위: {i}/{len(top)}] [{label} = {v}]\n{note}\n"
                    + render_fund_doc(pj),
        }
        for i, (v, pj) in enumerate(top, 1)
    ]
    return hits, []


def coverage_caveat(query: str) -> str | None:
    """rank_funds와 같은 필터·정렬 축으로 커버리지만 다시 계산해 한계 고지 문장을 만든다.
    미확보가 0이면 None(고지할 한계가 없음).

    왜 도구 설명이 아니라 코드인가 (2026-09-01 실측): hit 메타에
    "'가장 높다/낮다'로 단정하지 마세요"를 명시하고 [미확보 37건]까지 넘겼는데도
    모델은 "수익률이 가장 높은 펀드는 …입니다"라고 단정했다. 지시 §17·§16에 따라
    모델 순응도에 의존하지 않는 경로로 옮긴다. 순수 함수라 재계산 비용은 무시 가능하고
    전역 상태를 두지 않는다."""
    label, key, desc = _pick_sort(query)
    category = _pick_category(query)
    extract = _EXTRACTORS[key]

    pool = [pj for pj in _load_all()
            if pj.get("fund_name") and (category is None or _in_category(pj, category))]
    have = sum(1 for pj in pool if extract(pj) is not None)
    missing = len(pool) - have
    if not pool or not missing:
        return None
    scope = f"상품분류 {category}" if category else "보유 상품 전체"
    return (
        f"※ 위 순위는 {scope} {len(pool)}건 중 {label} 값이 확인된 {have}건만을 대상으로 한 것입니다. "
        f"나머지 {missing}건은 해당 축의 값을 확인 불가하여 전수 비교가 성립하지 않으므로, "
        "제시된 상품이 전체에서 1위라는 뜻은 아닙니다."
    )


RANK_FUNDS_TOOL = {
    "type": "function",
    "function": {
        "name": "rank_funds",
        "description": (
            "⚠️ 상품명이 질의에 특정되어 있으면 이 도구가 아니라 lookup_fund를 쓰세요. "
            "이 도구는 '조건에 맞는 후보를 찾아 줄 세우는' 용도 전용입니다 "
            "(예: '수익률이 가장 높은 펀드', '수수료 낮은 채권형', '위험등급 낮은 상품').\n"
            "검색이 아니라 data/parsed_product 5축 데이터 전수 집계입니다 — 조건에 맞는 "
            "상품을 필터링하고 지정한 축으로 정렬해 상위 5건과 **커버리지 수치**를 돌려줍니다.\n"
            "- query에는 조건 키워드만 넣으세요. 인식하는 어휘는 정렬 축 "
            "'수익률'/'총보수'(='수수료'/'보수')/'위험'과 상품분류 '채권'/'주식'/'혼합'뿐입니다 "
            "(예: '채권 총보수', '수익률'). 정렬 축을 지정하지 않으면 위험등급 오름차순입니다.\n"
            "- 결과 앞에 [정렬 기준][대상][값 확보 N건 / 미확보 M건] 메타가 붙습니다. "
            "미확보가 0이 아니면 전수 비교가 성립하지 않는다는 뜻이니, 반드시 그 수치를 "
            "답변에 인용해 한계를 고지하고 '가장 높다/낮다'로 단정하지 마세요.\n"
            "- 여기 나온 값은 검증된 추출 결과입니다. 총보수는 % 단위이며 단위를 바꾸지 마세요.\n"
            "- 시장잔고(AUM)는 이 데이터셋에 없어 정렬 축으로 쓸 수 없습니다."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "조건 키워드만. 정렬 축(수익률/총보수/위험) + 상품분류(채권/주식/혼합) "
                        "조합 (예: '채권 총보수', '수익률'). 자연어 문장 전체는 넣지 마세요."
                    ),
                }
            },
            "required": ["query"],
        },
    },
}


def _demo() -> None:
    # --- 순수 함수 검증 (I/O 없음) ---
    assert _pick_sort("채권 총보수") == ("총보수 최저 클래스(%)", "min_fee", False)
    assert _pick_sort("수익률") == ("3년 수익률(연평균 %)", "return_3y", True)
    assert _pick_sort("아무 축도 없음") == ("위험등급", "risk", False)
    assert _pick_category("채권 총보수") == "채권형"
    assert _pick_category("수익률") is None

    a = {"fees": {"A": 1.47, "C": None}, "returns": {"3y": {"A": -10.6, "C": None}},
         "risk_grade": {"value": 2}}
    assert _min_fee(a) == 1.47 and _return_3y(a) == -10.6 and _risk(a) == 2
    # 값이 전부 None이면 None (추측으로 채우지 않는다)
    assert _min_fee({"fees": {"A": None}}) is None
    assert _return_3y({"returns": {}}) is None
    # 스키마 예외(이중 위험등급)는 전환 전 값으로 정렬
    assert _risk({"risk_grade": {"value": {"before": 4, "after_transfer": 5}}}) == 4
    assert _risk({"risk_grade": {"value": None}}) is None
    assert _in_category({"category": ["증권(채권형)"]}, "채권형")
    assert not _in_category({"category": ["증권(주식형)"]}, "채권형")

    # --- 실데이터 스모크: 정렬·커버리지가 실제로 계산되는지 ---
    hits, _ = rank_funds("수익률")
    assert hits, "실데이터에서 수익률 정렬 결과가 0건이면 안 된다"
    assert "값 확보" in hits[0]["text"] and "미확보" in hits[0]["text"], hits[0]["text"][:200]
    vals = [float(h["text"].split("= ")[1].split("]")[0]) for h in hits]
    assert vals == sorted(vals, reverse=True), vals  # 내림차순
    # 필터가 실제로 좁히는지 + 총보수는 오름차순
    bond, _ = rank_funds("채권 총보수")
    assert "상품분류 채권형" in bond[0]["text"]
    fees = [float(h["text"].split("= ")[1].split("]")[0]) for h in bond]
    assert fees == sorted(fees), fees

    # --- coverage_caveat: 미확보가 있을 때만 한계 고지, 수치는 데이터에서 계산 ---
    cav = coverage_caveat("수익률")
    assert cav and "확인 불가" in cav and "1위라는 뜻은 아닙니다" in cav, cav
    # 위험등급은 100/100 확보라 고지할 한계가 없다 (없는 한계를 지어내지 않는다)
    assert coverage_caveat("위험") is None
    # rank_funds가 보고한 수치와 caveat의 수치가 일치해야 한다(같은 필터·축 재계산)
    meta = rank_funds("채권 총보수")[0][0]["text"]
    have = meta.split("값 확보 ")[1].split("건")[0]
    cav_bond = coverage_caveat("채권 총보수")
    assert cav_bond is None or f"확인된 {have}건" in cav_bond, (meta[:120], cav_bond)


if __name__ == "__main__":
    _demo()
    print("ok")
