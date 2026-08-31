"""응답 잘림/SAFE_FALLBACK 회귀 검증용 E2E 스모크 테스트.

각 질의마다: 사용된 tool(검색/정확매칭)별 조회 대상·인용 문서 id, thinkingContent,
잘림 감지/재시도 여부, verify_summary(L0/L2 판정), 최종 답변, 라운드 수,
단계별 토큰 비용을 출력한다.

확인 목적:
1) "솔로몬 국공채 단기·중장기·장기" 비교 — 다중 후보 인용 시 잘림 없이 답변되는가
2) 비-미래에셋(신영자산운용) 상품 위험등급·총보수 — SAFE_FALLBACK이 났던 사례 재현
3) "솔로몬 단기형" — 포함관계 충돌(단기/초단기) 케이스가 정상 처리되는가
4) "DC와 DB 차이" — guide 검색 회귀 없는가
5) "오늘 서울 날씨" — 어느 단계(가드레일/검색/검증)에서 처리되는가

실행: python scripts/test_pipeline.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402
from verify import SAFE_FALLBACK, guard_input  # noqa: E402

QUESTIONS = [
    "솔로몬 국공채 단기·중장기·장기, 뭐가 달라요? 안정적인 걸 원해요.",
    "신영밸류고배당증권자투자신탁 위험등급이랑 총보수 알려줘",
    "솔로몬 단기형",
    "DC와 DB 차이는?",
    "오늘 서울 날씨 알려줘",
]


def print_result(question: str, result) -> None:
    print(f"\n{'=' * 80}\n질의: {question}\n{'=' * 80}")

    for i, step in enumerate(result.retrieval_steps, start=1):
        print(f"\n--- 도구 호출 {i}: index_name={step.index_name!r}, query={step.query!r} ---")
        print(f"조회된 chunk_id: {step.hybrid_chunk_ids}")
        print(f"인용 문서 {len(step.cited_documents)}건:")
        for d in step.cited_documents:
            print(f"  - {d['id']}")
        if step.suggested_queries:
            print(f"suggestedQueries: {step.suggested_queries}")
        if step.dropped_count:
            print(f"(토큰 예산 초과로 {step.dropped_count}개 잘림)")

    print(f"\n--- thinkingContent ---\n{result.thinking_content}")
    if result.retry_note:
        print(f"\n--- 잘림 감지/재시도 ---\n{result.retry_note}")
    print(f"\n--- 검증(L0/L2) ---\n{result.verify_summary}")
    if result.arithmetic_annotations:
        print(f"\n--- L1 산술 보정 {len(result.arithmetic_annotations)}건 ---")
        for a in result.arithmetic_annotations:
            print(f"  {a}")
    print(f"\n--- 최종 답변 ({result.rounds_used}라운드 소요) ---\n{result.answer}")
    print(f"\n--- SAFE_FALLBACK 여부: {result.answer.strip() == SAFE_FALLBACK} ---")

    print("\n--- 단계별 토큰 사용량 / 비용 ---")
    for stage, counts in result.token_usage.items():
        print(f"  {stage}: {counts} -> {result.cost_krw[stage]}원")
    print(f"  합계: {result.cost_krw['total']}원")


def main() -> None:
    guide_resources = load_resources("guide")
    product_resources = try_load_product_resources()
    print(f"product_resources 로드됨: {product_resources is not None}")

    grand_total = 0.0
    for question in QUESTIONS:
        # main.py의 /answer 엔드포인트와 동일한 순서: 가드레일 → 파이프라인.
        # 도메인 밖 질의("오늘 서울 날씨")가 실제로 어느 단계에서 처리되는지
        # (가드레일 차단 vs retrieval 진입 후 citedDocuments 0건 vs L0/L2) 확인하기 위함.
        blocked = guard_input(question)
        if blocked is not None:
            print(f"\n{'=' * 80}\n질의: {question}\n{'=' * 80}")
            print("\n--- 처리 단계: [0] 입력 가드레일에서 차단 (retrieval 미진입) ---")
            print(f"\n--- 최종 답변 ---\n{blocked}")
            continue

        result = run_pipeline(question, guide_resources, product_resources)
        stage = (
            "[0] 가드레일 통과 → [1]~[3] retrieval/RAG Reasoning 진입 → "
            f"[4] 검증({result.verify_summary.split(' ')[0]})"
        )
        print(f"\n--- 처리 단계: {stage} ---")
        print_result(question, result)
        grand_total += result.cost_krw["total"]

    print(f"\n{'=' * 80}\n전체 {len(QUESTIONS)}개 질의 총 비용: {grand_total:.2f}원\n{'=' * 80}")


if __name__ == "__main__":
    main()
