"""maxTokens A/B 실험 — 2단계: frozen reranker payload로 1024/4095 직접 비교.

docs/decisions.md #53이 남긴 가설(리랭커 자체 출력 상한 maxTokens=1024가 결합형 질의에서
생성이 길어질 때 잘려 citedDocuments가 비게 될 가능성)을 검증하기 위한 A/B다.
독립변수는 maxTokens 하나뿐 — query/documents(IDs와 순서)/기타 파라미터는 frozen
payload에서 그대로 가져오고 절대 바꾸지 않는다.

payload 우선순위: rerank_live_frozen_payload_round1.json(캡처됨) >
rerank_historical_reconstructed_round1.json(재구성됨). 어느 쪽을 썼는지는 매 결과
레코드에 evidence_level로 남긴다 — historical로 수행한 A/B는 "완전히 깨끗한 인과
A/B"라고 주장하지 말 것(사전 지시, byte-level 동일성 미검증).

호출 순서(세션/시간 순서 효과 완화용 교차, [[51]]과 동일 패턴):
  rep1: 1024 → 4095
  rep2: 4095 → 1024
  rep3: 1024 → 4095
(총 6회.)

429 처리: [[51]]과 동일 — 이 프로세스 안에서만 clova.client.post_with_retry를
max_retries=1로 monkeypatch해 단발 호출이 되게 만들고, 429가 뜨면 즉시 실험 전체를
중단한다. 이 monkeypatch가 api_response_json 캡처도 겸한다(아래 참고).

api_response_json 저장: 매 성공 호출마다 clova.client.post_with_retry가 반환하는,
requests.Response.json()으로 이미 파싱된 dict 전체(HTTP raw body 자체는 아님)를
그 자리에서 붙잡아 결과 레코드에 함께 남긴다 — 이 응답 바디에는 Authorization 등
인증정보가 애초에 포함되지 않는다(요청 헤더에만 존재, client.py 확인됨). 그래도
방어적으로 key 이름에 authorization/api_key/secret이 들어간 필드가 있으면
<redacted>로 치환한다(_scrub_sensitive).

저장 방식: 매 호출 직후 즉시 append 저장([[50]]에서 결과가 유실된 원인 재발 방지).
비용은 성공 응답 직후 계산해 즉시 저장하고, 실패는 비용을 추정하지 않는다.

⚠️ 이 스크립트는 준비용이며 이번 라운드(docs/decisions.md #53)에는 실행하지 않는다.
frozen payload(1단계)가 먼저 확보된 뒤 지시받아 실행한다.

판정은 이 스크립트가 내리지 않는다(사전 정의 기준, docs/decisions.md #53 참고):
  1024에서 0건 반복 + 4095에서 citedDocuments 반복 복구 → output-token 가설 강하게 지지
  차이 없음                                          → 현재 표본에서 지지 근거 없음
  혼재                                                → 판정 보류
결과를 보고 이 기준을 바꾸지 않는다.

사전 게이트(§2-1/§2-2, maxTokens=1024만 3회, API 호출 최대 3회):
  python scripts/experiments/rerank_maxtokens_ab.py --gate-only
A/B 본실행(게이트 통과 후에만, API 호출 최대 6회): python scripts/experiments/rerank_maxtokens_ab.py
자체 점검(API 호출 0회): python scripts/experiments/rerank_maxtokens_ab.py --selftest
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
import requests  # noqa: E402
import clova.client as clova_client  # noqa: E402
from pipeline import PRICE_PER_1K_KRW  # noqa: E402 — 비용 단가 재사용(하드코딩 중복 금지)
from toolchoice_ab_compare import classify_content  # noqa: E402 — citation 형식 분류 재사용(중복 금지)

LIVE_PAYLOAD_PATH = ROOT / "tests" / "results" / "rerank_live_frozen_payload_round1.json"
HISTORICAL_PAYLOAD_PATH = ROOT / "tests" / "results" / "rerank_historical_reconstructed_round1.json"
RESULTS_PATH = ROOT / "tests" / "results" / f"{datetime.now():%Y%m%d_%H%M%S}_rerank_maxtokens_ab.jsonl"

CONTROL_MAX_TOKENS = 1024  # production 기본값(rerank.py rerank_search_results)
EXPERIMENT_MAX_TOKENS = 4095  # rag_reasoning 스펙의 "< 4096" 상한을 그대로 준용(4096 자체는 미사용)

# rep1: 1024→4095 / rep2: 4095→1024 / rep3: 1024→4095 (교차 — 시간/세션 순서 효과 완화, [[51]]과 동일 패턴)
CALL_ORDER = [
    (1, CONTROL_MAX_TOKENS), (1, EXPERIMENT_MAX_TOKENS),
    (2, EXPERIMENT_MAX_TOKENS), (2, CONTROL_MAX_TOKENS),
    (3, CONTROL_MAX_TOKENS), (3, EXPERIMENT_MAX_TOKENS),
]

_SENSITIVE_KEY_MARKERS = ("authorization", "api_key", "apikey", "secret")


def _scrub_sensitive(value):
    """dict/list를 재귀 순회하며 key 이름에 인증정보로 의심되는 문자열이 있으면 값을 <redacted>로 치환한다.
    reranker 응답 바디에는 애초에 인증정보가 없다고 확인됐지만(client.py), 방어적으로 남겨둔다."""
    if isinstance(value, dict):
        return {
            k: ("<redacted>" if any(m in k.lower() for m in _SENSITIVE_KEY_MARKERS) else _scrub_sensitive(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_sensitive(v) for v in value]
    return value


def _load_frozen_payload() -> dict:
    if LIVE_PAYLOAD_PATH.exists():
        with open(LIVE_PAYLOAD_PATH, encoding="utf-8") as f:
            return json.load(f)
    if HISTORICAL_PAYLOAD_PATH.exists():
        print("⚠️ live_frozen_payload가 없어 historical_reconstructed_payload로 진행합니다.")
        print("   byte-level 동일성 미검증 — 결과에 evidence_level을 그대로 남깁니다.")
        with open(HISTORICAL_PAYLOAD_PATH, encoding="utf-8") as f:
            return json.load(f)
    raise FileNotFoundError(
        "frozen payload가 없습니다. 먼저 capture_rerank_payload.py 또는 "
        "reconstruct_rerank_payload.py를 실행하세요."
    )


def _cost_krw(input_tokens: int, output_tokens: int) -> float:
    price = PRICE_PER_1K_KRW["reranker"]
    return round(input_tokens / 1000 * price["input"] + output_tokens / 1000 * price["output"], 2)


def _install_capturing_wrapper() -> dict:
    """post_with_retry를 max_retries=1로 강제하면서 raw 응답도 함께 붙잡는다.
    production 코드(client.py)는 수정하지 않는다 — 모듈 속성만 실행 중 교체."""
    original = clova_client.post_with_retry
    holder: dict = {}

    def _capturing_post(url, headers, body, timeout=60, max_retries=3):
        data = original(url, headers, body, timeout=timeout, max_retries=1)
        holder["api_response_json"] = data
        return data

    clova_client.post_with_retry = _capturing_post
    return holder


def _append_result(record: dict, results_path: Path) -> None:
    results_path.parent.mkdir(parents=True, exist_ok=True)
    with open(results_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def _call_and_record(query, documents, document_ids, evidence_level, holder, repetition, max_tokens, results_path) -> bool:
    """rerank 1회 호출 + 결과 즉시 append 저장. 429가 뜨면 True(호출 루프 중단 신호) 반환."""
    called_at = datetime.now(timezone.utc).isoformat()
    print(f"[rep{repetition} / maxTokens={max_tokens}] 호출...")
    base_record = {
        "maxTokens_condition": max_tokens,
        "repetition": repetition,
        "called_at": called_at,
        "query": query,
        "document_ids_ordered": document_ids,
        "evidence_level": evidence_level,
    }
    try:
        result = clova_client.rerank(query, documents, max_tokens=max_tokens)
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        _append_result({
            **base_record, "http_status": status, "api_response_json": None, "generated_text": None,
            "cited_documents": None, "suggested_queries": None, "citation_class": None,
            "token_usage": None, "cost_krw": None, "cost_unavailable": True, "error": str(e),
        }, results_path)
        if status == 429:
            print("  429 발생 — 실험 즉시 종료(사전 지시).")
            return True
        print(f"  호출 실패(HTTP {status}) — 이 attempt만 기록하고 다음으로 진행.")
        return False
    except (requests.Timeout, requests.ConnectionError) as e:
        _append_result({
            **base_record, "http_status": None, "api_response_json": None, "generated_text": None,
            "cited_documents": None, "suggested_queries": None, "citation_class": None,
            "token_usage": None, "cost_krw": None, "cost_unavailable": True, "error": str(e),
        }, results_path)
        print(f"  네트워크 실패({e}) — 이 attempt만 기록하고 다음으로 진행.")
        return False

    api_response_json = _scrub_sensitive(holder.get("api_response_json"))
    near_output_cap = result.output_tokens >= max_tokens - 10  # 보조 근거일 뿐, 잘림 확정 아님(finish_reason 없음)
    record = {
        **base_record,
        "http_status": 200,
        "api_response_json": api_response_json,
        "generated_text": result.text,
        "cited_documents": result.cited_documents,
        "suggested_queries": result.suggested_queries,
        "citation_class": classify_content(result.text),
        "token_usage": {
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "total_tokens": result.total_tokens,
        },
        "near_output_cap": near_output_cap,  # output_tokens≈max_tokens는 보조 근거, 이것만으로 잘림 확정 금지(사전 지시)
        "cost_krw": _cost_krw(result.input_tokens, result.output_tokens),
        "cost_unavailable": False,
    }
    _append_result(record, results_path)
    print(f"  기록: cited={len(result.cited_documents)}건 output_tokens={result.output_tokens}")
    return False


def main() -> None:
    payload = _load_frozen_payload()
    query, documents = payload["query"], payload["documents"]
    document_ids = [d["id"] for d in documents]
    evidence_level = payload["evidence_level"]

    holder = _install_capturing_wrapper()

    print(f"frozen payload: evidence_level={evidence_level}, documents={len(documents)}개")
    print(f"결과 저장: {RESULTS_PATH}")

    for repetition, max_tokens in CALL_ORDER:
        stop = _call_and_record(query, documents, document_ids, evidence_level, holder, repetition, max_tokens, RESULTS_PATH)
        if stop:
            return

    print("완료.")
    print("판정은 사전 정의 기준(스크립트 docstring 참고)으로만 하고, 결과를 보고 기준을 바꾸지 말 것.")


def run_gate_check() -> None:
    """maxTokens A/B 전 사전 게이트(사전 지시 §2-1/§2-2): frozen payload에서 production
    기본값 maxTokens=1024만으로 3회 호출해, 과거 T-012의 citedDocuments=0 failure mode가
    현재 payload에서도 재현되는지 본다. 여기서는 4095를 호출하지 않는다 — 4095 결과가
    재현 게이트 판정에 섞이지 않도록 분리한다. 결과는 별도 파일에 append 저장하며,
    게이트 통과/미통과 판정(§4 기준)은 이 함수가 내리지 않는다."""
    payload = _load_frozen_payload()
    query, documents = payload["query"], payload["documents"]
    document_ids = [d["id"] for d in documents]
    evidence_level = payload["evidence_level"]

    holder = _install_capturing_wrapper()
    gate_results_path = ROOT / "tests" / "results" / f"{datetime.now():%Y%m%d_%H%M%S}_rerank_1024_gate.jsonl"

    print(f"[gate] frozen payload: evidence_level={evidence_level}, documents={len(documents)}개")
    print(f"[gate] 결과 저장: {gate_results_path}")

    for repetition in (1, 2, 3):
        stop = _call_and_record(query, documents, document_ids, evidence_level, holder, repetition, CONTROL_MAX_TOKENS, gate_results_path)
        if stop:
            return

    print("[gate] 완료. 재현 게이트(§4 기준) 판정은 위 기록의 citedDocuments 개수를 사람이 보고 내릴 것.")


def run_experiment_only() -> None:
    """4095-only ×3 실행(#57 지시). main()의 1024↔4095 교차 6회 대신 EXPERIMENT_MAX_TOKENS만
    3회 실행한다 — #54에서 1024 control이 이미 4/4 동일 재현되어 추가 반복 필요성이 낮다는
    판단에 따라 4095 조건만 채우는 최소 추가. run_gate_check()와 동일 패턴, payload/독립변수는
    그대로 유지(maxTokens만 다름)."""
    payload = _load_frozen_payload()
    query, documents = payload["query"], payload["documents"]
    document_ids = [d["id"] for d in documents]
    evidence_level = payload["evidence_level"]

    holder = _install_capturing_wrapper()
    exp_results_path = ROOT / "tests" / "results" / f"{datetime.now():%Y%m%d_%H%M%S}_rerank_4095_only.jsonl"

    print(f"[4095-only] frozen payload: evidence_level={evidence_level}, documents={len(documents)}개")
    print(f"[4095-only] 결과 저장: {exp_results_path}")

    for repetition in (1, 2, 3):
        stop = _call_and_record(query, documents, document_ids, evidence_level, holder, repetition, EXPERIMENT_MAX_TOKENS, exp_results_path)
        if stop:
            return

    print("[4095-only] 완료.")


def _demo() -> None:
    """_scrub_sensitive()와 CALL_ORDER 자체 점검 — API 호출 없이 실행 가능(0회)."""
    raw = {"result": {"usage": {"promptTokens": 1}}, "Authorization": "Bearer xxx", "nested": {"api_key": "yyy"}}
    scrubbed = _scrub_sensitive(raw)
    assert scrubbed["Authorization"] == "<redacted>"
    assert scrubbed["nested"]["api_key"] == "<redacted>"
    assert scrubbed["result"]["usage"]["promptTokens"] == 1  # "promptTokens"는 authorization/api_key/secret이 아니므로 보존

    assert len(CALL_ORDER) == 6
    assert [c for _, c in CALL_ORDER].count(CONTROL_MAX_TOKENS) == 3
    assert [c for _, c in CALL_ORDER].count(EXPERIMENT_MAX_TOKENS) == 3
    assert CALL_ORDER[0][1] == CONTROL_MAX_TOKENS and CALL_ORDER[1][1] == EXPERIMENT_MAX_TOKENS  # rep1: 1024→4095
    assert CALL_ORDER[2][1] == EXPERIMENT_MAX_TOKENS and CALL_ORDER[3][1] == CONTROL_MAX_TOKENS  # rep2: 4095→1024


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _demo()
        print("selftest ok (API 호출 0회)")
    elif "--gate-only" in sys.argv:
        run_gate_check()
    elif "--exp-only" in sys.argv:
        run_experiment_only()
    else:
        main()
