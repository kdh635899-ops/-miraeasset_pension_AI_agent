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
import logging
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# --------------------------------------------------------------- rate limit ----
# 2026-09-02 응답 헤더 실측(docs/decisions.md #69, x-ratelimit-*): 엔드포인트마다
# 60 requests/60s와 **토큰 상한**이 따로 걸리고, 먼저 걸리는 쪽은 토큰이다.
#   embedding 40,000 tok/60s / reranker 45,000 tok/60s / rag_reasoning 30,000 tok/60s
# 문항 1건이 이 창을 혼자 넘길 수 있어(9/1 게이트: T-011 리랭커 50,370토큰/6호출)
# "문항 사이 sleep"으로는 원리적으로 못 막고, 아래 post_with_retry의 지수 백오프
# (최대 3초)도 60초 창을 넘기지 못한다 → 재시도가 아니라 **pacing**이 필요하다.
#
# 그래서 호출 직전에 60초 슬라이딩 창의 누적 토큰을 보고 필요한 만큼만 잠근다.
# 파이프라인 로직에 sleep을 흩뿌리지 않고 API 호출이 전부 지나가는 이 한 곳에 둔다.
RATE_LIMITS = {"embedding": 40_000, "reranker": 45_000, "rag_reasoning": 30_000}
RATE_WINDOW = 60.0   # 초 (x-ratelimit-reset-*가 전부 60s)
RATE_SAFETY = 0.8    # 상한의 80%만 쓴다 (추정 오차·서버측 창 정렬 차이 여유분)
RATE_MAX_REQUESTS = 48  # 60 req/60s의 80%
# 429가 실제로 떴을 때 1회 대기 상한(초). pacing이 켜져 있으면 429는 "창 정렬 오차"
# 수준이라 창의 절반이면 충분하고, max_retries=3과 곱해도 총 대기가 창 하나를 넘지
# 않는다 — /answer 타임아웃 300초 예산을 지키기 위한 상한이다.
RATE_429_MAX_WAIT = 30.0


# 요청 1건이 pacing 대기에 쓸 수 있는 총 시간(초). 평가 API 타임아웃은 300초인데
# (프로젝트 지침), 실측(2026-09-02) T-036은 리랭커 21회·209,628토큰을 써서 45,000 tok/60s
# 상한상 **어떤 pacing으로도 280초 이상**이 필요했다 — 끝까지 기다리면 413초가 걸려
# 타임아웃으로 무응답이 된다. pacing이 없던 시절엔 같은 문항이 429로 빨리 죽어
# SAFE_FALLBACK(T-036의 정답)을 제때 돌려줬다. 즉 무한정 기다리는 pacing은 일부
# 문항에서 "느린 성공"을 "타임아웃 무응답"으로 **악화**시킨다.
#
# 그래서 예산을 넘기면 더 이상 기다리지 않고 그대로 호출한다 — 429가 나면 재시도가
# 소진되고 상위(main.py)가 정상 스키마의 SAFE_FALLBACK을 타임아웃 전에 반환한다.
# 느리게 맞히는 것보다 제때 안전 응답을 내는 쪽이 낫다는 판단이다.
PACING_BUDGET_SECONDS = float(os.getenv("CLOVA_PACING_BUDGET", "180"))

_request = threading.local()


def start_request(budget_seconds: float = PACING_BUDGET_SECONDS) -> None:
    """요청 1건의 pacing 예산 시계를 시작한다. pipeline.run_pipeline()이 reset_usage()와
    같은 자리에서 호출하므로 서버·하네스·실험 스크립트가 전부 자동으로 적용받는다."""
    _request.deadline = time.monotonic() + budget_seconds


def _pacing_time_left() -> float | None:
    """남은 pacing 예산(초). 예산 시계가 시작되지 않았으면 None(=무제한, 기존 동작)."""
    deadline = getattr(_request, "deadline", None)
    return None if deadline is None else deadline - time.monotonic()


