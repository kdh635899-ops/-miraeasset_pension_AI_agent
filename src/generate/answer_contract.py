"""Answer Planner v1 — 구조화 evidence에서 코드가 "반드시 답변에 들어가야 할 사실"을
먼저 확정하고, HCX에는 그것을 자연어로 표현하는 역할만 남긴다.

이 파일이 담당하는 단계 (전체 10단계 중):
    [2] Intent + Answer Schema      classify_schema()
    [4] Evidence Normalizer          normalize_evidence()
    [5] Sufficiency & Conflict Gate  sufficiency_gate()
    [6] Atomic Claim Planner         plan_claims()
    [7] Claim-Evidence Matrix        coverage_matrix() / matrix_complete()
    [8] Execution Router             select_mode() + 두 renderer
    [9] Claim Contract Validator     validate_claims() / render_missing_claims()
[1] Guard·[3] Retrieval·[10] L0/L2는 기존 production 모듈이 그대로 담당한다 —
Planner는 [1]을 통과한 뒤에만 돌고, [10]을 대체하지 않는다(렌더 결과도 verify_answer를
다시 통과해야 채택된다, src/pipeline.py).

왜 필요한가 (frozen A/B: tests/results/20260904_answer_contract_ab.jsonl):
  T-024는 정답 evidence가 tool 결과로 이미 도달했는데도 답변이 죽는다. frozen replay
  3/3에서 HCX raw content가 결정론적으로 동일했다:

      <KCGI 코리아목표전환형증권투자신탁4호>의 위험등급은 <4등급>입니다.

  여기서 세 층이 동시에 깨진다.
    L1  모델이 <>를 강조 괄호로 써서 opens(2) > pairs(0) → looks_truncated() 오탐
        → 4095 재시도 → 동일 출력 → 부분 답변 폐기
    L2  살렸더라도 <4등급>이 allowlist에 없는 인용으로 판정 → SAFE_FALLBACK
    L3  "운용전환일 이후 5등급" 누락 (조건 collapse)

  contract를 생성 입력에 넣은 A/B에서 세 층이 함께 풀렸다(3/3 결정론적):
      baseline  substantive 0/3 · SAFE_FALLBACK 3/3 · out 30토큰
      contract  substantive 3/3 · SAFE_FALLBACK 0/3 · out 90토큰 (재시도 미발동)

무엇을 하지 않는가:
  - 자유 텍스트를 해석해 사실을 만들지 않는다. 파서가 이미 조건→값 dict로 구조화한
    것만 그대로 편다.
  - L0/L2/SAFE_FALLBACK/재시도/maxTokens를 건드리지 않는다.
  - API 호출을 늘리지 않는다(기존 라운드 messages에 user 메시지 1건 추가).
  - plan을 만들 수 없으면 아무것도 하지 않는다 — 기존 path(MODE C) 그대로.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from retrieve.fund_lookup import PARSED_PRODUCT_DIR  # noqa: E402

_WS_RE = re.compile(r"\s+")


def planner_enabled() -> bool:
    """되돌리기 스위치. ANSWER_PLANNER=off면 호출부가 Planner를 아예 붙이지 않아
    432da10 그대로의 동작이 된다(config 프레임워크를 새로 만들지 않는다)."""
    return os.getenv("ANSWER_PLANNER", "on").strip().lower() not in {"off", "0", "false", "no"}


# ══════════════════════════════════ [2] Intent + Answer Schema ══════════════
#
# "무엇을 물었나"가 아니라 "완전한 답을 만들려면 어떤 slot이 필요한가"를 정의한다.
# 현재 지원 유형은 conditional_structured_fact 1종 — 조건에 따라 값이 달라지는
# structured fact. TYPE A(단일 fact)/TYPE C(비교)는 활성화하지 않았다: 단일 fact는
# 조건 collapse가 애초에 없어 Planner가 고칠 것이 없고, 비교는 정렬 축·누락 처리가
# rank_funds 쪽 정책과 겹쳐 중복 판단 지점을 만든다. 지원 유형 수보다 activation
# precision이 우선이라는 판단(작업 지시 §15).

# 조건 dict의 키 → 사람이 읽는 조건 라벨. 등재되지 않은 키가 하나라도 있으면 plan을
# 만들지 않는다. 라벨을 코드가 지어내는 순간 코드가 사실을 만드는 것이 되므로,
# 파서(ingest/parse_prospectus.py)가 실제로 내보내는 키만 등재한다.
_CONDITION_LABEL = {
    "before": "운용전환일 이전",
    "after_transfer": "운용전환일 이후",
}

# 지원 축. 질의가 그 축을 묻지 않으면 발동하지 않는다 — 총보수를 물었는데 위험등급
# claim을 강제하면 요구사항 초과가 된다.
#
# ⚠️ 커버리지 실측(2026-09-04): 코퍼스 100건 중 조건→값 dict를 가진 상품은 1건
# (KR5147430065.risk_grade)이다. 활성화 조건은 펀드명·question_id가 아니라 **스키마
# 형태**라 하드코딩은 아니지만, 여기서의 일반성은 스키마 수준이지 빈도 수준이 아니다.
# 파서가 다른 축에서도 이중값을 내보내게 되면 _AXIS에 한 줄 추가로 확장된다.
_AXIS = {
    "risk_grade": {"keyword": "위험등급", "label": "위험등급", "unit": "등급"},
}


@dataclass(frozen=True)
class AnswerSchema:
    """완전한 답변이 갖춰야 할 slot 명세. min_conditions=2가 이 유형의 핵심 —
    조건이 하나뿐이면 collapse할 것이 없어 Planner가 개입할 이유가 없다."""
    intent: str
    axis: str
    label: str
    unit: str
    required_slots: tuple[str, ...] = ("condition", "value", "source_id")
    min_conditions: int = 2


def classify_schema(question: str) -> AnswerSchema | None:
    """[2] 질의가 지원 축을 묻는지 판정하고 answer schema를 돌려준다. 아니면 None."""
    q = _WS_RE.sub("", question)
    for axis, spec in _AXIS.items():
        if spec["keyword"] in q:
            return AnswerSchema(
                intent=f"conditional_{axis}", axis=axis,
                label=spec["label"], unit=spec["unit"],
            )
    return None


# ═══════════════════════════════════ [4] Evidence Normalizer ════════════════
#
# tool이 돌려준 구조화 evidence를 atomic evidence로 편다. 값을 고치거나 새 금융 사실을
# 추론하지 않는다 — dict의 조건 키와 값을 그대로 1:1로 옮기고 provenance만 붙인다.
#
#   raw   risk_grade.value = {"before": 4, "after_transfer": 5}
#   →  E1 field=risk_grade value=4등급 condition=운용전환일 이전  source=R2_x.pdf
#      E2 field=risk_grade value=5등급 condition=운용전환일 이후  source=R2_x.pdf

# lookup_fund가 만드는 chunk_id 형태("R2_{ISIN}.pdf#exact")만 인정한다. search_product의
# 의미검색 청크("...#c3")는 정확 매칭이 아니라 plan 근거로 쓰지 않는다.
_EXACT_CHUNK_RE = re.compile(r"^(R2_([A-Z0-9]+)\.pdf)(?:#exact)?$")


@dataclass(frozen=True)
class NormalizedEvidence:
    eid: str          # "E1"
    field: str        # "risk_grade"
    value: str        # "4등급"
    condition: str    # "운용전환일 이전"
    source_id: str    # "R2_KR5147430065.pdf"
    chunk_id: str     # "R2_KR5147430065.pdf#exact"


def _load_parsed(isin: str) -> dict | None:
    path = PARSED_PRODUCT_DIR / f"{isin}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_evidence(
    schema: AnswerSchema,
    evidence_ids: list[str],
    allowlist: set[str],
    loader=_load_parsed,
) -> list[NormalizedEvidence] | None:
    """[4] evidence_ids → atomic evidence. 개별 evidence가 조건을 담지 않으면 조용히
    건너뛰지만(다른 evidence로 채울 수 있다), **해석할 수 없는 조건 키**를 만나면
    None을 돌려 Planner 전체를 포기한다 — 부분적으로만 이해한 evidence로 답을 조립하면
    코드가 사실을 지어내는 것이 되기 때문이다."""
    out: list[NormalizedEvidence] = []
    for cid in evidence_ids:
        m = _EXACT_CHUNK_RE.match(cid)
        if not m:
            continue                       # 정확 매칭 evidence가 아님
        source_file, isin = m.group(1), m.group(2)
        if source_file not in allowlist:
            continue                       # 인용할 수 없는 근거로 claim을 만들지 않는다
        parsed = loader(isin)
        if not parsed:
            continue
        value = (parsed.get(schema.axis) or {}).get("value")
        if not isinstance(value, dict):
            continue                       # 조건→값 dict가 아님 = 이 유형이 아님
        if any(k not in _CONDITION_LABEL for k in value):
            return None                    # 라벨을 지어내지 않는다 → 전면 포기
        for key, v in value.items():
            out.append(NormalizedEvidence(
                eid=f"E{len(out) + 1}",
                field=schema.axis,
                value=f"{v}{schema.unit}",
                condition=_CONDITION_LABEL[key],
                source_id=source_file,
                chunk_id=cid,
            ))
    return out


# ════════════════════════ [5] Evidence Sufficiency & Conflict Gate ══════════

def sufficiency_gate(schema: AnswerSchema, evidences: list[NormalizedEvidence]) -> str | None:
    """[5] 통과하면 None, 막히면 사유 문자열. 사유가 있으면 호출부는 MODE C로 간다 —
    모델에게 부족한 정보를 추측하게 하지 않는다."""
    if not evidences:
        return "구조화 evidence 0건"
    by_condition: dict[str, str] = {}
    for e in evidences:
        prev = by_condition.setdefault(e.condition, e.value)
        if prev != e.value:
            return f"조건 '{e.condition}'에 상충하는 값({prev} vs {e.value})"
    if len(by_condition) < schema.min_conditions:
        return f"조건 {len(by_condition)}종 < 필요 {schema.min_conditions}종"
    return None


# ═════════════════════════════════ [6] Atomic Claim Planner ═════════════════

@dataclass
class AtomicClaim:
    label: str                       # "운용전환일 이후 위험등급"
    value: str                       # "5등급"
    condition: str                   # "운용전환일 이후"
    source_id: str                   # "R2_KR5147430065.pdf"
    cid: str = ""                    # "C1" — matrix 행 식별자
    mandatory: bool = True
    evidence_ids: tuple[str, ...] = ()  # 이 claim을 뒷받침하는 NormalizedEvidence.eid


# 기존 호출부·실험 스크립트 호환용 이름.
RequiredClaim = AtomicClaim


def plan_claims(schema: AnswerSchema, evidences: list[NormalizedEvidence]) -> list[AtomicClaim]:
    """[6] 조건 1개당 mandatory claim 1개. 같은 조건을 여러 evidence가 뒷받침하면
    (동일 값임은 [5]가 보증) claim은 하나로 두고 evidence_ids에 전부 매단다 —
    claim을 중복시키면 라벨이 겹쳐 validator 집계가 조용히 뭉개진다."""
    claims: dict[str, AtomicClaim] = {}
    for e in evidences:
        c = claims.get(e.condition)
        if c is None:
            c = claims[e.condition] = AtomicClaim(
                label=f"{e.condition} {schema.label}",
                value=e.value,
                condition=e.condition,
                source_id=e.source_id,
                cid=f"C{len(claims) + 1}",
            )
        c.evidence_ids += (e.eid,)
    return list(claims.values())


# ═══════════════════════ [7] Claim ↔ Evidence Coverage Matrix ═══════════════
#
#            E1   E2
#     C1     ✓
#     C2          ✓
# mandatory claim은 전부 실제 evidence 한 건 이상에 연결돼야 한다. 프레임워크를 새로
# 만들지 않고 claim이 들고 있는 evidence_ids를 그대로 행으로 읽는다.

def coverage_matrix(claims: list[AtomicClaim]) -> dict[str, tuple[str, ...]]:
    return {c.cid: c.evidence_ids for c in claims}


def matrix_complete(claims: list[AtomicClaim]) -> bool:
    mandatory = [c for c in claims if c.mandatory]
    return bool(mandatory) and all(c.evidence_ids for c in mandatory)


# ═════════════════════════════════════ AnswerPlan ═══════════════════════════

@dataclass
class AnswerPlan:
    intent: str
    required_claims: list[AtomicClaim]
    required_structure: list[str] = field(default_factory=list)
    forbidden_behaviors: list[str] = field(default_factory=list)
    allowed_citations: list[str] = field(default_factory=list)
    schema: AnswerSchema | None = None
    evidences: list[NormalizedEvidence] = field(default_factory=list)
    matrix: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # MODE A(결정론 렌더) 자격. 단일 근거 문서 + matrix 완전 + 모든 claim이 조건·값을
    # 갖출 때만 True. 여러 문서가 섞이면 렌더 문장이 어느 상품 얘기인지 코드가 판단해야
    # 하므로 자격을 주지 않는다.
    deterministic_ready: bool = False
    trace: list[str] = field(default_factory=list)


# 기존 이름 호환.
AnswerContract = AnswerPlan


def build_answer_plan(
    question: str,
    evidence_ids: list[str],
    allowlist: set[str],
    loader=_load_parsed,
) -> AnswerPlan | None:
    """[2]→[4]→[5]→[6]→[7]을 순서대로 통과할 때만 plan을 만든다. 어느 단계든 막히면
    None — 호출부는 기존 production path(MODE C)를 그대로 쓴다. 각 단계의 판정은
    plan.trace에 남아 think_trace로 그대로 설명 가능하다(작업 지시 §17)."""
    trace: list[str] = []

    schema = classify_schema(question)
    if schema is None:
        return None
    trace.append(f"[2] schema={schema.intent} slots={list(schema.required_slots)}")

    evidences = normalize_evidence(schema, evidence_ids, allowlist, loader)
    if evidences is None:
        return None
    trace.append(f"[4] normalized evidence {len(evidences)}건")

    blocked = sufficiency_gate(schema, evidences)
    if blocked:
        return None
    trace.append("[5] sufficiency/conflict PASS")

    claims = plan_claims(schema, evidences)
    trace.append(f"[6] mandatory claims {len(claims)}건")

    matrix = coverage_matrix(claims)
    if not matrix_complete(claims):
        return None
    trace.append(f"[7] matrix {len(matrix)}/{len(claims)} grounded")

    citations = sorted({c.source_id for c in claims})
    conditions = [c.condition for c in claims]
    # MODE A 자격은 **evidence** 기준으로 센다. claim은 조건별로 합쳐지면서 첫 evidence의
    # source_id만 남기 때문에, claim만 보면 두 상품에서 온 근거가 한 문서처럼 보인다.
    # "두 상품 위험등급"류 질의에서 한 상품만 렌더하는 것이 정확히 막아야 할 실패다.
    evidence_sources = {e.source_id for e in evidences}
    ready = len(evidence_sources) == 1 and all(c.condition and c.value for c in claims)
    trace.append(f"[8] deterministic_ready={ready} (근거 문서 {len(evidence_sources)}종)")

    return AnswerPlan(
        intent=schema.intent,
        required_claims=claims,
        required_structure=[f"조건({'/'.join(conditions)})을 분리해서 서술"],
        forbidden_behaviors=[f"{schema.label}을 하나의 값으로 단정", "근거에 없는 값 추가"],
        allowed_citations=citations,
        schema=schema,
        evidences=evidences,
        matrix=matrix,
        deterministic_ready=ready,
        trace=trace,
    )


# 기존 이름 호환(scripts/experiments, 과거 호출부).
build_answer_contract = build_answer_plan


# ═══════════════════════════════════ [8] Execution Router ═══════════════════

MODE_A = "MODE_A(deterministic_render)"
MODE_B = "MODE_B(contract_constrained_hcx)"
MODE_C = "MODE_C(legacy_rag)"


def select_mode(plan: AnswerPlan | None, *, hcx_answer_usable: bool) -> str:
    """[8] 우선순위는 A > B > C지만, **A는 HCX 답변이 어차피 폐기될 자리에서만** 고른다.

    왜 A를 상시 1순위로 쓰지 않는가: 결정론 렌더는 plan에 담긴 축만 말한다. "위험등급과
    특징을 알려줘" 같은 복합 질의에서 A로 전면 대체하면 나머지 하위질문이 통째로 사라져
    요구사항 충족(지표 3)이 되레 깎인다. 질의 문장을 뜯어 "다른 것도 물었는지"를 추론하는
    것은 이 Planner가 하지 않기로 한 free-text 해석이라, 범위 판단 대신 **비교 대상이
    SAFE_FALLBACK(정보량 0)인 자리**로 A를 한정했다. 그 자리에서 A는 구조적으로 후퇴가
    불가능하다. 통과한 답변에 대한 보완은 render_missing_claims()의 부착으로 처리한다."""
    if plan is None:
        return MODE_C
    if not hcx_answer_usable and plan.deterministic_ready:
        return MODE_A
    return MODE_B


def render_deterministic_answer(plan: AnswerPlan) -> str:
    """MODE A — HCX 생성 없이 코드가 답변을 조립한다. 값·조건·근거 문서는 전부 plan에서
    오고 코드가 새로 만드는 것은 연결 문구뿐이다. 태그는 allowed_citations(=allowlist
    통과분)만 쓰므로 L2를 구조적으로 통과한다 — 그래도 호출부가 verify_answer를 다시
    돌린다(Planner가 L2를 대체하지 않는다)."""
    label = plan.schema.label if plan.schema else "해당 항목"
    src = plan.allowed_citations[0]
    lines = [f"{label}은 조건에 따라 다르게 적용됩니다."]
    for c in plan.required_claims:
        lines.append(f"- {c.condition}: <{src}>{c.value}</{src}>")
    lines.append(f"따라서 시점에 따라 {label}이 달라지므로 어느 시점 기준인지 함께 확인하셔야 합니다.")
    return "\n".join(lines)


def render_contract_instruction(plan: AnswerPlan) -> str:
    """MODE B — facts와 claim은 이미 코드가 확정했고, HCX는 문장화만 한다.
    지시는 최소화한다.

    마지막 두 줄이 L1(looks_truncated 오탐)·L2(allowlist 밖 인용)를 겨냥한다 — T-024
    raw content에서 모델이 <>를 강조 괄호로 쓴 것이 두 층의 직접 원인이었다. 이 문구는
    plan이 생성된 질의에만 붙고 전역 프롬프트(system/tool description)는 건드리지
    않는다 — 전역 개입은 #27/#28/#59에서 악화가 실측된 전례가 있다."""
    lines = ["[답변 요건] 아래 항목을 하나도 빠뜨리지 말고 모두 포함해 자연어로 답변하세요."]
    for c in plan.required_claims:
        lines.append(f"- {c.label}: {c.value} (근거 문서: {c.source_id})")
    lines.append("값과 조건을 변경하거나 생략하지 마세요. 위 항목 외의 새로운 사실을 추가하지 마세요.")
    tag = plan.allowed_citations[0]
    lines.append(
        f"근거 표기는 <{tag}>근거 문장</{tag}> 처럼 여는 태그와 닫는 태그가 짝을 이루는 "
        "형태로만 쓰세요."
    )
    lines.append("펀드명·숫자·강조에는 < > 기호를 쓰지 마세요 — < >는 근거 태그 전용입니다.")
    return "\n".join(lines)


