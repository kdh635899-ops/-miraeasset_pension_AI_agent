"""toolChoice A/B 재실험 — 2단계: frozen payload로 none/auto 직접 비교.

1단계(capture_finalize_payload.py)가 저장한 동일한 finalize payload
(tests/results/toolchoice_frozen_payload.json)를 그대로 재사용한다. 바꾸는 필드는
오직 toolChoice("none"/"auto")뿐이고, messages/tools/maxTokens/temperature는 절대
건드리지 않는다 — 새 seed를 추가하거나 고정하지도 않는다(사전 지시).

호출 순서(세션/시간 순서 효과 완화용 교차):
  rep1: none → auto
  rep2: auto → none
  rep3: none → auto
(총 6회. auto가 tool_call을 반환해도 실행하지 않고 결과만 기록한다.)

429 처리: production의 clova.client.post_with_retry는 429/5xx를 최대 3회
지수 백오프로 자동 재시도한다(production 동작은 그대로 둔다 — 이 파일은 수정하지
않음). 이 스크립트 프로세스 안에서만 max_retries=1로 monkeypatch해 "단발 호출"이
되게 만들고, 429가 뜨면 그 즉시 실험 전체를 중단한다.

저장 방식: 각 호출이 끝날 때마다 결과를 즉시 append 저장한다(전체 종료 시 일괄
저장 금지 — docs/decisions.md #50에서 결과가 유실된 직접 원인이었다). 비용은 성공
응답 직후 계산해 즉시 저장하고, 실패(429 등)는 비용을 추정하지 않고
cost_unavailable로만 기록한다.

⚠️ 이 스크립트는 준비용이며 이번 라운드(docs/decisions.md #50/#51)에는 실행하지
않는다. 429가 풀린 뒤, 1단계로 payload를 먼저 확보한 다음 지시받아 실행한다.

실행(향후): python scripts/experiments/toolchoice_ab_compare.py
자체 로직 점검(API 호출 0회): python scripts/experiments/toolchoice_ab_compare.py --selftest
"""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
import requests  # noqa: E402
import clova.client as clova_client  # noqa: E402
from pipeline import PRICE_PER_1K_KRW  # noqa: E402 — 비용 단가 재사용(하드코딩 중복 금지)
from verify.tag_normalize import (  # noqa: E402 — citation 정규식 재사용(중복 금지)
    TAG_RE,
    _MISSING_GT_RE,
    _OPEN_TAG_RE,
    _XML_ATTR_RE,
)

PAYLOAD_PATH = ROOT / "tests" / "results" / "toolchoice_frozen_payload.json"
RESULTS_PATH = ROOT / "tests" / "results" / f"{datetime.now():%Y%m%d_%H%M%S}_toolchoice_ab.jsonl"

# rep1: none→auto / rep2: auto→none / rep3: none→auto (교차 — 시간/세션 순서 효과 완화)
CALL_ORDER = [
    (1, "none"), (1, "auto"),
    (2, "auto"), (2, "none"),
    (3, "none"), (3, "auto"),
]


def classify_content(content: str) -> str:
    """content 하나를 4분류 중 citation 관련 분류로 판정한다(tool_call은 호출부가 별도 판정).

    wellformed_citation : 여는 태그 수 == 정상 짝(TAG_RE) 수, 전부 짝이 맞음
    malformed_citation  : 태그는 있으나 정상 짝이 아니거나 손상 패턴(XML속성형/">"누락형 등)
    no_citation         : 태그 자체가 없는 정상 문장
    empty               : content가 공백뿐
    """
    if not content.strip():
        return "empty"
    opens = len(_OPEN_TAG_RE.findall(content))
    if opens == 0:
        return "no_citation"
    # 알려진 손상 패턴(XML속성형/">"누락형)은 TAG_RE 구조상 우연히 "짝이 맞는" 것처럼
    # 보일 수 있어(예: <문서 id="doc41.docx">...</문서> → 태그명 자리에 id="..."가
    # 그대로 들어가도 열림/닫힘 개수는 맞음) 구조 검사보다 먼저 확인한다.
    if _XML_ATTR_RE.search(content) or _MISSING_GT_RE.search(content):
        return "malformed_citation"
    pairs = len(TAG_RE.findall(content))
    if opens == pairs and pairs > 0:
        return "wellformed_citation"
    return "malformed_citation"


def _cost_krw(input_tokens: int, output_tokens: int) -> float:
    price = PRICE_PER_1K_KRW["rag_reasoning"]
    return round(input_tokens / 1000 * price["input"] + output_tokens / 1000 * price["output"], 2)


