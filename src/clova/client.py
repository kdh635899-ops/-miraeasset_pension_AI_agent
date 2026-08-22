"""CLOVA Studio API 클라이언트.

공통 요청 로직(헤더 생성, 재시도, 에러 처리)은 build_headers()/post_with_retry()로
분리해 리랭커·RAG Reasoning·Segmentation·Embedding에서도 재사용한다.

Chat Completions v3 스펙 (2026-08-21 공식 문서 확인):
https://api.ncloud-docs.com/docs/clovastudio-chatcompletionsv3
- URL: {CLOVA_CHAT_ENDPOINT}/{model}  (예: .../v3/chat-completions/HCX-005)
- 헤더: Authorization: Bearer {key} (필수), X-NCP-CLOVASTUDIO-REQUEST-ID (선택),
  Content-Type: application/json (필수), Accept 생략 시 기본 JSON 응답
  (Accept: text/event-stream 지정 시에만 SSE 스트리밍 — 본 클라이언트는 비스트리밍만 사용)
- 응답: {"status": {...}, "result": {"message": {"content": str},
  "usage": {"promptTokens", "completionTokens", "totalTokens"}}}
"""
import os
import time
import uuid
from dataclasses import dataclass

import requests
from dotenv import load_dotenv

load_dotenv()

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# 파이프라인 전체(임베딩/리랭커/RAG Reasoning)에 걸친 누적 토큰 사용량.
# 호출 지점마다 따로 합산하지 않도록 client.py를 단일 집계 지점으로 둔다.
_usage: dict[str, dict[str, int]] = {
    "embedding": {"input_tokens": 0, "calls": 0},
    "reranker": {"input_tokens": 0, "output_tokens": 0, "calls": 0},
    "rag_reasoning": {"input_tokens": 0, "output_tokens": 0, "calls": 0},
}


def reset_usage() -> None:
    for stage in _usage.values():
        for key in stage:
            stage[key] = 0


def get_usage() -> dict[str, dict[str, int]]:
    return {stage: dict(counts) for stage, counts in _usage.items()}


@dataclass
class ChatResult:
    text: str
    input_tokens: int
    output_tokens: int
    total_tokens: int


def build_headers(accept_json: bool = True) -> dict:
    """CLOVA Studio 공통 요청 헤더. Request-ID는 매 호출마다 새로 생성한다."""
    api_key = os.getenv("CLOVA_STUDIO_API_KEY")
    if not api_key:
        raise RuntimeError("CLOVA_STUDIO_API_KEY가 .env에 설정되어 있지 않습니다.")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "X-NCP-CLOVASTUDIO-REQUEST-ID": uuid.uuid4().hex,
        "Content-Type": "application/json",
    }
    if accept_json:
        headers["Accept"] = "application/json"
    return headers


def post_with_retry(
    url: str,
    headers: dict,
    body: dict,
    timeout: int = 60,
    max_retries: int = 3,
) -> dict:
    """429/5xx만 재시도(지수 백오프), 4xx는 즉시 실패. 응답 JSON을 반환한다."""
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as e:
            last_error = e
        else:
            if resp.status_code < 400:
                return resp.json()
            if resp.status_code not in _RETRYABLE_STATUS:
                resp.raise_for_status()
            last_error = requests.HTTPError(
                f"{resp.status_code} {resp.reason}: {resp.text[:500]}", response=resp
            )

        if attempt < max_retries - 1:
            time.sleep(2**attempt)  # 1s, 2s, 4s

    raise last_error


def chat_completion(
    messages: list[dict],
    temperature: float = 0.5,
    max_tokens: int = 256,
    top_p: float = 0.8,
    model: str = "HCX-005",
    timeout: int = 60,
) -> ChatResult:
    """HCX Chat Completions 비스트리밍 호출."""
    endpoint = os.getenv("CLOVA_CHAT_ENDPOINT")
    if not endpoint:
        raise RuntimeError("CLOVA_CHAT_ENDPOINT가 .env에 설정되어 있지 않습니다.")
    url = f"{endpoint}/{model}"

    body = {
        "messages": messages,
        "topP": top_p,
        "maxTokens": max_tokens,
        "temperature": temperature,
    }
    data = post_with_retry(url, build_headers(), body, timeout=timeout)

    result = data["result"]
    usage = result["usage"]
    return ChatResult(
        text=result["message"]["content"],
        input_tokens=usage["promptTokens"],
        output_tokens=usage["completionTokens"],
        total_tokens=usage["totalTokens"],
    )


@dataclass
class EmbeddingResult:
    vector: list[float]
    input_tokens: int


