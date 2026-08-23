"""RAG Reasoning 호출 — Function calling 형식의 검색 증강 생성.

tool 이름(예: "search_guide", "search_product") → 검색 함수 매핑(search_fns)을 받아,
모델이 호출한 tool 이름으로 올바른 검색 함수를 골라 실행한다. tools에는 등록돼
있지만 search_fns에 없는 이름이 호출되면 예외를 던지지 않고 "도구 없음" 결과를
tool 메시지로 돌려줘 모델이 스스로 복구하게 한다.

공식 스펙 확인(2026-08-21, playwright로 https://api.ncloud-docs.com/docs/clovastudio-ragreasoning 확인):
- Step 1: messages=[{"role":"user","content":질의}] → assistant가 toolCalls 반환 (content는 "")
- Step 2: assistant의 toolCalls 메시지 + role:tool(검색 결과) 메시지를 이어붙여 재호출 → 최종 답변
- role:tool의 content는 {"search_result": [{"id","doc"}, ...]}를 json.dumps한 문자열
- 응답의 message.thinkingContent가 모델의 의사결정 흐름(think_trace 재료)
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

from clova.client import rag_reasoning as _rag_reasoning_call  # noqa: E402
from verify.tag_normalize import safe_doc_id  # noqa: E402

MAX_TOOL_ROUNDS = 3  # "복합 질의는 쪼개서 여러 번 호출"을 실제로 뒷받침하되 무한 루프는 막는다

GUIDE_TOOL = {
    "type": "function",
    "function": {
        "name": "search_guide",
        "description": (
            "연금저축·IRP·퇴직연금 등 제도·세제 안내문서를 검색하는 도구입니다.\n"
            "복합 질의는 쪼개서 여러 번 호출하세요.\n"
            "정보를 찾지 못한 경우, 최종 답을 하지 말고 suggested_queries를 참고하여 "
            "검색어를 바꿔 도구를 다시 사용하세요."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어. 사용자 질문을 검색에 적합하게 정제해서 입력하세요.",
                }
            },
            "required": ["query"],
        },
    },
}

# Phase 2-B 준비용 껍데기. 투자설명서 인덱스(product)가 아직 없는 동안은
# pipeline.py가 "아직 준비되지 않음"을 반환하는 스텁 search_fn을 이 tool 이름에 매핑한다.
PRODUCT_TOOL = {
    "type": "function",
    "function": {
        "name": "search_product",
        "description": (
            "개별 연금 상품(펀드)의 위험등급·판매클래스(수수료 구조)·총보수·수익률(1/2/3년)·"
            "상품분류를 투자설명서에서 조회하는 도구입니다.\n"
            "시장잔고(AUM/순자산총액)는 이 데이터셋에 존재하지 않으므로 조회할 수 없습니다 "
            "— AUM을 묻는 질의는 이 도구로 확인 불가함을 답변에 명시하세요.\n"
            "복합 질의는 쪼개서 여러 번 호출하세요."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어. 사용자 질문을 검색에 적합하게 정제해서 입력하세요.",
                }
            },
            "required": ["query"],
        },
    },
}

# search_fn(query) -> (인용 가능한 청크 목록, 재검색 제안어 목록)
SearchFn = Callable[[str], tuple[list[dict], list[str]]]


@dataclass
class ToolCallRecord:
    round: int
    query: str
    result_count: int
    suggested_queries: list[str]


@dataclass
class RagReasoningOutcome:
    answer: str
    thinking_content: str | None
    tool_call_log: list[ToolCallRecord]
    rounds_used: int
    input_tokens: int
    output_tokens: int
    total_tokens: int


def run_rag_reasoning(
    question: str,
    search_fns: dict[str, SearchFn],
    tools: list[dict] | None = None,
    max_tokens: int = 2048,
) -> RagReasoningOutcome:
    """search_fns(tool 이름 → 검색 함수)를 tool 실행기로 삼아 RAG Reasoning의
    Function calling 루프를 끝까지 돌린다.

    round 1은 문서의 "Step 1"(모델이 tool call 반환), round 2 이후는 "Step 2"
    (tool 결과를 되먹여 최종 답변 또는 추가 tool call)에 해당한다.
    """
    tools = tools or [GUIDE_TOOL]
    messages: list[dict] = [{"role": "user", "content": question}]
    tool_call_log: list[ToolCallRecord] = []
    total_in = total_out = total_all = 0
    thinking_content = None

    for round_i in range(1, MAX_TOOL_ROUNDS + 1):
        result = _rag_reasoning_call(messages, tools, max_tokens=max_tokens)
        total_in += result.input_tokens
        total_out += result.output_tokens
        total_all += result.total_tokens
        thinking_content = result.thinking_content or thinking_content

        if not result.tool_calls:
            return RagReasoningOutcome(
                answer=result.content,
                thinking_content=thinking_content,
                tool_call_log=tool_call_log,
                rounds_used=round_i,
                input_tokens=total_in,
                output_tokens=total_out,
                total_tokens=total_all,
            )

        messages.append({
            "role": "assistant",
            "content": result.content or "",
            "toolCalls": result.tool_calls,
        })

        for call in result.tool_calls:
            tool_name = call["function"]["name"]
            query = call["function"]["arguments"].get("query", question)
            search_fn = search_fns.get(tool_name)

            if search_fn is None:
                # 모델이 등록되지 않은 tool 이름을 호출한 경우 — 예외로 파이프라인을
                # 죽이지 않고, 모델이 스스로 복구(다른 tool 재시도 등)할 수 있게 알려준다.
                hits, suggested = [], []
                content_obj: dict = {"error": f"'{tool_name}' 도구를 찾을 수 없습니다."}
            else:
                hits, suggested = search_fn(query)
                # "#"이 포함된 원본 chunk_id를 그대로 넘기면 모델이 "#" 뒤 접미사를
                # 태그 내용에 흘리는 현상이 실측됨 (docs/decisions.md #11) → safe id로 치환.
                # 원본 chunk_id 복원은 tag_normalize.source_file_of()가 담당.
                search_result = [{"id": safe_doc_id(h["chunk_id"]), "doc": h["text"]} for h in hits]
                content_obj = {"search_result": search_result}
                if not search_result and suggested:
                    content_obj["suggested_queries"] = suggested

            tool_call_log.append(ToolCallRecord(
                round=round_i, query=query, result_count=len(hits), suggested_queries=suggested,
            ))
            messages.append({
                "role": "tool",
                "toolCallId": call["id"],
                "content": json.dumps(content_obj, ensure_ascii=False),
            })

    return RagReasoningOutcome(
        answer="정보를 충분히 찾지 못해 답변을 생성하지 못했습니다.",
        thinking_content=thinking_content,
        tool_call_log=tool_call_log,
        rounds_used=MAX_TOOL_ROUNDS,
        input_tokens=total_in,
        output_tokens=total_out,
        total_tokens=total_all,
    )