def _install_single_attempt_wrapper() -> None:
    """clova.client.post_with_retry를 이 프로세스 안에서만 max_retries=1로 강제한다.
    production 코드(client.py)는 수정하지 않는다 — 모듈 속성만 실행 중 교체."""
    original = clova_client.post_with_retry

    def _single_attempt(url, headers, body, timeout=60, max_retries=3):
        return original(url, headers, body, timeout=timeout, max_retries=1)

    clova_client.post_with_retry = _single_attempt


def _append_result(record: dict) -> None:
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(RESULTS_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def main() -> None:
    if not PAYLOAD_PATH.exists():
        print(f"frozen payload가 없습니다: {PAYLOAD_PATH}")
        print("먼저 scripts/experiments/capture_finalize_payload.py를 실행하세요.")
        return

    with open(PAYLOAD_PATH, encoding="utf-8") as f:
        payload = json.load(f)
    messages, tools, max_tokens, temperature = (
        payload["messages"], payload["tools"], payload["maxTokens"], payload["temperature"],
    )

    _install_single_attempt_wrapper()

    print(f"frozen payload: {PAYLOAD_PATH}")
    print(f"결과 저장: {RESULTS_PATH}")

    for repetition, condition in CALL_ORDER:
        called_at = datetime.now(timezone.utc).isoformat()
        print(f"[rep{repetition} / {condition}] 호출...")
        try:
            result = clova_client.rag_reasoning(
                messages, tools, tool_choice=condition, max_tokens=max_tokens, temperature=temperature,
            )
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            record = {
                "condition": condition, "repetition": repetition, "called_at": called_at,
                "http_status": status, "content_present": None, "citation_class": None,
                "tool_call": None, "token_usage": None, "cost_krw": None, "cost_unavailable": True,
                "error": str(e),
            }
            _append_result(record)
            if status == 429:
                print("  429 발생 — 실험 즉시 종료(사전 지시).")
                return
            print(f"  호출 실패(HTTP {status}) — 이 attempt만 기록하고 다음으로 진행.")
            continue
        except (requests.Timeout, requests.ConnectionError) as e:
            _append_result({
                "condition": condition, "repetition": repetition, "called_at": called_at,
                "http_status": None, "content_present": None, "citation_class": None,
                "tool_call": None, "token_usage": None, "cost_krw": None, "cost_unavailable": True,
                "error": str(e),
            })
            print(f"  네트워크 실패({e}) — 이 attempt만 기록하고 다음으로 진행.")
            continue

        has_tool_call = bool(result.tool_calls)
        citation_class = None if has_tool_call else classify_content(result.content)
        record = {
            "condition": condition,
            "repetition": repetition,
            "called_at": called_at,
            "http_status": 200,
            "content_present": bool(result.content.strip()),
            "citation_class": citation_class,
            "tool_call": has_tool_call,
            "token_usage": {
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "total_tokens": result.total_tokens,
            },
            "cost_krw": _cost_krw(result.input_tokens, result.output_tokens),
            "cost_unavailable": False,
        }
        _append_result(record)
        print(f"  기록: tool_call={has_tool_call} citation_class={citation_class}")

    print("완료.")
    print("citation 비율은 content가 반환된(tool_call=False) 호출끼리만 비교하고,")
    print("tool_call 발생률은 전체 호출 대비 별도로 집계할 것(사전 판정 기준, 스크립트는 원자료만 남김).")


def _demo() -> None:
    """classify_content() 자체 점검 — API 호출 없이 실행 가능(0회)."""
    assert classify_content("") == "empty"
    assert classify_content("   ") == "empty"
    assert classify_content("근거 문서에 없어 답변할 수 없습니다.") == "no_citation"
    assert classify_content("<doc41.docx>실제 문장</doc41.docx>") == "wellformed_citation"
    assert classify_content("<doc41.docx>실제 문장</doc41.docx> 그리고 <doc20.docx>다른 문장</doc20.docx>") == "wellformed_citation"
    assert classify_content("<doc41.docx>실제 문장") == "malformed_citation"  # 닫는 태그 없음(opens>pairs)
    assert classify_content('<문서 id="doc41.docx">실제 문장</문서>') == "malformed_citation"  # XML속성형(정규 TAG_RE 매칭 실패)
    assert classify_content("<doc>doc41.docx>실제 문장</doc>") == "malformed_citation"  # ">" 누락형
    # 재사용 확인: tag_normalize의 malformed 복구 대상 패턴이 실제로 malformed로 분류되는지
    assert re.search(_XML_ATTR_RE, '<문서 id="doc41.docx">실제 문장</문서>')
    assert re.search(_MISSING_GT_RE, "<doc>doc41.docx>실제 문장</doc>")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _demo()
        print("selftest ok (API 호출 0회)")
    else:
        main()
