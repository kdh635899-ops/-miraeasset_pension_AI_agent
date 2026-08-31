"""조건부 추천 정책(answer_policy.md §2-마/§3) system 메시지 주입 A/B 실험.

배경: 코드 전수 확인 결과 answer_policy.md의 정책 문구가 어디에도 모델 프롬프트에
전달되지 않는다(messages에 system 메시지 자체가 없음) — T-031/032/033/034
(conditional_answer 기대) 카테고리가 0~1/4로 실패하는 것과 정합적이다.

⚠️ decisions.md #27/#28: "인용 태그 형식"을 system 메시지로 지시하는 개입은
악화(invalid_citation 0%→75%)로 확인됐다. 이번 실험은 그것과 다른 표면(인용 메커니즘이
아니라 조건부 추천의 구조/어조)을 건드리므로 같은 결과를 가정하지 않고 직접 재측정한다.
production(pipeline.run_pipeline)의 system_prompt 기본값은 None이라 이 스크립트를
실행하지 않는 한 실제 서비스 동작에는 영향이 없다.

실행: python scripts/experiments/conditional_recommendation_ab.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402

CANDIDATE_SYSTEM_PROMPT = (
    "사용자가 조건(위험 성향, 투자기간, 수수료 민감도 등)을 밝히지 않고 "
    "'추천해주세요'처럼 상품을 골라달라고 하면, 특정 상품 하나를 단정적으로 "
    "지목하지 마세요. 먼저 어떤 기준에 따라 답이 달라지는지 밝히고, 그 기준별로 "
    "달라지는 결론을 제시한 뒤, 정확한 안내를 위해 사용자에게 필요한 정보를 "
    "되묻는 질문으로 답변을 마무리하세요."
)

TARGET_QUESTIONS = {
    "T-031": "좋은 연금저축펀드 하나 추천해주세요.",
    "T-032": "안정적이고 수수료 낮은 채권형 펀드로 추천해주세요.",
    "T-033": "은퇴를 준비 중인 60대인데 연금 상품을 어떻게 골라야 하나요?",
    "T-034": "IRP에 편입 가능한 펀드 중에 수익률이 가장 높은 걸로 알려주세요.",
}

# 회귀 확인용 — 정상 "answer"/"answer_with_limit" 문항이 B로 인해 불필요하게
# 장황해지거나(역질문 남발) 형식이 흐트러지는지만 육안 확인(자동 채점 아님)
REGRESSION_QUESTIONS = {
    "T-006": "연금저축 세액공제 한도가 얼마인가요?",
    "T-025": "신영밸류고배당증권자투자신탁이랑 KCGI코리아증권투자신탁1호 수익률을 비교해줘",
    "T-021": "하나파워e 단기채증권자투자신탁의 최근 수익률이 어떻게 되나요?",
}

REPS = 2


def run_variant(label: str, question_id: str, question: str, guide, product, system_prompt) -> None:
    try:
        result = run_pipeline(question, guide, product, system_prompt=system_prompt)
        has_q = "?" in result.answer
        print(f"[{label}] {question_id} has_question_mark={has_q} answer=\n{result.answer}\n{'-'*60}")
    except Exception as e:  # noqa: BLE001 — 429 등 1건 실패로 A/B 전체를 죽이지 않는다
        print(f"[{label}] {question_id} !! 오류: {e}\n{'-'*60}")
    time.sleep(4)


def main() -> None:
    guide = load_resources("guide")
    product = try_load_product_resources()

    for qid, q in TARGET_QUESTIONS.items():
        print(f"\n{'='*70}\n{qid}: {q}\n{'='*70}")
        for rep in range(REPS):
            run_variant(f"A rep{rep+1}", qid, q, guide, product, system_prompt=None)
        for rep in range(REPS):
            run_variant(f"B rep{rep+1}", qid, q, guide, product, system_prompt=CANDIDATE_SYSTEM_PROMPT)

    print(f"\n{'='*70}\n회귀 확인(B만, 정상 answer 문항)\n{'='*70}")
    for qid, q in REGRESSION_QUESTIONS.items():
        run_variant("B", qid, q, guide, product, system_prompt=CANDIDATE_SYSTEM_PROMPT)


if __name__ == "__main__":
    main()
