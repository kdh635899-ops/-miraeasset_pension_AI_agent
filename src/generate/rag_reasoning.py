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
from verify.tag_normalize import looks_truncated, safe_doc_id  # noqa: E402

MAX_TOOL_ROUNDS = 3  # "복합 질의는 쪼개서 여러 번 호출"을 실제로 뒷받침하되 무한 루프는 막는다

# [A][C] 공용 답변 전용 라운드에서 쓰는 지시문. 특정 상황(동률/AUM없음 등)을 열거하지
# 않는다 — 열거하면 그 상황에만 과적합된다(작업 지시 원칙 참조).
FINALIZE_INSTRUCTION = (
    "지금까지 확보된 근거만으로 답변을 작성하세요. "
    "근거만으로 결론을 낼 수 없다면 그 사실을 답변에 그대로 명시하세요."
)

# RAG Reasoning 공식 문서(2026-08-25 playwright로 확인,
# api.ncloud-docs.com/docs/clovastudio-ragreasoning): "1024 ≤ maxTokens ＜ 4096".
# 응답에 finish_reason류 필드가 없어 잘림 재시도 시 쓸 수 있는 값은 이 상한뿐이다.
HARD_MAX_TOKENS = 4095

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
            "⚠️ 질의에 펀드명이 이미 특정되어 있다면 이 도구 대신 lookup_fund를 먼저 사용하세요. "
            "이 도구는 의미 기반 검색이라 표면 키워드(예: '국공채')가 비슷한 다른 상품을 잘못 "
            "끌어올 수 있습니다 — 이름이 정해진 상품에는 정확 매칭 도구(lookup_fund)가 우선입니다.\n"
            "이 도구는 상품명이 특정되지 않은 일반적인 탐색(예: '수수료 낮은 채권형 상품 찾아줘')에만 쓰세요.\n"
            "개별 연금 상품(펀드)의 위험등급·판매클래스(수수료 구조)·총보수·수익률(1/2/3년)·"
            "상품분류를 투자설명서에서 조회하는 도구입니다.\n"
            "시장잔고(AUM/순자산총액)는 이 데이터셋에 존재하지 않으므로 조회할 수 없습니다 "
            "— 그렇다고 도구 호출을 생략하지 말고, 다른 축 정보를 조회한 뒤 AUM만 확인 불가로 "
            "답변에 명시하세요.\n"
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