def embed(text: str, timeout: int = 30) -> EmbeddingResult:
    """CLOVA Embedding V2 (bge-m3 기반, 1024차원, 최대 8192토큰) 호출.

    요청: {"text": "..."}  응답: {"result": {"embedding": [...], "inputTokens": N}}
    (공식 문서 기준 필드명. inputTokens 필드가 없는 응답도 대비해 0으로 대체한다.)
    """
    endpoint = os.getenv("CLOVA_EMBEDDING_ENDPOINT")
    if not endpoint:
        raise RuntimeError("CLOVA_EMBEDDING_ENDPOINT가 .env에 설정되어 있지 않습니다.")
    data = post_with_retry(endpoint, build_headers(), {"text": text}, timeout=timeout)
    result = data["result"]
    input_tokens = result.get("inputTokens", 0)
    _usage["embedding"]["input_tokens"] += input_tokens
    _usage["embedding"]["calls"] += 1
    return EmbeddingResult(vector=result["embedding"], input_tokens=input_tokens)


@dataclass
class RerankResult:
    text: str
    cited_documents: list[dict]
    suggested_queries: list[str]
    input_tokens: int
    output_tokens: int
    total_tokens: int


def rerank(query: str, documents: list[dict], max_tokens: int = 1024, timeout: int = 60) -> RerankResult:
    """CLOVA 리랭커 (공식 문서 확인, 2026-08-21):
    https://api.ncloud-docs.com/docs/clovastudio-reranker

    요청: {"documents": [{"id","doc"}, ...], "query": str, "maxTokens": int}
    (최대 입력 128,000토큰 / 최대 출력 4,096토큰)
    응답: {"result": {"result": str(<doc-id> 태그 포함 답변),
      "citedDocuments": [{"id","doc"}], "suggestedQueries": [str],
      "usage": {"promptTokens","completionTokens","totalTokens"}}}
    """
    endpoint = os.getenv("CLOVA_RERANKER_ENDPOINT")
    if not endpoint:
        raise RuntimeError("CLOVA_RERANKER_ENDPOINT가 .env에 설정되어 있지 않습니다.")
    body = {"documents": documents, "query": query, "maxTokens": max_tokens}
    data = post_with_retry(endpoint, build_headers(), body, timeout=timeout)
    result = data["result"]
    usage = result["usage"]
    _usage["reranker"]["input_tokens"] += usage["promptTokens"]
    _usage["reranker"]["output_tokens"] += usage["completionTokens"]
    _usage["reranker"]["calls"] += 1
    return RerankResult(
        text=result["result"],
        cited_documents=result.get("citedDocuments", []),
        suggested_queries=result.get("suggestedQueries", []),
        input_tokens=usage["promptTokens"],
        output_tokens=usage["completionTokens"],
        total_tokens=usage["totalTokens"],
    )


@dataclass
class RagReasoningResult:
    role: str
    content: str
    thinking_content: str | None
    tool_calls: list[dict]
    input_tokens: int
    output_tokens: int
    total_tokens: int


def rag_reasoning(
    messages: list[dict],
    tools: list[dict],
    tool_choice: str | dict = "auto",
    max_tokens: int = 1024,
    temperature: float = 0.5,
    timeout: int = 60,
) -> RagReasoningResult:
    """CLOVA RAG Reasoning (Function calling 방식, 공식 문서 확인, 2026-08-21):
    https://api.ncloud-docs.com/docs/clovastudio-ragreasoning

    요청: {"messages": [...], "tools": [...], "toolChoice", "maxTokens"}
    (maxTokens는 1024 <= maxTokens < 4096. 최대 입력 128,000토큰)
    role:tool 메시지의 content는 {"search_result": [{"id","doc"}, ...]}를
    json.dumps한 문자열이어야 한다 (호출부 책임).
    응답: {"result": {"message": {"role","content","thinkingContent","toolCalls"},
      "usage": {"promptTokens","completionTokens","totalTokens"}}}
    """
    endpoint = os.getenv("CLOVA_RAG_REASONING_ENDPOINT")
    if not endpoint:
        raise RuntimeError("CLOVA_RAG_REASONING_ENDPOINT가 .env에 설정되어 있지 않습니다.")
    body = {
        "messages": messages,
        "tools": tools,
        "toolChoice": tool_choice,
        "maxTokens": max_tokens,
        "temperature": temperature,
    }
    data = post_with_retry(endpoint, build_headers(), body, timeout=timeout)
    message = data["result"]["message"]
    usage = data["result"]["usage"]
    _usage["rag_reasoning"]["input_tokens"] += usage["promptTokens"]
    _usage["rag_reasoning"]["output_tokens"] += usage["completionTokens"]
    _usage["rag_reasoning"]["calls"] += 1
    return RagReasoningResult(
        role=message["role"],
        content=message.get("content", ""),
        thinking_content=message.get("thinkingContent"),
        tool_calls=message.get("toolCalls") or [],
        input_tokens=usage["promptTokens"],
        output_tokens=usage["completionTokens"],
        total_tokens=usage["totalTokens"],
    )


def _demo() -> None:
    headers = build_headers()
    assert headers["Authorization"].startswith("Bearer ")
    h1 = build_headers()["X-NCP-CLOVASTUDIO-REQUEST-ID"]
    h2 = build_headers()["X-NCP-CLOVASTUDIO-REQUEST-ID"]
    assert h1 != h2, "Request-ID는 호출마다 달라야 함"


if __name__ == "__main__":
    _demo()
    print("ok")
