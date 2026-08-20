"""FastAPI 진입점 — GET /answer 단일 엔드포인트.

파이프라인: [0] 가드레일 → [1] 검색 → [2] 리랭커 → [3] RAG Reasoning → [4] L0~L3 검증 → JSON
각 단계는 src/ingest, src/retrieve, src/verify, src/clova 모듈에서 구현한다.
"""
from fastapi import FastAPI
from pydantic import BaseModel

from verify import guard_input, verify_answer

app = FastAPI(title="연금 AI Agent")


class AnswerResponse(BaseModel):
    question_id: str
    question: str
    retrieved_context: str
    think_trace: str
    answer: str


@app.get("/answer", response_model=AnswerResponse)
def answer(question_id: str, question: str) -> AnswerResponse:
    blocked = guard_input(question)
    if blocked is not None:
        return AnswerResponse(
            question_id=question_id,
            question=question,
            retrieved_context="",
            think_trace="[0] 입력 가드레일에서 차단",
            answer=blocked,
        )

    # TODO(Phase 2-A/2-B): retrieve → rerank → rag-reasoning 연결
    retrieved_context = ""
    think_trace = ""
    draft_answer = "아직 구현되지 않은 파이프라인입니다."

    result = verify_answer(draft_answer, retrieved_context)

    return AnswerResponse(
        question_id=question_id,
        question=question,
        retrieved_context=retrieved_context,
        think_trace=think_trace,
        answer=result,
    )
