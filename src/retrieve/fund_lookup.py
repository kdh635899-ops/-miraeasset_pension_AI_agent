"""펀드명 정확 매칭 조회 — search_product(의미 기반 검색)와 역할이 다른 canonical
entity lookup. data/parsed_product/*.json(5축 구조화 결과)을 유일한 source of truth로
삼아 펀드명을 정규화 토큰 AND 매칭으로 대조한다.

문제 사례(docs/decisions.md 참조): "솔로몬 국공채 중장기"를 물었는데 벡터/BM25가
표면 키워드("국공채") 유사도로 전혀 다른 펀드("솔로몬 초단기 국공채 2호")를 대신
끌어온 사례가 실측됐다. 펀드명이 질의에 명시된 경우는 의미 유사도 문제가 아니라
정확한 엔티티 식별 문제이므로, 검색이 아니라 정규화 문자열 대조로 해결한다.

search_product는 유지한다 — 상품명이 특정되지 않은 일반 탐색은 여전히 의미 기반
검색이 맞고, 이 tool은 "이름이 명시된 경우"의 보완재다.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from ingest.build_product_chunks import render_axis_summary  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent
PARSED_PRODUCT_DIR = ROOT / "data" / "parsed_product"

_STRIP_RE = re.compile(r"[^\w]+")  # 공백/괄호 등 제거. \w는 한글도 포함(유니코드 기본).
_STOPWORDS = {"펀드", "상품", "클래스"}  # 공식 펀드명에는 잘 안 쓰이는 일반 명사 — AND 매칭에서 제외


def _normalize(s: str) -> str:
    return _STRIP_RE.sub("", s)


def _tokens(query: str) -> list[str]:
    raw = [t for t in re.split(r"\s+", query.strip()) if t]
    toks = [_normalize(t) for t in raw]
    return [t for t in toks if t and t not in _STOPWORDS]


_cache: list[dict] | None = None


def _load_all() -> list[dict]:
    global _cache
    if _cache is None:
        items = []
        if PARSED_PRODUCT_DIR.exists():
            for path in sorted(PARSED_PRODUCT_DIR.glob("*.json")):
                items.append(json.loads(path.read_text(encoding="utf-8")))
        _cache = items
    return _cache


def _match_all_tokens(toks: list[str]) -> list[dict]:
    matches = []
    for pj in _load_all():
        fund_name = pj.get("fund_name")
        if not fund_name:
            continue
        norm_name = _normalize(fund_name)
        if all(t in norm_name for t in toks):
            matches.append(pj)
    return matches


def find_funds(query: str) -> list[dict]:
    """query 토큰이 전부(AND, 순서 무관) fund_name에 정규화 부분 문자열로 포함되는
    상품만 반환한다. fund_name이 없는(None) 상품은 이 방식으로 찾을 수 없으므로
    추측하지 않고 후보에서 제외한다 (0건이면 그대로 0건).

    실측(라이브 E2E): 모델이 query에 "위험등급"/"총보수"처럼 알고 싶은 항목명이나
    "단기형"처럼 원래 이름에 없는 어미를 붙이는 경우가 있다(tool description으로 금지
    문구를 넣어도 재현됨). 이런 토큰은 애초에 어느 fund_name에도 나타나지 않으므로
    엄격 AND 매칭이 0건이면, 코퍼스 전체에 한 번도 나타나지 않는 토큰만 제거하고
    나머지로 재매칭한다. ⚠️ ponytail: 형태소 분석이 아니라 "전혀 안 나타나는 토큰
    제거"라는 최소 완화 — 애매해진 결과는 이 파일의 _rank_matches()가 conflict_with로
    노출해 단정하지 않는다."""
    toks = _tokens(query)
    if not toks:
        return []
    matches = _match_all_tokens(toks)
    if matches or len(toks) <= 1:
        return matches
    survivors = [t for t in toks if any(t in _normalize(pj["fund_name"]) for pj in _load_all() if pj.get("fund_name"))]
    if survivors and survivors != toks:
        return _match_all_tokens(survivors)
    return matches


def render_fund_doc(pj: dict) -> str:
    """5축 요약(build_product_chunks.render_axis_summary 재사용, 열 밀림 없는 검증된
    값 그대로) + AUM 확인 불가 안내를 덧붙인다."""
    summary = render_axis_summary(pj)
    return summary + "\n- 시장잔고(AUM): 이 데이터셋에 존재하지 않아 확인 불가"


# 부분 문자열 충돌(예: "솔로몬 단기" 질의가 "솔로몬 초단기"까지 반환) 랭킹 ----
#
# 실측 사례: "솔로몬 국공채 단기" 질의 시 미래에셋솔로몬단기국공채(KR5153420063)와
# 미래에셋솔로몬초단기국공채(KR5153450658)가 함께 반환된다. 둘 다 find_funds()의
# AND 부분문자열 조건(모든 토큰이 부분 문자열로 포함)을 만족하지만, "단기"가
# KR5153420063에서는 실제 이름의 독립된 구성요소인 반면 KR5153450658에서는
# "초단기"라는 더 긴 단어에 파묻힌 조각(fragment)이다.
#
# 이 차이를 구분하는 신호로 형태소 분석기 대신 "질의 토큰들을 (질의 순서가 아니라)
# 펀드명 내 등장 위치 순으로 정렬했을 때 서로 빈틈없이 붙어 있는지"를 쓴다. 질의
# 순서로 이어붙이면 사용자가 "국공채 단기"처럼 실제 이름과 다른 어순으로 물었을 때
# 오탐하므로, 이름 쪽 등장 순서를 기준으로 삼는다. KR5153420063("솔로몬단기국공채...")
# 은 솔로몬→단기→국공채가 위치상 서로 맞닿아 있지만(canonical), KR5153450658
# ("솔로몬초단기국공채...")은 솔로몬과 단기 사이에 "초"가 끼어 있어 맞닿지 않는다
# (그 결과 substring/partial로 강등). ⚠️ ponytail: 토큰이 이름에 두 번 이상 나오면
# 첫 등장 위치만 본다 — 이 코퍼스에서 동일 토큰 반복 등장은 실측되지 않았다.
_MATCH_TIER = {"exact": 0, "canonical": 1, "substring": 2, "partial": 3}


def _tight_span(norm_name: str, toks: list[str]) -> tuple[str, str] | None:
    """토큰들을 norm_name 내 첫 등장 위치 순으로 정렬해 서로 인접한지 확인.
    인접하면 (tier, 매칭된 연속 구간) 반환, 아니면 None(=substring 잠정)."""
    positions = []
    for t in toks:
        idx = norm_name.find(t)
        if idx == -1:
            return None  # find_funds()가 이미 AND 매칭을 보장하므로 이론상 발생하지 않음
        positions.append((idx, idx + len(t)))
    positions.sort()
    if any(positions[i][1] != positions[i + 1][0] for i in range(len(positions) - 1)):
        return None
    start, end = positions[0][0], positions[-1][1]
    span = norm_name[start:end]
    tier = "exact" if (start == 0 and end == len(norm_name)) else "canonical"
    return tier, span


def _rank_matches(query: str, matches: list[dict]) -> list[dict]:
    """find_funds()가 반환한 매칭 목록에 match_type/query_span/conflict_with를 부여하고
    exact/canonical 우선으로 정렬한다. 순수 함수 — I/O 없음(테스트 용이성을 위해 분리).

    - match_type: "exact"(전체 이름과 완전 일치) | "canonical"(질의 토큰들이 이름 내에서
      서로 빈틈없이 붙어 등장) | "substring"(토큰별로는 전부 매칭되지만 붙어 있지 않음,
      동률 후보가 없으면 이 단계로 확정) | "partial"(substring인데 같은 결과 안에 더 상위
      등급 후보가 있어 강등된 경우 — "다른 정답이 있을 수 있다"는 신호)
    - query_span: 이 후보를 매칭시킨 질의 부분 문자열
    - conflict_with: 포함/중첩 관계로 얽힌 다른 후보의 source_file 목록 (없으면 빈 배열).
      exact/canonical 단독 승자에는 채우지 않는다 — 정상 랭킹이지 억제가 아니므로 다른
      후보 자체는 결과에서 빠지지 않지만, 이 후보를 "우선 채택해도 된다"는 신호로
      conflict_with를 비워둔다.
    """
    if not matches:
        return []

    toks = _tokens(query)

    scored = []
    for pj in matches:
        norm_name = _normalize(pj["fund_name"])
        tight = _tight_span(norm_name, toks)
        if tight:
            mtype, span = tight
        else:
            mtype = "substring"  # 잠정값 — 아래서 동률 없는 단독 최상위가 아니면 partial로 강등될 수 있음
            span = " ".join(toks)
        scored.append({"pj": pj, "match_type": mtype, "query_span": span})

    best_tier = min(_MATCH_TIER[s["match_type"]] for s in scored)
    for s in scored:
        if s["match_type"] == "substring" and _MATCH_TIER[s["match_type"]] > best_tier:
            s["match_type"] = "partial"

    winners = [s for s in scored if _MATCH_TIER[s["match_type"]] == best_tier]
    sole_winner = len(winners) == 1
    for s in scored:
        if sole_winner and s is winners[0]:
            s["conflict_with"] = []
        else:
            s["conflict_with"] = [o["pj"]["source_file"] for o in scored if o is not s]

    scored.sort(key=lambda s: _MATCH_TIER[s["match_type"]])
    return scored


def find_funds_ranked(query: str) -> list[dict]:
    """find_funds() + _rank_matches(). exact/canonical이 있으면 최우선으로 정렬된
    [{"pj":..., "match_type":..., "query_span":..., "conflict_with":...}, ...]를 반환."""
    return _rank_matches(query, find_funds(query))


def render_match_meta(scored: dict) -> str:
    """구조화 필드(match_type/query_span/conflict_with)를 자연어 설명과 함께 렌더링.
    tool 응답은 string만 허용되므로(중첩 JSON 불가, 프로젝트 지침 API 스펙) 필드를
    명시적으로 라벨링한 텍스트 블록으로 노출한다 — 모델이 문장을 재해석하지 않고
    필드값을 그대로 읽을 수 있도록."""
    mtype = scored["match_type"]
    conflict = scored["conflict_with"]
    lines = [
        f"[match_type: {mtype}] [query_span: {scored['query_span']}] "
        f"[conflict_with: {', '.join(conflict) if conflict else 'none'}]",
    ]
    if mtype in ("exact", "canonical") and not conflict:
        lines.append("(질의와 가장 정확히 일치하는 후보 — 우선 채택 가능)")
    elif conflict:
        lines.append("(이름이 겹치는 다른 후보가 있음 — 임의로 하나를 단정하지 말고 후보를 함께 제시할 것)")
    return "\n".join(lines)


def lookup_fund(query: str) -> tuple[list[dict], list[str]]:
    """SearchFn과 동일한 (hits, suggested_queries) 형태로 반환한다.

    hits의 chunk_id는 f"{source_file}#exact"로, tag_normalize.source_file_of()가
    다른 tool과 동일하게 원본 파일명으로 정규화한다. 여러 후보가 있으면 exact/canonical
    매칭을 앞세워 정렬하고, 각 hit 본문 맨 앞에 match_type/query_span/conflict_with
    구조화 메타데이터를 붙인다(_rank_matches 참조)."""
    ranked = find_funds_ranked(query)
    if not ranked:
        all_docs = _load_all()
        named = sum(1 for pj in all_docs if pj.get("fund_name"))
        return [], [
            f"'{query}'와(과) 정확히 일치하는 펀드명을 데이터에서 찾지 못했습니다. "
            f"펀드명 표기가 다르거나(전체 {len(all_docs)}건 중 펀드명 추출 성공 {named}건), "
            "해당 상품이 이 데이터셋에 없을 수 있습니다. 정확한 상품명을 다시 확인해 주세요."
        ]
    hits = [
        {
            "chunk_id": f"{s['pj']['source_file']}#exact",
            "text": render_match_meta(s) + "\n" + render_fund_doc(s["pj"]),
        }
        for s in ranked
    ]
    return hits, []


LOOKUP_FUND_TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_fund",
        "description": (
            "⚠️ 질의에 펀드명이 하나라도 특정되어 있다면 search_product보다 이 도구를 먼저 "
            "사용하세요 (search_product는 의미 기반 검색이라 이름이 비슷한 다른 상품을 잘못 "
            "가져올 수 있습니다). 특정 연금 상품(펀드)의 이름이 질의에 명시된 경우 사용하는 정확 "
            "매칭 조회 도구입니다. 검색이 아니라 data/parsed_product의 검증된 5축 구조화 데이터에서 "
            "펀드명을 직접 대조합니다.\n"
            "- query에는 자연어 질문 전체가 아니라 펀드명(또는 그 핵심 키워드)만 넣으세요. "
            "이 도구는 정확 문자열 대조이므로 '위험등급', '총보수', '펀드', '얼마인가요' 같은 "
            "질문 대상·조사·서술어 단어를 펀드명에 덧붙이면 그 단어까지 이름의 일부로 취급되어 "
            "정상적으로 존재하는 상품도 0건으로 실패합니다(예: '신영밸류고배당증권자투자신탁' "
            "만 넣어야 하며 '신영밸류고배당증권자투자신탁 펀드 위험등급'처럼 넣으면 안 됩니다. "
            "'솔로몬 국공채 단기'는 되지만 '솔로몬 국공채 단기형 펀드'처럼 원래 이름에 없는 "
            "어미('형')나 조사를 붙이면 안 됩니다). 무엇을 알고 싶은지는 query에 넣지 말고, "
            "반환된 5축 요약에서 필요한 항목만 골라 읽으세요.\n"
            "- 여러 상품을 비교하는 질의라면 상품마다 이 도구를 한 번씩 각각 호출하세요.\n"
            "- 이름이 일치하는 상품이 여러 개면 전부 반환됩니다 — 하나를 임의로 골라 답하지 말고 "
            "후보 전부를 사용자에게 알려주세요.\n"
            "- 각 후보 앞에 [match_type: ...] [query_span: ...] [conflict_with: ...] 구조화 "
            "메타데이터가 붙습니다. match_type이 exact 또는 canonical인 후보를 우선 채택하세요 "
            "(예: '솔로몬 단기' 질의 시 실제 이름이 '...단기...'인 상품이 canonical, "
            "'...초단기...'처럼 다른 단어에 파묻힌 상품은 partial로 낮게 랭킹됩니다). "
            "conflict_with가 비어 있지 않으면 이름이 겹치는 다른 후보가 있다는 뜻이니, "
            "확신할 수 없으면 후보를 모두 제시하고 사용자에게 확인을 요청하세요 — 임의로 "
            "하나를 골라 단정하지 마세요.\n"
            "- 일치하는 상품이 없으면 빈 결과가 반환됩니다 — 비슷한 다른 상품으로 대신 답하지 마세요.\n"
            "- 위험등급/판매클래스/총보수/수익률/상품분류 값이 없는(확인 불가) 항목은 "
            "\"해당 자료에서 확인할 수 없음\"으로 안내하세요. 다른 상품의 값이나 모델 지식으로 채우지 마세요.\n"
            "- 시장잔고(AUM)를 묻는 질의여도 이 도구 호출을 생략하지 마세요. 펀드명이 있다면 "
            "반드시 호출해서 나머지 4축 정보를 안내하고, AUM만 \"이 데이터셋에 존재하지 않아 "
            "확인 불가\"라고 명시하세요 — 호출 자체를 건너뛰고 답변 없이 끝내지 마세요.\n"
            "- 상품명이 특정되지 않은 일반적인 상품 탐색에는 이 도구 대신 search_product를 사용하세요."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "정확한 펀드명 또는 그 핵심 키워드만. 자연어 질문 문장 전체 금지, "
                        "'위험등급'/'총보수'처럼 알고 싶은 항목명이나 조사·어미도 금지 "
                        "(예: '신영밸류고배당증권자투자신탁' O, '신영밸류고배당증권자투자신탁 "
                        "펀드 위험등급' X)."
                    ),
                }
            },
            "required": ["query"],
        },
    },
}


def _demo() -> None:
    assert _normalize("솔로몬 국공채(중장기)") == "솔로몬국공채중장기"
    assert _tokens("솔로몬 국공채 중장기") == ["솔로몬", "국공채", "중장기"]
    assert _tokens("솔로몬 국공채 펀드") == ["솔로몬", "국공채"]  # 스톱워드 제외

    # _rank_matches: 실측 충돌 패턴(솔로몬 단기 vs 솔로몬 초단기) 합성 데이터로 재현.
    # "단기"가 A에서는 독립 구성요소(canonical), B에서는 "초단기"에 파묻힌 조각(partial).
    fund_a = {"source_file": "A.pdf", "fund_name": "솔로몬단기국공채증권자투자신탁1호(채권)"}
    fund_b = {"source_file": "B.pdf", "fund_name": "솔로몬초단기국공채증권자투자신탁2호(채권)"}
    ranked = _rank_matches("솔로몬 국공채 단기", [fund_a, fund_b])
    assert ranked[0]["pj"] is fund_a and ranked[0]["match_type"] == "canonical" and ranked[0]["conflict_with"] == []
    assert ranked[1]["pj"] is fund_b and ranked[1]["match_type"] == "partial" and ranked[1]["conflict_with"] == ["A.pdf"]

    # 완전 동일 이름(중복 ISIN) 동률 — 둘 다 conflict 노출, 임의로 하나를 고르지 않음
    fund_c = {"source_file": "C.pdf", "fund_name": "KB스타중기국공채증권자투자신탁(채권)"}
    fund_d = {"source_file": "D.pdf", "fund_name": "KB스타중기국공채증권자투자신탁(채권)"}
    ranked2 = _rank_matches("KB스타 중기 국공채", [fund_c, fund_d])
    assert all(s["match_type"] == "canonical" and s["conflict_with"] for s in ranked2)

    # 충돌 없는 단독 매칭 — conflict_with 비어 있어야 함
    ranked3 = _rank_matches("솔로몬 단기", [fund_a])
    assert ranked3[0]["conflict_with"] == []

    print("ok (순수 함수 자체 검증 — 실데이터 매칭 확인은 scripts/test_pipeline.py에서)")


if __name__ == "__main__":
    _demo()
