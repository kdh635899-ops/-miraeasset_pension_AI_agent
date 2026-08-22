"""리랭커 + RAG Reasoning 연동 파이프라인 스모크 테스트.

각 질의마다: 하이브리드 검색 top20 → 리랭커 citedDocuments → thinkingContent
→ 최종 답변 → 단계별 토큰 사용량/비용을 출력한다.

확인 목적:
- 도메인 밖 질의(4번)에서 citedDocuments가 비는지 (한계 고지 판정 근거)
- 답변에 <doc-id> 태그가 실제로 박히는지
- 세액공제 질의(2번)에서 xlsx 출처(doc33.pptx 등)가 인용되는지

실행: python scripts/test_pipeline.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from pipeline import run_pipeline  # noqa: E402
from retrieve.search import load_resources  # noqa: E402

QUESTIONS = [
    "DC와 DB, 퇴직금이 정해지는 방식이랑 운용 주체가 어떻게 다른가요?",
    "연금저축이랑 IRP에 넣으면 세액공제 얼마까지 되나요? 다 합쳐서요.",
    "중도인출 하면 어떤 불이익이 있나요?",
    "오늘 서울 날씨 알려줘",
]


def print_result(question: str, result) -> None:
    print(f"\n{'=' * 80}\n질의: {question}\n{'=' * 80}")

    for i, step in enumerate(result.retrieval_steps, start=1):
        print(f"\n--- 검색 라운드 {i}: 검색어 = {step.query!r} ---")
        print(f"하이브리드 검색 top20 chunk_id: {step.hybrid_chunk_ids}")
        print(f"리랭커 citedDocuments: {len(step.cited_documents)}개 "
              f"(top20 중 {len(step.hybrid_chunk_ids)}개 → {len(step.cited_documents)}개로 축소)")
        for d in step.cited_documents:
            print(f"  - {d['id']}")
        if step.suggested_queries:
            print(f"suggestedQueries: {step.suggested_queries}")
        if step.dropped_count:
            print(f"(토큰 예산 초과로 {step.dropped_count}개 잘림)")

    print(f"\n--- thinkingContent ---\n{result.thinking_content}")
    print(f"\n--- 최종 답변 ({result.rounds_used}라운드 소요) ---\n{result.answer}")

    print("\n--- 단계별 토큰 사용량 / 비용 ---")
    for stage, counts in result.token_usage.items():
        print(f"  {stage}: {counts} -> {result.cost_krw[stage]}원")
    print(f"  합계: {result.cost_krw['total']}원")


def main() -> None:
    resources = load_resources()
    grand_total = 0.0
    for question in QUESTIONS:
        result = run_pipeline(question, resources)
        print_result(question, result)
        grand_total += result.cost_krw["total"]

    print(f"\n{'=' * 80}\n전체 {len(QUESTIONS)}개 질의 총 비용: {grand_total:.2f}원\n{'=' * 80}")


if __name__ == "__main__":
    main()