class _TokenPacer:
    """엔드포인트 1개의 60초 슬라이딩 창을 추적해, 다음 호출이 상한을 넘길 것 같으면
    가장 오래된 호출이 창 밖으로 빠질 때까지 잠든다.

    호출 전에는 이번 호출이 몇 토큰일지 알 수 없으므로 **지금까지 관측된 최대치**를
    보수적 추정치로 쓴다. 창이 비어 있으면(=혼자서도 상한을 넘는 호출) 더 기다려도
    소용없으므로 그대로 진행한다.

    uvicorn 단일 워커 가정이지만 FastAPI가 sync 엔드포인트를 스레드풀에서 돌리므로
    상태 갱신만 락으로 감싼다. sleep은 락 밖에서 한다(다른 스레드를 막지 않는다).
    """

    def __init__(self, stage: str, limit: int) -> None:
        self.stage = stage
        self.budget = limit * RATE_SAFETY
        self.events: deque[tuple[float, int]] = deque()  # (단조시각, 토큰수)
        self.peak = 0
        self._lock = threading.Lock()

    def _sleep_needed(self) -> float:
        """지금 호출해도 되면 0, 아니면 자야 할 초. 락 안에서만 호출한다."""
        now = time.monotonic()
        while self.events and now - self.events[0][0] > RATE_WINDOW:
            self.events.popleft()
        if not self.events:
            return 0.0  # 창이 비었다 — 더 기다려도 얻을 게 없다
        used = sum(tok for _, tok in self.events)
        if used + self.peak <= self.budget and len(self.events) < RATE_MAX_REQUESTS:
            return 0.0
        return RATE_WINDOW - (now - self.events[0][0]) + 0.5

    def wait(self) -> None:
        while True:
            with self._lock:
                sleep_for = self._sleep_needed()
                used = sum(tok for _, tok in self.events)
                n = len(self.events)
            if sleep_for <= 0:
                return

            left = _pacing_time_left()
            if left is not None:
                if left <= 0:
                    logger.warning(
                        "[pace] %s: 요청 pacing 예산 소진 → 대기 없이 호출(429 시 재시도가 처리)",
                        self.stage,
                    )
                    return
                sleep_for = min(sleep_for, left)

            logger.info(
                "[pace] %s: 60초창 %d tok/%d req + 예상 %d tok > 예산 %.0f → %.0f초 대기",
                self.stage, used, n, self.peak, self.budget, sleep_for,
            )
            time.sleep(sleep_for)

    def record(self, tokens: int) -> None:
        with self._lock:
            self.events.append((time.monotonic(), tokens))
            self.peak = max(self.peak, tokens)

    def window_reset_wait(self) -> float:
        """429를 실제로 받았을 때 기다릴 시간. 추적 중인 가장 오래된 호출이 창 밖으로
        빠질 때까지가 원칙이고, 추적 정보가 없으면 창 전체를 기다린다."""
        with self._lock:
            now = time.monotonic()
            remaining = RATE_WINDOW - (now - self.events[0][0]) if self.events else RATE_WINDOW
        return min(max(remaining, 1.0), RATE_429_MAX_WAIT)


_PACERS = {stage: _TokenPacer(stage, limit) for stage, limit in RATE_LIMITS.items()}
# 롤백 스위치. 기본 on — 끄면 #69 이전 동작(pacing 없음)으로 돌아간다.
_PACING_ENABLED = os.getenv("CLOVA_PACING", "on").strip().lower() not in {"off", "0", "false", "no"}


def _pacer_for(stage: str | None) -> _TokenPacer | None:
    return _PACERS.get(stage) if (_PACING_ENABLED and stage) else None


def _record_pace(stage: str, tokens: int) -> None:
    """응답에서 실제 토큰 수를 확인한 뒤 창에 기록한다(_usage 집계와는 별개 —
    _usage는 요청마다 reset되지만 rate 창은 요청 경계를 넘어 유지돼야 한다)."""
    pacer = _pacer_for(stage)
    if pacer is not None:
        pacer.record(tokens)