def contract_instruction(question: str, evidence_ids: list[str], allowlist: set[str]) -> str | None:
    """MODE B 단일 진입점. 지원 케이스가 아니면 None."""
    plan = build_answer_plan(question, evidence_ids, allowlist)
    return render_contract_instruction(plan) if plan else None


# ═══════════════════════════ [9] Claim Contract Validator ═══════════════════

@dataclass
class ContractValidationResult:
    per_claim: dict[str, bool]   # claim.label -> 충족 여부
    missing: list[str]           # 누락된 claim.cid
    satisfied: bool


def validate_claims(answer: str, plan: AnswerPlan) -> ContractValidationResult:
    """[9] 최종 답변이 이번 실행에서 만들어진 plan을 충족하는지 결정론적으로 본다.
    testset의 expected keyword가 아니라 evidence에서 나온 dynamic claim을 검사한다.

    조건과 값이 **둘 다** 있어야 인정한다 — 값만 있으면 조건 collapse(두 값을 하나로
    합쳐버리는 실패)를 그대로 통과시키는 셈이 된다."""
    a = _WS_RE.sub("", answer)
    per_claim = {
        c.label: _WS_RE.sub("", c.condition) in a and _WS_RE.sub("", c.value) in a
        for c in plan.required_claims
    }
    missing = [c.cid for c in plan.required_claims if c.mandatory and not per_claim[c.label]]
    return ContractValidationResult(per_claim, missing, not missing)


