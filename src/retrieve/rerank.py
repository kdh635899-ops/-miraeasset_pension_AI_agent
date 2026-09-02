"""리랭커 호출 — 하이브리드 검색 top-N을 질의와의 연관도로 재정렬·압축한다.

citedDocuments가 이 프로젝트의 핵심: 검색 top20 중 실제로 인용된 것만 골라주므로
평가지표 2(근거 완전성 — 무관한 근거 배제)의 직접적 근거가 된다.

공식 스펙 확인(2026-08-21, playwright로 https://api.ncloud-docs.com/docs/clovastudio-reranker 확인):
- 요청: {"documents": [{"id","doc"}], "query": str, "maxTokens": int}
- 최대 입력 128,000토큰 / 최대 출력 4,096토큰
- 응답: result / citedDocuments / suggestedQueries / usage
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from clova.client import rerank as _rerank_call  # noqa: E402

MAX_INPUT_TOKENS = 128_000
QUERY_TOKEN_RESERVE = 500  # query + 프롬프트 오버헤드로 남겨둘 여유분
CHARS_PER_TOKEN_ESTIMATE = 1.5  # 토크나이저 없이 보수적으로 추정 (실제 토큰수 <= 추정치이므로 안전한 방향)


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN_ESTIMATE) + 1


@dataclass
class RerankOutcome:
    answer: str  # <doc-id> 태그가 포함된 리랭커 자체 답변 (참고용, 최종 답변은 RAG Reasoning이 만든다)
    cited_documents: list[dict]  # [{"id","doc"}] — 실제로 인용된 근거만
    suggested_queries: list[str]  # 근거를 못 찾았을 때 리랭커가 제안하는 재검색어
    dropped_count: int  # 토큰 예산 초과로 잘려나간 문서 수 (하위 순위부터)
    input_tokens: int
    output_tokens: int
    total_tokens: int
    # E1' 순열 재질의 기록(docs/decisions.md #68). 순열을 돌리지 않았으면 None.
    permutation_log: dict | None = None


# E1'(docs/decisions.md #68) — candidate set은 고정하고 순서만 바꾼다. 난수 shuffle 금지:
# frozen 실험(scripts/experiments/rerank_permutation_e1p.py)과 production이 같은 순열을
# 쓰도록 결정론적으로 고정한다.
PERMUTATIONS = ("reverse", "odd_even")


def permute_documents(documents: list[dict], ordering: str) -> list[dict]:
    """documents를 ordering에 따라 재배열한다. 원소는 추가·삭제·변형되지 않는다."""
    if ordering == "baseline":
        return list(documents)
    if ordering == "reverse":
        return list(reversed(documents))
    if ordering == "odd_even":
        return documents[0::2] + documents[1::2]  # 1,3,5,... 다음 2,4,6,...
    raise ValueError(f"알 수 없는 ordering: {ordering}")


def build_documents(search_results: list[dict], max_input_tokens: int = MAX_INPUT_TOKENS) -> tuple[list[dict], int]:
    """search_results(순위순, top20)를 리랭커 documents 형식으로 바꾼다.

    토큰 예산을 넘기면 그 지점부터(순위가 낮은 쪽부터) 잘라내고, 잘린 개수를 반환한다.
    개별 문서를 건너뛰며 채우지 않고 순위 순서를 그대로 지키기 위해, 예산을 넘는
    첫 문서에서 멈추고 나머지를 전부 잘린 것으로 센다.
    """
    budget = max_input_tokens - QUERY_TOKEN_RESERVE
    documents = []
    used = 0
    for i, r in enumerate(search_results):
        doc_tokens = estimate_tokens(r["text"])
        if used + doc_tokens > budget:
            return documents, len(search_results) - i
        documents.append({"id": r["chunk_id"], "doc": r["text"]})
        used += doc_tokens
    return documents, 0


def rerank_search_results(
    query: str,
    search_results: list[dict],
    max_tokens: int = 1024,
    permutation_recovery: bool = True,
) -> RerankOutcome:
    """하이브리드 검색 결과(top20)를 리랭킹해 실제로 인용된 근거만 골라낸다.

    citedDocuments가 0건일 때만(false abstention 의심) candidate 20개를 그대로 두고
    순서만 바꿔 2회 더 질의하고, 세 호출의 citedDocuments를 합집합(Union)한다
    — E1', docs/decisions.md #68. frozen 실험 실측 근거:
    T-011이 baseline 0건 → reverse 3건(양쪽 하위요구사항 모두 지원)으로 회복,
    T-036(도메인 밖)은 세 순열 모두 0건을 유지해 안전성 회귀가 없었다.

    합집합에 들어가는 것은 **리랭커가 실제로 citedDocuments로 반환한 candidate뿐**이다.
    하이브리드 후보를 임의로 인용으로 승격하지 않으므로 allowlist 불변식([[19]]·[[60]])이
    그대로 유지된다.
    """
    documents, dropped = build_documents(search_results)
    if dropped:
        print(f"경고: 리랭커 입력 토큰 예산({MAX_INPUT_TOKENS:,}) 초과로 하위 문서 {dropped}개 잘림")

    result = _rerank_call(query, documents, max_tokens=max_tokens)
    if result.cited_documents or not documents or not permutation_recovery:
        return RerankOutcome(
            answer=result.text,
            cited_documents=result.cited_documents,
            suggested_queries=result.suggested_queries,
            dropped_count=dropped,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            total_tokens=result.total_tokens,
        )

    log = {
        "permutation_triggered": True,
        "aggregation_method": "union",
        "initial_cited_ids": [],  # 이 분기 자체가 0건이라는 뜻
        "initial_reranker_answer": result.text,
    }
    cited: dict[str, dict] = {}  # id -> {"id","doc"}, 순열 간 중복 제거
    answer, suggested = result.text, result.suggested_queries
    input_tokens, output_tokens, total_tokens = (
        result.input_tokens, result.output_tokens, result.total_tokens,
    )

    for ordering in PERMUTATIONS:
        r = _rerank_call(query, permute_documents(documents, ordering), max_tokens=max_tokens)
        log[f"{ordering}_cited_ids"] = [d["id"] for d in r.cited_documents]
        log[f"{ordering}_reranker_answer"] = r.text
        input_tokens += r.input_tokens
        output_tokens += r.output_tokens
        total_tokens += r.total_tokens
        if r.cited_documents and not cited:
            # 근거를 처음 되찾은 호출의 텍스트·재검색어를 쓴다. 최초 호출의 "근거 없음"
            # 텍스트와 suggestedQueries를 그대로 물려주면 근거가 있는데도 모델에게
            # 재검색을 권하는 모순된 신호가 된다.
            answer, suggested = r.text, r.suggested_queries
        for d in r.cited_documents:
            cited[d["id"]] = d

    log["aggregated_cited_ids"] = list(cited)
    if cited:
        print(f"E1' 순열 재질의: citedDocuments 0건 → {len(cited)}건 회복(Union)")

    return RerankOutcome(
        answer=answer,
        cited_documents=list(cited.values()),
        suggested_queries=suggested,
        dropped_count=dropped,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        permutation_log=log,
    )


def cited_chunks(search_results: list[dict], outcome: RerankOutcome) -> list[dict]:
    """search_results 중 citedDocuments에 실제로 인용된 것만 원래 형식(chunk_id/heading/text 등) 그대로 골라낸다."""
    cited_ids = {d["id"] for d in outcome.cited_documents}
    return [r for r in search_results if r["chunk_id"] in cited_ids]


def _demo() -> None:
    """permute_documents()와 E1' 순열 분기 자체 점검 — API 호출 0회(_rerank_call 대체)."""
    from clova.client import RerankResult

    docs = [{"id": str(i), "doc": f"d{i}"} for i in range(1, 21)]
    assert [d["id"] for d in permute_documents(docs, "baseline")] == [str(i) for i in range(1, 21)]
    assert [d["id"] for d in permute_documents(docs, "reverse")] == [str(i) for i in range(20, 0, -1)]
    assert [d["id"] for d in permute_documents(docs, "odd_even")] == [
        "1", "3", "5", "7", "9", "11", "13", "15", "17", "19",
        "2", "4", "6", "8", "10", "12", "14", "16", "18", "20",
    ]
    # candidate 집합 불변식: 순서만 바뀌고 원소는 그대로다.
    for ordering in ("baseline", *PERMUTATIONS):
        assert sorted(d["id"] for d in permute_documents(docs, ordering)) == sorted(d["id"] for d in docs)

    search_results = [{"chunk_id": d["id"], "text": d["doc"]} for d in docs]
    global _rerank_call
    original = _rerank_call
    calls: list[list[str]] = []

    def _fake(query, documents, max_tokens=1024):
        calls.append([d["id"] for d in documents])
        # 1번째(baseline) 0건 → 2번째(reverse) 1건 → 3번째(odd_even) 0건
        cited = [{"id": "7", "doc": "d7"}] if len(calls) == 2 else []
        return RerankResult(text=f"answer{len(calls)}", cited_documents=cited,
                            suggested_queries=[f"q{len(calls)}"],
                            input_tokens=10, output_tokens=1, total_tokens=11)

    try:
        _rerank_call = _fake
        outcome = rerank_search_results("q", search_results)
        assert len(calls) == 3, f"순열 호출이 3회여야 하는데 {len(calls)}회"
        assert calls[1] == [str(i) for i in range(20, 0, -1)]  # reverse
        assert [d["id"] for d in outcome.cited_documents] == ["7"]  # Union
        assert outcome.answer == "answer2" and outcome.suggested_queries == ["q2"]  # 회복한 호출의 것
        assert outcome.input_tokens == 30 and outcome.total_tokens == 33  # 3회 합산
        assert outcome.permutation_log["aggregated_cited_ids"] == ["7"]
        assert outcome.permutation_log["reverse_cited_ids"] == ["7"]
        assert outcome.permutation_log["odd_even_cited_ids"] == []
        assert cited_chunks(search_results, outcome) == [{"chunk_id": "7", "text": "d7"}]

        # citedDocuments가 1건이라도 있으면 순열을 돌리지 않는다(추가 과금 방지).
        calls.clear()
        def _fake_hit(query, documents, max_tokens=1024):
            calls.append([d["id"] for d in documents])
            return RerankResult(text="ok", cited_documents=[{"id": "1", "doc": "d1"}],
                                suggested_queries=[], input_tokens=10, output_tokens=1, total_tokens=11)
        _rerank_call = _fake_hit
        hit = rerank_search_results("q", search_results)
        assert len(calls) == 1 and hit.permutation_log is None

        # permutation_recovery=False면 0건이어도 1회로 끝난다(revert 스위치).
        calls.clear()
        _rerank_call = _fake
        off = rerank_search_results("q", search_results, permutation_recovery=False)
        assert len(calls) == 1 and off.permutation_log is None and off.cited_documents == []
    finally:
        _rerank_call = original


if __name__ == "__main__":
    _demo()
    print("selftest ok (API 호출 0회)")