def _retry_delay(resp: "requests.Response | None", pacer: "_TokenPacer | None", attempt: int) -> float:
    """다음 재시도까지 잘 시간. 429는 Retry-After를 최우선으로 존중하고, 없으면
    rate 창 기준으로 기다린다. 그 외(5xx/네트워크)는 기존 지수 백오프 그대로.

    요청 pacing 예산이 남아 있지 않으면 429 대기를 하지 않는다 — 예산이 끝났다는 건
    이미 타임아웃이 가까워 재시도로 회복할 시간이 없다는 뜻이라, 빨리 실패시켜
    상위가 SAFE_FALLBACK을 제때 반환하게 하는 편이 낫다(PACING_BUDGET_SECONDS 주석)."""
    if resp is None or resp.status_code != 429:
        return float(2**attempt)

    left = _pacing_time_left()
    if left is not None and left <= 0:
        return 0.0

    retry_after = resp.headers.get("Retry-After")
    delay = None
    if retry_after:
        try:
            delay = min(max(float(retry_after), 1.0), RATE_429_MAX_WAIT)
        except ValueError:
            delay = None  # HTTP-date 형식은 쓰지 않는다 — 아래 창 기준으로 폴백
    if delay is None:
        delay = pacer.window_reset_wait() if pacer else float(2**attempt)
    return delay if left is None else min(delay, left)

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
    stage: str | None = None,
) -> dict:
    """429/5xx만 재시도(지수 백오프), 4xx는 즉시 실패. 응답 JSON을 반환한다.

    stage(embedding/reranker/rag_reasoning)를 주면 호출 직전에 그 엔드포인트의
    60초 토큰 창을 확인해 pacing하고, 429를 받으면 Retry-After 또는 창 기준으로
    기다린다(_TokenPacer 주석 참조). stage 없이 호출하면 기존 동작 그대로다.
    """
    pacer = _pacer_for(stage)
    last_error: Exception | None = None
    attempts = 0
    for attempt in range(max_retries):
        attempts = attempt + 1
        if pacer is not None:
            pacer.wait()

        resp = None
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as e:
            last_error = e
            logger.warning("%s 요청 실패(attempt %d/%d): %s",
                           stage or "clova", attempt + 1, max_retries, type(e).__name__)
        else:
            if resp.status_code < 400:
                return resp.json()
            if resp.status_code not in _RETRYABLE_STATUS:
                resp.raise_for_status()
            last_error = requests.HTTPError(
                f"{resp.status_code} {resp.reason}: {resp.text[:500]}", response=resp
            )
            logger.warning("%s HTTP %d (attempt %d/%d)%s",
                           stage or "clova", resp.status_code, attempt + 1, max_retries,
                           f" Retry-After={resp.headers.get('Retry-After')}"
                           if resp.status_code == 429 else "")

        if attempt < max_retries - 1:
            delay = _retry_delay(resp, pacer, attempt)
            if delay == 0.0 and resp is not None and resp.status_code == 429:
                # pacing 예산이 끝난 상태의 429 — 기다릴 시간이 없으니 즉시 재시도해봐야
                # 같은 429가 돌아온다. 헛된 호출을 3번 반복하지 않고 여기서 포기한다.
                logger.warning("%s 429 + pacing 예산 소진 → 재시도 없이 실패 처리", stage or "clova")
                break
            logger.info("%s 재시도 대기 %.1f초", stage or "clova", delay)
            time.sleep(delay)

    logger.error("%s 실패 — 시도 %d회(상한 %d)", stage or "clova", attempts, max_retries)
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
    data = post_with_retry(endpoint, build_headers(), {"text": text},
                           timeout=timeout, stage="embedding")
    result = data["result"]
    input_tokens = result.get("inputTokens", 0)
    _record_pace("embedding", input_tokens)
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
    data = post_with_retry(endpoint, build_headers(), body, timeout=timeout, stage="reranker")
    result = data["result"]
    usage = result["usage"]
    _record_pace("reranker", usage["totalTokens"])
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
    data = post_with_retry(endpoint, build_headers(), body, timeout=timeout, stage="rag_reasoning")
    message = data["result"]["message"]
    usage = data["result"]["usage"]
    _record_pace("rag_reasoning", usage["totalTokens"])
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


