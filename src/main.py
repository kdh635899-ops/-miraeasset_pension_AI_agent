"""FastAPI 진입점 — GET /answer 단일 엔드포인트.

파이프라인: [0] 가드레일 → [1] 검색 → [2] 리랭커 → [3] RAG Reasoning → [4] L0~L2 검증 → JSON
[1]~[3]은 pipeline.run_pipeline()이 담당한다(src/retrieve, src/generate, src/verify 조합).

주의: 이전 버전은 이 엔드포인트가 run_pipeline()을 전혀 호출하지 않는 하드코딩
스텁이었다 — 모든 질의가 항상 verify_answer(고정 placeholder, "")를 거쳐 SAFE_FALLBACK만
반환했다. git history로 확인한 결과 이는 리팩터링 중 끊긴 회귀가 아니라 최초 커밋부터
미완성이던 스텁이다(docs/decisions.md 참조).
"""
import logging
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from dotenv import load_dotenv  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402
from verify import SAFE_FALLBACK, guard_input  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent

_REQUIRED_ENV_VARS = [
    "CLOVA_STUDIO_API_KEY",
    "CLOVA_CHAT_ENDPOINT",
    "CLOVA_RAG_REASONING_ENDPOINT",
    "CLOVA_RERANKER_ENDPOINT",
    "CLOVA_SEGMENTATION_ENDPOINT",
    "CLOVA_EMBEDDING_ENDPOINT",
]

_REQUIRED_INDEX_FILES = [
    "data/index/guide/bm25.pkl",
    "data/index/guide/id_map.json",
    "data/index/guide/vectors.faiss",
    "data/index/product/bm25.pkl",
    "data/index/product/id_map.json",
    "data/index/product/vectors.faiss",
    "data/index/product/chunks.jsonl",
    "data/chunks/chunks.jsonl",
]


def _validate_startup_requirements() -> None:
    """필수 환경변수·인덱스 파일 존재를 기동 시점에 확인한다(값은 검사하지 않고
    존재 여부만 확인 — API 호출로 키를 검증하지 않는다). .env 누락이 조용히
    200 + SAFE_FALLBACK으로 감춰지면 평가 중 전 문항 0점을 아무도 못 알아채므로,
    기존 리소스 로딩(load_resources 등)보다 먼저 실행해 즉시 프로세스를 종료한다."""
    load_dotenv()
    missing_env = [name for name in _REQUIRED_ENV_VARS if not os.getenv(name, "").strip()]
    missing_files = [p for p in _REQUIRED_INDEX_FILES if not (_ROOT / p).exists()]
    if missing_env or missing_files:
        if missing_env:
            logger.error("필수 환경변수 누락: %s", ", ".join(missing_env))
        if missing_files:
            logger.error("필수 인덱스 파일 누락: %s", ", ".join(missing_files))
        sys.exit(1)


_validate_startup_requirements()

app = FastAPI(title="연금 AI Agent")

# 서버 기동 시 1회만 로드 — 요청마다 인덱스를 다시 읽지 않는다(평가 API는 순차 1건씩
# 호출되므로 동시성 걱정은 없지만, 매 요청 파일 I/O는 불필요한 지연이다).
_guide_resources = load_resources("guide")
_product_resources = try_load_product_resources()


class AnswerResponse(BaseModel):
    question_id: str
    question: str
    retrieved_context: str
    think_trace: str
    answer: str


def _build_retrieved_context(result) -> str:
    """cited_documents([{"id","doc"}, ...])를 하나의 문자열로 합친다 (API 필드는 전부 string)."""
    if not result.cited_documents:
        return ""
    return "\n\n".join(f"[{d['id']}]\n{d['doc']}" for d in result.cited_documents)


def _build_think_trace(result) -> str:
    """think_trace는 모델의 raw thinkingContent를 그대로 옮기는 게 아니라, 검색·검증
    단계를 코드가 구조화해 조립한다(평가지표 5 대응, 프로젝트 지침 아키텍처 절 참조)."""
    lines = []
    for i, step in enumerate(result.retrieval_steps, start=1):
        lines.append(
            f"[{i}] {step.index_name} 조회: '{step.query}' → 근거 {len(step.cited_documents)}건"
            + (" (리랭커 0건 → 검색 상위 후보로 대체)" if step.fallback_used else "")
            + (f" (제안 재검색어: {step.suggested_queries})" if step.suggested_queries else "")
        )
    if result.thinking_content:
        lines.append(f"[모델 사고 요약] {result.thinking_content}")
    if result.arithmetic_annotations:
        lines.append(f"[L1 산술검증] 원문 산술 오류 {len(result.arithmetic_annotations)}건 보정")
    if result.tag_recovery_log:
        ok = Counter(r.pattern for r in result.tag_recovery_log if r.recovered)
        fail = sum(1 for r in result.tag_recovery_log if not r.recovered)
        detail = ", ".join(f"{p} {n}건" for p, n in ok.items()) or "복구 없음"
        note = f" / 복구 실패 {fail}건(원문 유지)" if fail else ""
        lines.append(f"[태그 복구] {detail}{note}")
    if result.retry_note:
        lines.append(f"[잘림 감지] {result.retry_note}")
    lines.append(f"[검증] {result.verify_summary}")
    return "\n".join(lines)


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

    # 범위 주의: 이 try는 run_pipeline() 호출만 감싼다. FastAPI 요청 검증 오류(파라미터
    # 누락 등)·서버 기동 실패·인덱스 로딩 실패는 여기서 감추지 않고 그대로 노출한다
    # (프로젝트 지침 "에러 시 500 대신 정상 스키마의 안전 응답" 원칙은 파이프라인 처리
    # 예외에 한정 — 운영 장애까지 200으로 감추면 디버깅·장애 탐지가 불가능해진다).
    try:
        result = run_pipeline(question, _guide_resources, _product_resources)
    except Exception:
        # 예외 클래스·stack trace는 서버 로그에만 남긴다. 응답에는 일반 상태 문구만
        # 노출한다(구체적 exception message·내부 경로 노출 금지).
        logger.exception("run_pipeline failed (question_id=%s)", question_id)
        return AnswerResponse(
            question_id=question_id,
            question=question,
            retrieved_context="",
            think_trace="[pipeline_error_safe_fallback]",
            answer=SAFE_FALLBACK,
        )

    return AnswerResponse(
        question_id=question_id,
        question=question,
        retrieved_context=_build_retrieved_context(result),
        think_trace=_build_think_trace(result),
        answer=result.answer,
    )