def render_missing_claims(plan: AnswerPlan, missing_cids: list[str]) -> str:
    """[9] 복구 — 통과한 답변에서 빠진 mandatory claim만 결정론적으로 덧붙인다.
    전면 대체가 아니라 부착인 이유는 select_mode() 주석과 같다: 답변에 이미 들어 있는
    다른 하위질문 내용을 날리지 않기 위함이다."""
    src = plan.allowed_citations[0]
    rows = [f"- {c.condition}: <{src}>{c.value}</{src}>"
            for c in plan.required_claims if c.cid in missing_cids]
    label = plan.schema.label if plan.schema else "해당 항목"
    return "\n".join([f"덧붙여, {label}은 조건에 따라 다음과 같이 달라집니다.", *rows])


def contract_coverage(answer: str, plan: AnswerPlan) -> dict:
    """기존 호출부 호환 래퍼 — validate_claims()의 얇은 view."""
    r = validate_claims(answer, plan)
    return {"per_claim": r.per_claim, "all_covered": r.satisfied}


def _demo() -> None:
    # 합성 상품만 사용한다 — 실제 펀드명·질의 문장에 과적합하지 않음을 확인하기 위함.
    dual = {"risk_grade": {"value": {"before": 2, "after_transfer": 3}}}
    single = {"risk_grade": {"value": 4}}
    unknown_key = {"risk_grade": {"value": {"before": 1, "after_merger": 2}}}
    conflict = {"risk_grade": {"value": {"before": 9, "after_transfer": 3}}}
    store = {"AAA1": dual, "AAA2": dual, "CCC1": single, "EEE1": unknown_key, "FFF1": conflict}
    load = store.get
    ALLOW = {"R2_AAA1.pdf"}

    # 발동: 조건→값 dict + 축 질의
    p = build_answer_plan("합성상품가 위험등급이 어떻게 되나요?", ["R2_AAA1.pdf#exact"], ALLOW, load)
    assert p is not None and len(p.required_claims) == 2
    assert {x.value for x in p.required_claims} == {"2등급", "3등급"}
    assert {x.condition for x in p.required_claims} == {"운용전환일 이전", "운용전환일 이후"}
    assert p.allowed_citations == ["R2_AAA1.pdf"] and p.deterministic_ready
    # [7] matrix — 모든 mandatory claim이 실제 evidence에 연결돼 있다
    assert p.matrix == {"C1": ("E1",), "C2": ("E2",)}
    assert matrix_complete(p.required_claims)
    # 질의 띄어쓰기가 달라도 발동(공백 제거 정규화)
    assert build_answer_plan("합성상품가의 위험 등급은?", ["R2_AAA1.pdf#exact"], ALLOW, load)
    # 무관한 evidence가 섞여도 발동
    assert build_answer_plan(
        "합성상품가 위험등급?", ["R2_AAA1.pdf#exact", "doc20.docx#c1"], ALLOW | {"doc20.docx"}, load)
    # 같은 값을 두 문서가 뒷받침하면 claim은 2건 유지 + evidence 2건씩 매달린다
    dup = build_answer_plan("두 상품 위험등급", ["R2_AAA1.pdf#exact", "R2_AAA2.pdf#exact"],
                            {"R2_AAA1.pdf", "R2_AAA2.pdf"}, load)
    assert dup and len(dup.required_claims) == 2
    assert all(len(v) == 2 for v in dup.matrix.values())
    assert not dup.deterministic_ready  # 근거 문서 2종 → MODE A 자격 없음

    # 미발동 — 단일 값(collapse할 조건이 없음)
    assert build_answer_plan("합성상품다 위험등급?", ["R2_CCC1.pdf#exact"], {"R2_CCC1.pdf"}, load) is None
    # 미발동 — 다른 축 질의(요구사항 초과 방지)
    assert build_answer_plan("합성상품가 총보수가 얼마인가요?", ["R2_AAA1.pdf#exact"], ALLOW, load) is None
    # 미발동 — 제도 질의 / evidence 없음
    assert build_answer_plan("연금저축 세액공제 한도는?", ["doc20.docx#c1"], {"doc20.docx"}, load) is None
    assert build_answer_plan("위험등급이 어떻게 되나요?", [], set(), load) is None
    # 미발동 — 의미검색 청크(정확 매칭이 아님)
    assert build_answer_plan("합성상품가 위험등급?", ["R2_AAA1.pdf#c3"], ALLOW, load) is None
    # 미발동 — allowlist 밖(인용 불가능한 근거로 claim을 만들지 않음)
    assert build_answer_plan("합성상품가 위험등급?", ["R2_AAA1.pdf#exact"], set(), load) is None
    # 미발동 — 등재되지 않은 조건 키(라벨을 지어내지 않음)
    assert build_answer_plan("합성상품마 위험등급?", ["R2_EEE1.pdf#exact"], {"R2_EEE1.pdf"}, load) is None
    # 미발동 — [5] 같은 조건에 상충하는 값
    assert build_answer_plan("위험등급?", ["R2_AAA1.pdf#exact", "R2_FFF1.pdf#exact"],
                             {"R2_AAA1.pdf", "R2_FFF1.pdf"}, load) is None

    # [8] router
    assert select_mode(None, hcx_answer_usable=False) == MODE_C
    assert select_mode(p, hcx_answer_usable=True) == MODE_B
    assert select_mode(p, hcx_answer_usable=False) == MODE_A
    assert select_mode(dup, hcx_answer_usable=False) == MODE_B  # 자격 없으면 A로 안 간다

    # MODE B 지시문: 값·조건·태그 규칙이 모두 들어가고, 태그는 allowlist ID만 쓴다
    inst = render_contract_instruction(p)
    assert "2등급" in inst and "3등급" in inst
    assert "<R2_AAA1.pdf>" in inst and "</R2_AAA1.pdf>" in inst

    # MODE A 렌더: 값·조건이 전부 있고 태그가 짝을 이루며 allowlist ID만 쓴다
    det = render_deterministic_answer(p)
    assert validate_claims(det, p).satisfied
    assert set(re.findall(r"<([^<>/]+)>", det)) == {"R2_AAA1.pdf"}
    assert det.count("<R2_AAA1.pdf>") == det.count("</R2_AAA1.pdf>") == 2

    # [9] validator: 조건과 값이 둘 다 있어야 인정(값만 있으면 collapse를 통과시키는 셈)
    full = "운용전환일 이전에는 2등급, 운용전환일 이후에는 3등급입니다."
    assert validate_claims(full, p).satisfied
    # 조건 collapse(두 값을 하나로 뭉갬) — C1만 남고 C2가 사라진 실패를 그대로 잡는다
    collapsed = "이 상품의 위험등급은 운용전환일 이전 기준 2등급입니다."
    partial = validate_claims(collapsed, p)
    assert not partial.satisfied and partial.missing == ["C2"]
    # 값만 있고 조건이 없으면 둘 다 미충족 — collapse를 통과시키지 않는다
    assert validate_claims("위험등급은 2등급입니다.", p).missing == ["C1", "C2"]
    # 복구 부착: 누락분만 붙고, 붙인 뒤에는 충족된다
    patched = collapsed + "\n\n" + render_missing_claims(p, partial.missing)
    assert "3등급" in patched and validate_claims(patched, p).satisfied
    assert contract_coverage(full, p)["all_covered"]


if __name__ == "__main__":
    _demo()
    print("ok")