def pacer_selftest() -> None:
    """_TokenPacer 자체 점검 — API 호출 0회, 실제 대기 0초.

    time.sleep과 time.monotonic을 함께 가짜로 바꾼다. sleep만 바꾸면 시계가 멈춰 있어
    창이 영원히 안 비고 wait()가 busy-loop을 돈다(실측: 60초 소모).
    """
    slept: list[float] = []
    clock = [1_000.0]
    real_sleep, real_monotonic = time.sleep, time.monotonic

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    class _Resp:
        """requests.Response 대역 — status_code/headers만 본다."""
        def __init__(self, status: int, retry_after: str | None = None) -> None:
            self.status_code = status
            self.headers = {"Retry-After": retry_after} if retry_after else {}

    time.sleep, time.monotonic = fake_sleep, lambda: clock[0]  # type: ignore[assignment]
    try:
        p = _TokenPacer("reranker", 45_000)  # 예산 36,000
        p.wait()
        assert not slept, "창이 비었으면 대기하지 않는다"

        p.record(10_000)  # 창 10,000 / peak 10,000 → 10,000+10,000 <= 36,000
        p.wait()
        assert not slept, "예산 안이면 대기하지 않는다"

        p.record(10_000)
        p.record(10_000)  # 창 30,000 + peak 10,000 = 40,000 > 36,000 → 대기
        p.wait()
        assert slept, "예산 초과 시 대기해야 한다"
        # 가장 오래된 호출이 창 밖으로 빠질 만큼만 잔다(창 전체를 자지 않는다).
        assert 0 < slept[0] <= RATE_WINDOW + 1, f"대기 시간이 비정상: {slept[0]}"
        # 한 번 자고 나면 창이 비워져 곧바로 통과해야 한다(busy-loop 방지).
        assert len(slept) == 1, f"대기가 {len(slept)}회 반복됨 — 창이 비워지지 않았다"

        # 혼자서도 예산을 넘는 호출은 더 기다려도 소용없으므로 창이 비면 그대로 진행한다.
        solo = _TokenPacer("rag_reasoning", 30_000)
        solo.record(99_999)
        solo.events.clear()
        slept.clear()
        solo.wait()
        assert not slept, "창이 비었으면 peak가 예산을 넘어도 진행한다"

        # 429 대기는 상한(RATE_429_MAX_WAIT)을 넘지 않는다 — /answer 300초 예산 보호.
        assert 1.0 <= solo.window_reset_wait() <= RATE_429_MAX_WAIT

        # 요청 pacing 예산이 소진되면 대기하지 않고 그대로 호출한다(타임아웃 방지).
        budget = _TokenPacer("reranker", 45_000)
        for _ in range(4):
            budget.record(10_000)  # 창 40,000 > 예산 36,000 → 원래대로면 대기
        start_request(budget_seconds=0.0)
        slept.clear()
        budget.wait()
        assert not slept, "pacing 예산이 소진되면 대기하지 않는다"
        assert _retry_delay(_Resp(429, "20"), budget, 0) == 0.0, "예산 소진 후에는 429 재시도도 즉시"

        # 예산이 남아 있으면 남은 시간까지만 잔다(예산을 넘겨 자지 않는다).
        start_request(budget_seconds=5.0)
        slept.clear()
        budget.wait()
        assert slept and slept[0] <= 5.0, f"남은 예산({5.0}초)보다 오래 자면 안 된다: {slept}"
        _request.deadline = None  # 이후 검사는 예산 없는 기존 동작으로
    finally:
        time.sleep, time.monotonic = real_sleep, real_monotonic  # type: ignore[assignment]

    # _retry_delay는 가짜 시계 없이 검사한다(대기하지 않고 값만 계산).
    pacer = _TokenPacer("reranker", 45_000)
    assert _retry_delay(_Resp(503), pacer, 0) == 1.0, "5xx는 기존 지수 백오프"
    assert _retry_delay(None, pacer, 1) == 2.0, "네트워크 오류도 기존 지수 백오프"
    assert _retry_delay(_Resp(429, "7"), pacer, 0) == 7.0, "429는 Retry-After 우선"
    assert _retry_delay(_Resp(429, "9999"), pacer, 0) == RATE_429_MAX_WAIT, "Retry-After도 상한을 건다"
    assert _retry_delay(_Resp(429, "Wed, 21 Oct 2026 07:28:00 GMT"), pacer, 0) <= RATE_429_MAX_WAIT, \
        "HTTP-date 형식이면 창 기준으로 폴백"
    assert _retry_delay(_Resp(429), pacer, 0) <= RATE_429_MAX_WAIT, "헤더 없으면 창 기준"
    print("pacer selftest ok (API 호출 0회)")


def _demo() -> None:
    headers = build_headers()
    assert headers["Authorization"].startswith("Bearer ")
    h1 = build_headers()["X-NCP-CLOVASTUDIO-REQUEST-ID"]
    h2 = build_headers()["X-NCP-CLOVASTUDIO-REQUEST-ID"]
    assert h1 != h2, "Request-ID는 호출마다 달라야 함"
    pacer_selftest()


if __name__ == "__main__":
    _demo()
    print("ok")