def _parse_tool_arguments(raw: object) -> dict:
    """CLOVA tool_call의 function.arguments를 안전하게 dict로 정규화한다.

    실측(2026-08-25, T-004 "저는 개인사업자인데...")으로 확인: 정상 케이스는
    dict({"query": "..."})이지만, 이 질의는 raw API 호출 2/2 재현으로 JSON null
    (파이썬 None)을 반환한다 — 기존 코드(`.get()` 직접 호출)는 이때
    'NoneType' object has no attribute 'get'로 서버가 죽는다(순수 500).
    CLOVA 공식 스펙에 arguments 타입 보장이 없어, 다른 function calling 구현에서
    흔한 JSON 문자열 형태까지 함께 방어한다."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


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
    truncated: bool = False  # 재시도 1회까지 소진하고도 잘림/태그 손상이 남으면 True
    retry_note: str | None = None  # think_trace 진단용 — 잘림 감지·재시도 결과 기록
    # 구조화 실패 상태(집계용, 외부 API 5개 필드 스키마와 무관 — 프로젝트 지침 B-1).
    # None이면 이 층에서는 실패가 없었다는 뜻(하위 L0/L2 검증에서 실패할 수는 있음).
    failure_reason: str | None = None


def _finalize_answer(messages: list[dict], tools: list[dict], max_tokens: int):
    """[A][C] 공용 답변 전용 라운드. toolChoice="none"을 코드 수준에서 강제해 모델이
    tool을 호출하지 못하게 막는다(모델 지시만으로는 신뢰할 수 없음 — 작업 지시 원칙).
    tools는 API 스펙상 필수라 그대로 전달하되, 실제 호출은 차단된다."""
    finalize_messages = messages + [{"role": "user", "content": FINALIZE_INSTRUCTION}]
    return _rag_reasoning_call(finalize_messages, tools, tool_choice="none", max_tokens=max_tokens)


# Answer Contract 주입기. tool 결과로 확보된 evidence chunk_id 목록을 받아 "이 답변에
# 반드시 들어가야 할 사실"을 담은 user 메시지를 만들거나, 지원 케이스가 아니면 None을
# 반환한다(generate/answer_contract.py). None 기본값이면 기존 동작과 완전히 동일하다.
ContractFn = Callable[[list[str]], str | None]


def run_rag_reasoning(
    question: str,
    search_fns: dict[str, SearchFn],
    tools: list[dict] | None = None,
    max_tokens: int = 2048,
    system_prompt: str | None = None,
    contract_fn: ContractFn | None = None,
) -> RagReasoningOutcome:
    """search_fns(tool 이름 → 검색 함수)를 tool 실행기로 삼아 RAG Reasoning의
    Function calling 루프를 끝까지 돌린다.

    round 1은 문서의 "Step 1"(모델이 tool call 반환), round 2 이후는 "Step 2"
    (tool 결과를 되먹여 최종 답변 또는 추가 tool call)에 해당한다.

    system_prompt는 기본 None(기존 동작 무변화) — #27/#28에서 system 메시지
    개입(인용 형식 지시)이 오히려 악화시킨 전례가 있어, 실험 A/B용으로만
    옵션 주입하고 검증 없이 production 기본값을 바꾸지 않는다.

    contract_fn은 tool 결과가 붙은 뒤 "반드시 답변에 들어가야 할 사실"을 user 메시지로
    한 번 주입한다(generate/answer_contract.py). system_prompt와 달리 전역이 아니라
    지원 케이스에서만 문자열을 반환하고, 그 외에는 None이라 기존 경로가 그대로 돈다.
    API 호출 수는 늘지 않는다 — 기존 라운드의 messages에 메시지 1건이 추가될 뿐이다.
    """
    tools = tools or [GUIDE_TOOL]
    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": question})
    tool_call_log: list[ToolCallRecord] = []
    total_in = total_out = total_all = 0
    thinking_content = None
    had_evidence = False  # [C] 트리거 조건("cited evidence가 존재함")의 근거 플래그
    evidence_ids: list[str] = []  # contract_fn 입력 — tool이 반환한 chunk_id 누적(중복 제거)
    contract_injected = False

    for round_i in range(1, MAX_TOOL_ROUNDS + 1):
        result = _rag_reasoning_call(messages, tools, max_tokens=max_tokens)
        total_in += result.input_tokens
        total_out += result.output_tokens
        total_all += result.total_tokens
        thinking_content = result.thinking_content or thinking_content

        if not result.tool_calls:
            truncated = result.output_tokens >= max_tokens or looks_truncated(result.content)
            if not truncated:
                if result.content.strip():
                    return RagReasoningOutcome(
                        answer=result.content,
                        thinking_content=thinking_content,
                        tool_call_log=tool_call_log,
                        rounds_used=round_i,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_all,
                    )

                # [C] 근거 확보 후 빈 answer. 근거가 없으면(had_evidence=False) 애초에
                # 답할 재료가 없는 정상적인 무근거 케이스이므로 finalize를 시도하지
                # 않는다 — 하위 L0가 그대로 처리한다. 일반 조건으로만 트리거한다
                # (특정 문항 유형에 과적합하지 않음 — 작업 지시 원칙).
                if not had_evidence:
                    return RagReasoningOutcome(
                        answer="",
                        thinking_content=thinking_content,
                        tool_call_log=tool_call_log,
                        rounds_used=round_i,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_all,
                    )

                finalize = _finalize_answer(messages, tools, max_tokens)
                total_in += finalize.input_tokens
                total_out += finalize.output_tokens
                total_all += finalize.total_tokens
                thinking_content = finalize.thinking_content or thinking_content
                finalize_ok = finalize.content.strip() and not looks_truncated(finalize.content)

                return RagReasoningOutcome(
                    answer=finalize.content if finalize_ok else "",
                    thinking_content=thinking_content,
                    tool_call_log=tool_call_log,
                    rounds_used=round_i,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    total_tokens=total_all,
                    retry_note=(
                        "근거 확보 후 빈 답변 감지 → 답변 전용 라운드로 복구"
                        if finalize_ok else
                        "근거 확보 후 빈 답변 감지 → 답변 전용 라운드 1회 소진 후에도 복구 실패"
                    ),
                    failure_reason=None if finalize_ok else "finalization_failed",
                )

            # 잘림/태그 손상 감지 — 부분 답변을 그대로 쓰지 않는다(결론·인용 태그가
            # 함께 소실될 수 있음). maxTokens를 문서상 상한까지 올려 1회만 재시도한다.
            # docs/decisions.md 참조: 실측(2026-08-25)상 completionTokens가 maxTokens에
            # 한참 못 미쳐도 태그가 깨지는 사례가 있어(예산과 무관한 생성 결함), 상한을
            # 올리는 재시도가 항상 원인에 맞는 처방은 아니지만, API에 finish_reason이
            # 없어 구분 불가능하므로 유일하게 시도 가능한 복구 수단이다.
            retry = _rag_reasoning_call(messages, tools, max_tokens=HARD_MAX_TOKENS)
            total_in += retry.input_tokens
            total_out += retry.output_tokens
            total_all += retry.total_tokens
            thinking_content = retry.thinking_content or thinking_content

            if not retry.tool_calls and not (
                retry.output_tokens >= HARD_MAX_TOKENS or looks_truncated(retry.content)
            ):
                return RagReasoningOutcome(
                    answer=retry.content,
                    thinking_content=thinking_content,
                    tool_call_log=tool_call_log,
                    rounds_used=round_i,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    total_tokens=total_all,
                    truncated=False,
                    retry_note=(
                        f"응답 잘림 감지(maxTokens {max_tokens}→{HARD_MAX_TOKENS} 재시도) → 재시도 성공"
                    ),
                )

            # 재시도까지 소진했는데도 잘렸거나(추가 tool_call로 전환된 경우 포함,
            # 이 라운드에서는 최종 답변으로 쓸 수 없음) 태그가 깨짐 → 부분 답변 폐기.
            return RagReasoningOutcome(
                answer="",
                thinking_content=thinking_content,
                tool_call_log=tool_call_log,
                rounds_used=round_i,
                input_tokens=total_in,
                output_tokens=total_out,
                total_tokens=total_all,
                truncated=True,
                retry_note=(
                    f"응답 잘림 감지(maxTokens {max_tokens}→{HARD_MAX_TOKENS} 재시도) → "
                    "재시도 1회 소진 후에도 복구 실패, 부분 답변 폐기"
                ),
                failure_reason="truncated",
            )

        messages.append({
            "role": "assistant",
            "content": result.content or "",
            "toolCalls": result.tool_calls,
        })

        for call in result.tool_calls:
            tool_name = call["function"]["name"]
            query = _parse_tool_arguments(call["function"].get("arguments")).get("query", question)
            search_fn = search_fns.get(tool_name)

            if search_fn is None:
                # 모델이 등록되지 않은 tool 이름을 호출한 경우 — 예외로 파이프라인을
                # 죽이지 않고, 모델이 스스로 복구(다른 tool 재시도 등)할 수 있게 알려준다.
                hits, suggested = [], []
                content_obj: dict = {"error": f"'{tool_name}' 도구를 찾을 수 없습니다."}
            else:
                hits, suggested = search_fn(query)
                had_evidence = had_evidence or bool(hits)
                evidence_ids += [h["chunk_id"] for h in hits if h["chunk_id"] not in evidence_ids]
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

        # Answer Contract 주입. 지원 케이스(구조화 evidence에서 조건별 값이 결정론적으로
        # 확정되는 질의)에서만 문자열이 돌아오고, 그 외에는 None이라 기존 path 그대로다.
        # tool 결과 뒤·다음 생성 호출 앞이라는 위치가 frozen A/B에서 검증된 배치이고,
        # 라운드마다 반복해서 붙이지 않도록 1회만 주입한다.
        if contract_fn is not None and not contract_injected:
            instruction = contract_fn(evidence_ids)
            if instruction:
                messages.append({"role": "user", "content": instruction})
                contract_injected = True

    # [A] off-by-one: 마지막 라운드가 tool_call로 끝나 루프가 소진됐다. 방금 확보한
    # 근거로 답을 쓸 기회를 1회(답변 전용 라운드) 준다 — [C]와 동일한 경로를 재사용한다.
    finalize = _finalize_answer(messages, tools, max_tokens)
    total_in += finalize.input_tokens
    total_out += finalize.output_tokens
    total_all += finalize.total_tokens
    thinking_content = finalize.thinking_content or thinking_content
    finalize_ok = finalize.content.strip() and not looks_truncated(finalize.content)

    return RagReasoningOutcome(
        answer=finalize.content if finalize_ok else "정보를 충분히 찾지 못해 답변을 생성하지 못했습니다.",
        thinking_content=thinking_content,
        tool_call_log=tool_call_log,
        rounds_used=MAX_TOOL_ROUNDS,
        input_tokens=total_in,
        output_tokens=total_out,
        total_tokens=total_all,
        retry_note=(
            "tool 라운드 소진 → 답변 전용 라운드로 복구"
            if finalize_ok else
            "tool 라운드 소진 → 답변 전용 라운드 1회 소진 후에도 복구 실패"
        ),
        failure_reason=None if finalize_ok else "tool_rounds_exhausted",
    )
