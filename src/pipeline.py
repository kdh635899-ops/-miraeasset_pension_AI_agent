"""전체 파이프라인: 질의 → 하이브리드 검색(top20) → 리랭커 → RAG Reasoning → 결과.

RAG Reasoning이 tool(search_guide)을 호출할 때마다 [하이브리드 검색 top20 → 리랭커]를
새로 수행한다. 복합 질의를 여러 하위 질의로 쪼개 도구를 여러 번 호출하면, 하위 질의마다
독립적으로 검색+리랭킹이 돌아가고 그 기록이 retrieval_steps에 남는다.

FastAPI 연동은 다음 단계 — 여기서는 파이프라인 함수(run_pipeline)까지만 만든다.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from clova.client import get_usage, reset_usage  # noqa: E402
from generate.rag_reasoning import GUIDE_TOOL, ToolCallRecord, run_rag_reasoning  # noqa: E402
from retrieve.rerank import RerankOutcome, cited_chunks, rerank_search_results  # noqa: E402
from retrieve.search import Resources, hybrid_search, load_resources  # noqa: E402
from verify.l1_arithmetic import ArithmeticAnnotation, annotate_arithmetic  # noqa: E402
from verify.tag_normalize import normalize_answer_tags  # noqa: E402

TOP_K = 20

# 프로젝트 지침 단가표 (1,000 토큰당, 원)
PRICE_PER_1K_KRW = {
    "embedding": {"input": 0.2, "output": 0.0},
    "reranker": {"input": 1.25, "output": 5.0},
    "rag_reasoning": {"input": 2.5, "output": 10.0},
}


@dataclass
class RetrievalStep:
    """RAG Reasoning의 tool 호출 1회에 대응하는 검색+리랭킹 기록 (think_trace 재료)."""
    query: str
    hybrid_chunk_ids: list[str]
    cited_documents: list[dict]
    suggested_queries: list[str]
    dropped_count: int


@dataclass
class PipelineResult:
    question: str
    answer: str  # <doc-id> 태그가 포함된 최종 답변
    cited_documents: list[dict]  # retrieved_context 재료 (전체 라운드 통합, 중복 제거)
    thinking_content: str | None  # think_trace 재료
    retrieval_steps: list[RetrievalStep]  # think_trace 재료
    arithmetic_annotations: list[ArithmeticAnnotation]  # think_trace 재료 (L1 산술 재검증)
    tool_call_log: list[ToolCallRecord]
    rounds_used: int
    token_usage: dict[str, dict[str, int]]
    cost_krw: dict[str, float]


def estimate_cost(usage: dict[str, dict[str, int]]) -> dict[str, float]:
    cost: dict[str, float] = {}
    total = 0.0
    for stage, counts in usage.items():
        price = PRICE_PER_1K_KRW[stage]
        stage_cost = (
            counts.get("input_tokens", 0) / 1000 * price["input"]
            + counts.get("output_tokens", 0) / 1000 * price["output"]
        )
        cost[stage] = round(stage_cost, 2)
        total += stage_cost
    cost["total"] = round(total, 2)
    return cost


def run_pipeline(question: str, resources: Resources, top_k: int = TOP_K) -> PipelineResult:
    reset_usage()
    retrieval_steps: list[RetrievalStep] = []
    all_cited: dict[str, dict] = {}  # chunk_id -> {"id","doc"}, 여러 라운드에 걸친 중복 제거

    def search_fn(query: str) -> tuple[list[dict], list[str]]:
        hybrid_results = hybrid_search(query, resources, top_k)
        outcome: RerankOutcome = rerank_search_results(query, hybrid_results)
        hits = cited_chunks(hybrid_results, outcome)

        retrieval_steps.append(RetrievalStep(
            query=query,
            hybrid_chunk_ids=[r["chunk_id"] for r in hybrid_results],
            cited_documents=outcome.cited_documents,
            suggested_queries=outcome.suggested_queries,
            dropped_count=outcome.dropped_count,
        ))
        for d in outcome.cited_documents:
            all_cited[d["id"]] = d
        return hits, outcome.suggested_queries

    outcome = run_rag_reasoning(question, search_fn, tools=[GUIDE_TOOL])

    usage = get_usage()
    normalized_answer = normalize_answer_tags(outcome.answer)
    # 근거 문서 자체의 산술 오류(docs/decisions.md #12)가 인용 태그를 타고 전파되는
    # 것을 막기 위해, 태그 정규화가 끝난 뒤 계산식을 재검증해 필요 시 태그 밖에
    # 계산 근거를 덧붙인다(docs/decisions.md #13).
    final_answer, arithmetic_annotations = annotate_arithmetic(normalized_answer)
    return PipelineResult(
        question=question,
        answer=final_answer,
        cited_documents=list(all_cited.values()),
        thinking_content=outcome.thinking_content,
        retrieval_steps=retrieval_steps,
        arithmetic_annotations=arithmetic_annotations,
        tool_call_log=outcome.tool_call_log,
        rounds_used=outcome.rounds_used,
        token_usage=usage,
        cost_krw=estimate_cost(usage),
    )


def main():
    resources = load_resources()
    result = run_pipeline("연금저축이랑 IRP에 넣으면 세액공제 얼마까지 되나요?", resources)
    print(result.answer)
    print(result.cost_krw)


if __name__ == "__main__":
    main()
