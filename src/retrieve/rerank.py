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


def rerank_search_results(query: str, search_results: list[dict], max_tokens: int = 1024) -> RerankOutcome:
    """하이브리드 검색 결과(top20)를 리랭킹해 실제로 인용된 근거만 골라낸다."""
    documents, dropped = build_documents(search_results)
    if dropped:
        print(f"경고: 리랭커 입력 토큰 예산({MAX_INPUT_TOKENS:,}) 초과로 하위 문서 {dropped}개 잘림")

    result = _rerank_call(query, documents, max_tokens=max_tokens)
    return RerankOutcome(
        answer=result.text,
        cited_documents=result.cited_documents,
        suggested_queries=result.suggested_queries,
        dropped_count=dropped,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        total_tokens=result.total_tokens,
    )


def cited_chunks(search_results: list[dict], outcome: RerankOutcome) -> list[dict]:
    """search_results 중 citedDocuments에 실제로 인용된 것만 원래 형식(chunk_id/heading/text 등) 그대로 골라낸다."""
    cited_ids = {d["id"] for d in outcome.cited_documents}
    return [r for r in search_results if r["chunk_id"] in cited_ids]
