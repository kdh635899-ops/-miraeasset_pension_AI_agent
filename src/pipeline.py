"""전체 파이프라인: 질의 → 하이브리드 검색(top20) → 리랭커 → RAG Reasoning → 결과.

RAG Reasoning이 tool(search_guide/search_product)을 호출할 때마다 [하이브리드 검색 top20 → 리랭커]를
새로 수행한다. 복합 질의를 여러 하위 질의로 쪼개 도구를 여러 번 호출하면, 하위 질의마다
독립적으로 검색+리랭킹이 돌아가고 그 기록이 retrieval_steps에 남는다.
search_product는 Phase 2-B 이전(투자설명서 인덱스 없음)에는 "아직 준비되지 않음"
스텁으로 동작한다(_product_not_ready_fn).

FastAPI 연동은 다음 단계 — 여기서는 파이프라인 함수(run_pipeline)까지만 만든다.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from clova.client import get_usage, reset_usage, start_request  # noqa: E402
from generate.conditional import apply_conditional_scaffold  # noqa: E402
from generate.rag_reasoning import (  # noqa: E402
    GUIDE_TOOL,
    PRODUCT_TOOL,
    SearchFn,
    ToolCallRecord,
    run_rag_reasoning,
)
from retrieve.fund_lookup import LOOKUP_FUND_TOOL, lookup_fund  # noqa: E402
from retrieve.fund_rank import RANK_FUNDS_TOOL, coverage_caveat, rank_funds  # noqa: E402
from retrieve.rerank import RerankOutcome, cited_chunks, rerank_search_results  # noqa: E402
from retrieve.search import Resources, hybrid_search, load_resources  # noqa: E402
from verify import SAFE_FALLBACK, verify_answer  # noqa: E402
from verify.l1_arithmetic import ArithmeticAnnotation, annotate_arithmetic  # noqa: E402
from verify.tag_normalize import (  # noqa: E402
    TagRecovery,
    cited_source_files,
    normalize_answer_tags,
    recover_malformed_tags,
)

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
    index_name: str  # 어느 인덱스(guide/product)에서 검색했는지
    query: str
    hybrid_chunk_ids: list[str]
    cited_documents: list[dict]
    suggested_queries: list[str]
    dropped_count: int
    # E1' 순열 재질의 기록([[68]]). 리랭커를 거치지 않는 도구(lookup_fund/rank_funds)와
    # 순열이 발동하지 않은 호출에서는 None. 외부 /answer 스키마에는 노출하지 않는다.
    permutation_log: dict | None = None


@dataclass
class PipelineResult:
    question: str
    answer: str  # <doc-id> 태그가 포함된 최종 답변
    cited_documents: list[dict]  # retrieved_context 재료 (전체 라운드 통합, 중복 제거)
    thinking_content: str | None  # think_trace 재료
    retrieval_steps: list[RetrievalStep]  # think_trace 재료
    arithmetic_annotations: list[ArithmeticAnnotation]  # think_trace 재료 (L1 산술 재검증)
    tag_recovery_log: list[TagRecovery]  # think_trace 재료 (malformed 태그 복구 시도 기록)
    verify_summary: str  # think_trace 재료 (L0/L2 판정 요약 1줄 — 모델 CoT 아님)
    retry_note: str | None  # think_trace 재료 (응답 잘림 감지·재시도 결과 — 근거 부족과 구분)
    # 집계용 구조화 실패 상태(프로젝트 지침 B-1). None이면 실패 없음. 외부 API 5개 필드
    # 스키마에는 노출하지 않는다 — tests/results 등 내부 산출물 전용.
    failure_reason: str | None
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


def _make_search_fn(
    resources: Resources,
    top_k: int,
    retrieval_steps: list[RetrievalStep],
    all_cited: dict[str, dict],
    raw_question: str,
) -> SearchFn:
    """resources(guide 또는 product)에 대해 [하이브리드 검색 → 리랭커]를 수행하는
    tool 실행기를 만든다. index_name은 resources에서 그대로 가져와 think_trace에 남긴다.

    raw_question(P2, docs/decisions.md #70)은 사용자 원문 질문이다. 모델이 만든 tool
    질의만으로 검색하면 사용자가 물은 하위질문이 통째로 빠질 수 있어(T-014), 원문의
    BM25 랭킹을 후보 융합에 하나 더 넣는다. 로컬 인덱스라 추가 API 호출은 없다."""
    def search_fn(query: str) -> tuple[list[dict], list[str]]:
        hybrid_results = hybrid_search(query, resources, top_k, extra_bm25_queries=[raw_question])
        outcome: RerankOutcome = rerank_search_results(query, hybrid_results)
        hits = cited_chunks(hybrid_results, outcome)

        retrieval_steps.append(RetrievalStep(
            index_name=resources.index_name,
            query=query,
            hybrid_chunk_ids=[r["chunk_id"] for r in hybrid_results],
            cited_documents=outcome.cited_documents,
            suggested_queries=outcome.suggested_queries,
            dropped_count=outcome.dropped_count,
            permutation_log=outcome.permutation_log,
        ))
        for d in outcome.cited_documents:
            all_cited[d["id"]] = d
        return hits, outcome.suggested_queries

    return search_fn


def _make_direct_fn(
    lookup: SearchFn,
    index_name: str,
    retrieval_steps: list[RetrievalStep],
    all_cited: dict[str, dict],
) -> SearchFn:
    """data/parsed_product/*.json을 직접 읽는 도구(lookup_fund 정확 매칭, rank_funds
    조건 집계)를 감싸 retrieval_steps/all_cited에 기록한다. 리랭커를 거치지 않으므로
    반환된 상품 전부가 곧 인용 대상이다 (search_fn과 달리 하위 필터링 단계가 없음)."""
    def direct_fn(query: str) -> tuple[list[dict], list[str]]:
        hits, suggested = lookup(query)
        cited = [{"id": h["chunk_id"], "doc": h["text"]} for h in hits]

        retrieval_steps.append(RetrievalStep(
            index_name=index_name,
            query=query,
            hybrid_chunk_ids=[h["chunk_id"] for h in hits],
            cited_documents=cited,
            suggested_queries=suggested,
            dropped_count=0,
        ))
        for d in cited:
            all_cited[d["id"]] = d
        return hits, suggested

    return direct_fn


def _product_not_ready_fn(query: str) -> tuple[list[dict], list[str]]:
    """product 인덱스가 아직 준비되지 않은 동안 PRODUCT_TOOL 자리를 채우는 스텁.
    빈 검색 결과 대신 suggested_queries로 사유를 알려 모델이 안내문서로 되돌아가게 한다."""
    return [], ["투자설명서(product) 인덱스가 아직 준비되지 않았습니다. search_guide로 다시 시도하세요."]


def try_load_product_resources() -> Resources | None:
    """data/index/product/가 아직 없으면(Phase 2-B 이전) None을 반환한다."""
    try:
        return load_resources("product")
    except FileNotFoundError:
        return None


def run_pipeline(
    question: str,
    guide_resources: Resources,
    product_resources: Resources | None = None,
    top_k: int = TOP_K,
    system_prompt: str | None = None,
) -> PipelineResult:
    reset_usage()
    # rate limit pacing의 요청 단위 예산 시계(docs/decisions.md #71). 토큰 창 대기가
    # 평가 타임아웃(300초)을 잡아먹어 무응답이 되는 것을 막는다 — 예산을 넘기면
    # 기다리지 않고 진행해, 실패하더라도 SAFE_FALLBACK이 제때 나가게 한다.
    start_request()
    retrieval_steps: list[RetrievalStep] = []
    all_cited: dict[str, dict] = {}  # chunk_id -> {"id","doc"}, 여러 라운드에 걸친 중복 제거

    search_fns: dict[str, SearchFn] = {
        "search_guide": _make_search_fn(guide_resources, top_k, retrieval_steps, all_cited, question),
        "search_product": (
            _make_search_fn(product_resources, top_k, retrieval_steps, all_cited, question)
            if product_resources is not None
            else _product_not_ready_fn
        ),
        # lookup_fund/rank_funds는 FAISS/BM25 인덱스가 아니라 data/parsed_product/*.json을
        # 직접 읽으므로 product_resources 준비 여부와 무관하게 항상 등록한다.
        "lookup_fund": _make_direct_fn(lookup_fund, "product_exact", retrieval_steps, all_cited),
        "rank_funds": _make_direct_fn(rank_funds, "product_rank", retrieval_steps, all_cited),
    }

    outcome = run_rag_reasoning(
        question,
        search_fns,
        tools=[GUIDE_TOOL, PRODUCT_TOOL, LOOKUP_FUND_TOOL, RANK_FUNDS_TOOL],
        system_prompt=system_prompt,
    )

    usage = get_usage()

    if outcome.truncated:
        # 재시도 1회까지 소진하고도 응답이 잘렸거나 태그가 손상됨 — 부분 답변은
        # 결론·인용 태그가 함께 소실될 수 있어 쓰지 않는다(잘림과 근거 부족을 구분해
        # 기록: L2 실패가 아니라 "잘림"이 원인임을 verify_summary에 명시한다).
        return PipelineResult(
            question=question,
            answer=SAFE_FALLBACK,
            cited_documents=list(all_cited.values()),
            thinking_content=outcome.thinking_content,
            retrieval_steps=retrieval_steps,
            arithmetic_annotations=[],
            tag_recovery_log=[],
            verify_summary=f"L1.5 실패({outcome.retry_note}) → SAFE_FALLBACK 대체",
            retry_note=outcome.retry_note,
            failure_reason=outcome.failure_reason or "truncated",
            tool_call_log=outcome.tool_call_log,
            rounds_used=outcome.rounds_used,
            token_usage=usage,
            cost_krw=estimate_cost(usage),
        )

    # cited_source_files()로 all_cited를 답변 태그와 같은 granularity(원본 파일명)로
    # 맞춘 allowlist. 아래 태그 복구(recover_malformed_tags)와 최종 L2(verify_answer)가
    # 동일한 allowlist를 공유해야 한다(docs/decisions.md #19).
    cited_ids = cited_source_files(list(all_cited.values()))
    # malformed 태그 복구(docs/decisions.md #29~#30) — L2를 우회하지 않는 L2 이전의
    # 보수적 정규화. normalize_answer_tags()보다 먼저 호출해야 한다: XML 속성형/">"
    # 누락형 둘 다 기존 TAG_RE에도 우연히 매칭돼(태그명 자리에 "doc"나 'id="..."'가
    # 그대로 들어가) normalize_answer_tags()가 원본 ID를 복원하지 못한 채 지나친다.
    recovered_answer, tag_recovery_log = recover_malformed_tags(outcome.answer, cited_ids)
    normalized_answer = normalize_answer_tags(recovered_answer)
    # 근거 문서 자체의 산술 오류(docs/decisions.md #12)가 인용 태그를 타고 전파되는
    # 것을 막기 위해, 태그 정규화가 끝난 뒤 계산식을 재검증해 필요 시 태그 밖에
    # 계산 근거를 덧붙인다(docs/decisions.md #13).
    arithmetic_answer, arithmetic_annotations = annotate_arithmetic(normalized_answer)
    # L0(빈 답변)/L2(근거성) 검증 — 복구 후에도 근거 없는 인용이나 근거 0건이면
    # SAFE_FALLBACK으로 대체한다(docs/decisions.md #19).
    final_answer, verify_summary = verify_answer(arithmetic_answer, cited_ids)
    # L0/L2가 SAFE_FALLBACK으로 대체했다면 RAG Reasoning 층의 사유(있다면)를 우선하고,
    # 없으면 검증 층 자체의 실패("근거 없음"/"근거에 없는 인용")로 기록한다. 과도한
    # 세분화를 피하기 위해 L0/L2를 하나의 값("verification_failed")으로 묶는다.
    failure_reason = outcome.failure_reason
    if failure_reason is None and ("L0 실패" in verify_summary or "L2 실패" in verify_summary):
        failure_reason = "verification_failed"

    # 조건부 추천 질의(§2-마)에 answer_policy.md §3의 ①·④를 코드로 부착한다.
    # 검증 이후에 실행한다 — 붙이는 문장이 전부 질문·고지라 인용이 필요 없고,
    # L2가 이미 통과시킨 태그 집합을 건드리지 않기 위함이다. SAFE_FALLBACK에는
    # 붙이지 않는다(답변 없이 조건만 나열하면 §1-1 "되묻고 끝내지 않는다" 위반).
    if final_answer != SAFE_FALLBACK:
        # rank_funds를 쓴 답변에는 정렬 축의 커버리지 한계를 코드가 덧붙인다.
        # 실측(2026-09-01): tool 결과에 [미확보 37건]과 "단정하지 마세요"를 함께
        # 넘겼는데도 모델이 "수익률이 가장 높은 펀드는 …입니다"로 단정했다
        # (지표 7 위반). 수치는 데이터에서 재계산하므로 hedging 문구가 아니다.
        for q in dict.fromkeys(s.query for s in retrieval_steps if s.index_name == "product_rank"):
            caveat = coverage_caveat(q)
            if caveat and caveat not in final_answer:
                final_answer += f"\n\n{caveat}"
                verify_summary += " / rank_funds 커버리지 한계 고지 부착(코드 생성)"
        final_answer, scaffold_applied = apply_conditional_scaffold(question, final_answer)
        if scaffold_applied:
            verify_summary += " / 조건부 추천 질의 → §3 전제조건·확인항목 부착(코드 생성)"

    return PipelineResult(
        question=question,
        answer=final_answer,
        cited_documents=list(all_cited.values()),
        thinking_content=outcome.thinking_content,
        retrieval_steps=retrieval_steps,
        arithmetic_annotations=arithmetic_annotations,
        tag_recovery_log=tag_recovery_log,
        verify_summary=verify_summary,
        retry_note=outcome.retry_note,
        failure_reason=failure_reason,
        tool_call_log=outcome.tool_call_log,
        rounds_used=outcome.rounds_used,
        token_usage=usage,
        cost_krw=estimate_cost(usage),
    )


def main():
    guide_resources = load_resources("guide")
    product_resources = try_load_product_resources()
    result = run_pipeline(
        "연금저축이랑 IRP에 넣으면 세액공제 얼마까지 되나요?", guide_resources, product_resources,
    )
    print(result.answer)
    print(result.cost_krw)


if __name__ == "__main__":
    main()
