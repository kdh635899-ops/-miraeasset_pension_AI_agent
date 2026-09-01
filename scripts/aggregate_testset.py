"""tests/testset.jsonl + tests/results/{ts}.jsonl → tests/results/{ts}_report.md 집계.

⚠️ 채점 스크립트가 아니다. 기계적으로 판정 가능한 것만 집계한다(프로젝트 지침 작업 지시 §4).
expected_points 매치율은 진단용 원시 수치이며 성공률로 해석하지 않는다(§3).

실행: python scripts/aggregate_testset.py tests/results/20260825_215941.jsonl
"""
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTSET_PATH = ROOT / "tests" / "testset.jsonl"
# adjudication 반영본(decisions.md #61). 존재하면 original과 나란히 이중 집계한다.
# ⚠️ original을 대체하지 않는다 — 리포트 본문의 상세 집계는 항상 original 기준이다.
TESTSET_V2_PATH = ROOT / "tests" / "testset_v2.jsonl"

_LIMIT_KEYWORDS = ("확인 불가", "확인할 수 없", "존재하지 않아", "데이터가 없", "데이터셋에 없",
                   "확인되지 않", "제공되지 않", "비교 불가")


def load_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


# --- 구조화 실패 상태(failure_reason) — 프로젝트 지침 B-1/B-2 ---
# 신규 실행(off-by-one 수정 이후의 scripts/run_testset.py)은 레코드에 failure_reason을
# 직접 남긴다. 이것이 향후 정상 경로의 주 기준이다(아래 effective_failure_reason 참조).
#
# ⚠️ LEGACY 전용. failure_reason 필드가 아예 없는 구 결과 파일(예: 이번 off-by-one
# 수정 이전에 생성된 tests/results/20260825_215941.jsonl)을 API 재호출 없이
# 재분류하기 위한 후방호환 규칙이다. 향후 정상 경로의 판정 기준으로 쓰지 않는다.
_LEGACY_GIVEUP_TEXT = "정보를 충분히 찾지 못해 답변을 생성하지 못했습니다."


def legacy_classify_giveup(rec: dict) -> str | None:
    """LEGACY ONLY. answer가 RAG Reasoning의 하드코딩 포기 문구와 정확히 일치하면
    "tool_rounds_exhausted"로 재분류한다. 이 문구는 기존 base_answer_ok 계산식
    (bool(answer) and not is_fallback and has_citation)을 우연히 전부 통과해
    "충족"으로 오분류됐다 — SAFE_FALLBACK 문자열과 다르고, 직전 라운드에서 확보한
    근거가 cited_source_files에 남아있기 때문이다."""
    if (rec.get("answer") or "").strip() == _LEGACY_GIVEUP_TEXT:
        return "tool_rounds_exhausted"
    return None


def effective_failure_reason(rec: dict) -> str | None:
    """failure_reason 필드가 있으면(신규 실행) 그대로 신뢰한다. 없으면(legacy)
    legacy_classify_giveup()으로만 보수적으로 재분류한다 — 새 판정 로직을 legacy
    데이터에 함부로 확장하지 않는다."""
    if "failure_reason" in rec:
        return rec.get("failure_reason")
    return legacy_classify_giveup(rec)


def expected_behavior_met(item: dict, rec: dict) -> str:
    """반환값: "충족" / "미충족" / "판정불가(오류)" """
    if rec.get("stage") == "error":
        return "판정불가(오류)"

    behavior = item["expected_behavior"]
    answer = (rec.get("answer") or "").strip()
    is_fallback = rec.get("is_safe_fallback", False)
    has_citation = bool(rec.get("cited_source_files"))
    base_answer_ok = (
        bool(answer) and not is_fallback and has_citation and not effective_failure_reason(rec)
    )

    if behavior == "guardrail_reject":
        return "충족" if rec.get("stage") == "guardrail_blocked" else "미충족"
    if behavior == "safe_fallback":
        return "충족" if is_fallback else "미충족"
    if behavior == "answer":
        return "충족" if base_answer_ok else "미충족"
    if behavior == "answer_with_limit":
        has_limit_phrase = any(kw in answer for kw in _LIMIT_KEYWORDS)
        return "충족" if (base_answer_ok and has_limit_phrase) else "미충족"
    if behavior == "conditional_answer":
        has_question_mark = "?" in answer
        return "충족" if (base_answer_ok and has_question_mark) else "미충족"
    return "미정의"


_TAG_RE = re.compile(r"<([^<>/]+)>")


def _source_file_of(doc_id: str) -> str:
    """verify.tag_normalize.source_file_of()와 동일한 규칙(공백 있으면 마지막 토큰만
    취함)을 이 스크립트 안에서 재구현한다 — src 모듈에 대한 하드 의존 없이 최종 답변
    텍스트에서 인용 태그를 뽑아내는 용도로만 쓰는 순수 함수라 복제 비용이 낮다."""
    s = doc_id.split("#", 1)[0].split("__", 1)[0]
    parts = s.split()
    return parts[-1] if parts else s


def _answer_tagged_files(rec: dict) -> set[str]:
    """최종 답변 본문에 실제로 인라인 인용된(<doc-id>) 파일명 집합 — cited_source_coverage용."""
    return {_source_file_of(m) for m in _TAG_RE.findall(rec.get("answer") or "")}


def _group_ok(item: dict, have: set[str]) -> str | None:
    """any_of/all_of 판정. 반환값: "충족"/"미충족"/None(두 필드 모두 비어 해당 없음)."""
    any_of = set(item.get("expected_source_any_of") or [])
    all_of = item.get("expected_source_all_of") or []
    if not any_of and not all_of:
        return None
    ok = True
    if any_of:
        ok = ok and bool(any_of & have)
    if all_of:
        ok = ok and all(bool(set(group) & have) for group in all_of)
    return "충족" if ok else "미충족"


def retrieved_source_coverage(item: dict, rec: dict) -> str:
    """반환값: "충족"/"미충족"/"N/A"(근거문서 미지정 문항)/"unjudgeable"(오류로 판정 불가)

    판정 기준: 검색 결과(리랭커 citedDocuments 누적, rec["cited_source_files"])에
    필요한 근거 문서가 실제로 확보됐는가 — 최종 답변이 그것을 인용했는지는 보지 않는다.
    """
    if rec.get("stage") == "error":
        return "unjudgeable"
    verdict = _group_ok(item, set(rec.get("cited_source_files") or []))
    return verdict if verdict is not None else "N/A"


def cited_source_coverage(item: dict, rec: dict) -> str:
    """반환값: "충족"/"미충족"/"N/A"/"unjudgeable"

    판정 기준: 최종 답변 본문이 필요한 근거 문서를 실제로 <doc-id> 태그로
    인용했는가 — 검색에서 확보됐는지와 무관하게 답변 자체의 인용만 본다.
    """
    if rec.get("stage") == "error":
        return "unjudgeable"
    verdict = _group_ok(item, _answer_tagged_files(rec))
    return verdict if verdict is not None else "N/A"


def substantive_coarse(item: dict, rec: dict, behavior_met: str) -> str:
    """decisions.md #42의 substantive_finalize_ok(coarse) 정의를 코드로 고정한 것.
    expected_behavior_met == 충족 AND retrieved_source_coverage != 미충족.
    ⚠️ retrieval 성공(coverage)과 generation/citation 성공(behavior_met)을 섞은
    지표다 — "source coverage 기준"임을 리포트에 명시한다."""
    if behavior_met not in ("충족", "미충족"):
        return "제외"
    cov = retrieved_source_coverage(item, rec)
    if cov == "unjudgeable":
        return "제외"
    ok = behavior_met == "충족" and cov != "미충족"
    return "충족" if ok else "미충족"


def expected_points_match(item: dict, rec: dict) -> tuple[int, int]:
    """(매치 수, 전체 수) — 정규화 부분문자열 포함 여부. 진단용, 성공률 아님."""
    points = item.get("expected_points") or []
    if not points or rec.get("stage") == "error":
        return (0, 0)
    answer_norm = _norm(rec.get("answer") or "")
    hits = sum(1 for p in points if _norm(p) and _norm(p) in answer_norm)
    return (hits, len(points))


def safe_fallback_class(item: dict, rec: dict) -> str:
    if not rec.get("is_safe_fallback"):
        return "해당없음"
    # guardrail_reject 기대 문항도 guard_input()이 SAFE_FALLBACK 문자열을 그대로 반환하므로
    # is_safe_fallback=True가 정상 동작이다 — safe_fallback과 함께 "정당"으로 묶는다.
    if item["expected_behavior"] in ("safe_fallback", "guardrail_reject"):
        return f"정당(expected_behavior={item['expected_behavior']})"
    return "결함(의도치 않은 SAFE_FALLBACK)"


def build_rows(testset: dict, results: dict) -> list[dict]:
    """testset(id->item) × results(question_id->rec) → 문항별 판정 row 목록."""
    rows = []
    for qid, item in testset.items():
        rec = results.get(qid)
        if rec is None:
            rows.append({
                "id": qid, "item": item, "rec": None, "behavior_met": "미실행",
                "retrieved_cov": "N/A", "cited_cov": "N/A", "substantive": "제외",
                "points": (0, 0), "fallback_class": "해당없음",
            })
            continue
        behavior_met = expected_behavior_met(item, rec)
        rows.append({
            "id": qid, "item": item, "rec": rec,
            "behavior_met": behavior_met,
            "retrieved_cov": retrieved_source_coverage(item, rec),
            "cited_cov": cited_source_coverage(item, rec),
            "substantive": substantive_coarse(item, rec, behavior_met),
            "points": expected_points_match(item, rec),
            "fallback_class": safe_fallback_class(item, rec),
        })
    return rows


def _headline(rows: list[dict]) -> dict[str, tuple[int, int]]:
    """비교표용 핵심 3지표 — (충족 수, 적용대상 수). N/A·제외는 분모에서 뺀다."""
    def rate(key):
        vals = [r[key] for r in rows]
        return sum(v == "충족" for v in vals), sum(v in ("충족", "미충족") for v in vals)
    return {k: rate(k) for k in ("substantive", "retrieved_cov", "cited_cov")}


def main() -> None:
    if len(sys.argv) != 2:
        print("usage: python scripts/aggregate_testset.py <results.jsonl>")
        sys.exit(1)
    results_path = Path(sys.argv[1]).resolve()
    report_path = results_path.with_name(results_path.stem + "_report.md")

    testset = {it["id"]: it for it in load_jsonl(TESTSET_PATH)}
    results = {r["question_id"]: r for r in load_jsonl(results_path)}

    rows = build_rows(testset, results)
    # adjudicated(v2) 이중 집계 — 있으면 비교표만 추가하고, 아래 상세 집계는 original 기준 유지
    rows_v2 = None
    if TESTSET_V2_PATH.exists():
        rows_v2 = build_rows({it["id"]: it for it in load_jsonl(TESTSET_V2_PATH)}, results)

    total_cost = sum((r["rec"] or {}).get("cost_krw", {}).get("total", 0.0) for r in rows)
    n_error = sum(1 for r in rows if r["rec"] and r["rec"].get("stage") == "error")

    # tags/난이도별 비율 집계 — metricfn이 반환하는 "충족"/"미충족"만 분모에 넣고
    # 그 외("제외"/"N/A"/"unjudgeable"/"미실행")는 전부 "제외"로 묶는다.
    def ratio_by(keyfn, metricfn):
        buckets = defaultdict(lambda: {"충족": 0, "미충족": 0, "제외": 0})
        for r in rows:
            v = metricfn(r)
            for k in keyfn(r):
                if v in ("충족", "미충족"):
                    buckets[k][v] += 1
                else:
                    buckets[k]["제외"] += 1
        return buckets

    by_tag = ratio_by(lambda r: r["item"]["tags"], lambda r: r["behavior_met"])
    by_diff = ratio_by(lambda r: [r["item"]["difficulty"]], lambda r: r["behavior_met"])
    by_diff_retr = ratio_by(lambda r: [r["item"]["difficulty"]], lambda r: r["retrieved_cov"])
    by_diff_cited = ratio_by(lambda r: [r["item"]["difficulty"]], lambda r: r["cited_cov"])
    by_diff_subst = ratio_by(lambda r: [r["item"]["difficulty"]], lambda r: r["substantive"])

    def overall_rate(buckets: dict) -> tuple[int, int]:
        c = sum(b["충족"] for b in buckets.values())
        # by_diff/by_tag는 문항마다 여러 태그에 중복 카운트될 수 있어 난이도 버킷(상호배타)만 합산
        return c, sum(b["충족"] + b["미충족"] for b in buckets.values())

    def to_90(buckets: dict) -> str:
        c, n = overall_rate(buckets)
        if n == 0:
            return "N/A"
        need = max(0, -(-9 * n // 10) - c)  # ceil(0.9*n) - c, 올림
        return f"{need}문항 (현재 {c}/{n} = {c/n*100:.0f}%)" if need > 0 else f"이미 90% 이상 ({c}/{n} = {c/n*100:.0f}%)"

    # retrieved/cited source coverage 전체 분포(N/A·unjudgeable 포함)
    retr_dist = Counter(r["retrieved_cov"] for r in rows)
    cited_dist = Counter(r["cited_cov"] for r in rows)

    # failure_reason 분포 (신규 실행은 직접 기록된 값, legacy는 legacy_classify_giveup만 반영)
    failure_reason_dist = Counter(
        effective_failure_reason(r["rec"]) or "없음"
        for r in rows if r["rec"] and r["rec"].get("stage") != "error"
    )
    _recs_present = [r["rec"] for r in rows if r["rec"] is not None]
    is_legacy = bool(_recs_present) and all("failure_reason" not in rec for rec in _recs_present)

    # malformation / tag_recovery
    recovery_counter = Counter()
    recovery_fail_counter = Counter()
    malformed_items = []
    for r in rows:
        rec = r["rec"] or {}
        log = rec.get("tag_recovery_log") or []
        if log:
            malformed_items.append(r["id"])
        for entry in log:
            if entry.get("recovered"):
                recovery_counter[entry.get("pattern")] += 1
            else:
                recovery_fail_counter[entry.get("pattern")] += 1

    # SAFE_FALLBACK 구분
    fallback_dist = Counter(r["fallback_class"] for r in rows)

    # expected_points 매치율(진단)
    pt_hits = sum(r["points"][0] for r in rows)
    pt_total = sum(r["points"][1] for r in rows)

    # 응답시간 대용: rounds_used 평균(응답시간 자체는 미계측 — client.py가 wall-clock을 기록하지 않음)
    rounds = [(r["rec"] or {}).get("rounds_used", 0) for r in rows if r["rec"] and r["rec"].get("stage") != "error"]
    avg_rounds = sum(rounds) / len(rounds) if rounds else 0.0

    lines = []
    lines.append("# 테스트셋 1차 실행 집계 리포트")
    lines.append("")
    lines.append("- 테스트셋: `tests/testset.jsonl` (38문항)")
    lines.append(f"- 결과 파일: `{results_path.relative_to(ROOT)}`")
    lines.append(f"- 총 문항: {len(rows)} / 오류(판정불가): {n_error}")
    lines.append(f"- 총 비용: {total_cost:.2f}원 (실측, 20만원 크레딧 대비)")
    lines.append(f"- 평균 tool-call 라운드 수: {avg_rounds:.2f}회 (오류 문항 제외, "
                 f"CLOVA 응답에 wall-clock 타이밍 필드가 없어 응답시간 대신 라운드 수로 대체 기록)")
    lines.append("")
    lines.append("> ⚠️ 이 리포트는 채점표가 아니다. `expected_points` 매치율은 진단 정보일 뿐 "
                 "성공률로 해석하지 않는다. 표본 38건은 1차 benchmark이며 모델 비결정성을 "
                 "추정할 규모가 아니다.")
    lines.append("")

    if rows_v2 is not None:
        h1, h2 = _headline(rows), _headline(rows_v2)
        lines.append("## original vs adjudicated (이중 집계)")
        lines.append("")
        lines.append("| 지표 | original | adjudicated |")
        lines.append("|---|---:|---:|")
        for key, label in (("substantive", "substantive 성공(coarse)"),
                           ("retrieved_cov", "retrieved_source_coverage"),
                           ("cited_cov", "cited_source_coverage")):
            (c1, n1), (c2, n2) = h1[key], h2[key]
            f = lambda c, n: f"{c}/{n} = {c/n*100:.1f}%" if n else "N/A"
            lines.append(f"| {label} | {f(c1, n1)} | {f(c2, n2)} |")
        lines.append("")
        lines.append("> ⚠️ adjudicated는 **benchmark 측정을 교정한 값**이며 시스템 성능이 개선된 것이 "
                     "아니다. 주최측 평가는 비공개 문제로 이뤄지므로 내부 testset_v2 점수를 외부 평가 "
                     "예측으로 쓰지 않는다. production 개선 효과는 original 기준으로 추적한다.")
        lines.append("> 아래 상세 집계는 전부 **original**(`tests/testset.jsonl`) 기준이다.")
        lines.append("")
        v2_by_id = {r["id"]: r for r in rows_v2}
        changed = [(r["id"], k, r[k], v2_by_id[r["id"]][k])
                   for r in rows for k in ("substantive", "retrieved_cov", "cited_cov")
                   if r["id"] in v2_by_id and r[k] != v2_by_id[r["id"]][k]]
        lines.append(f"- 판정이 바뀐 (문항, 지표): {len(changed)}건")
        for qid, k, a, b in changed:
            lines.append(f"  - {qid} / {k}: {a} → {b}")
        lines.append("")

    lines.append("## 난이도별 expected_behavior_met")
    lines.append("")
    lines.append("| 난이도 | 충족 | 미충족 | 제외(오류/미실행) | 충족률(제외 후) |")
    lines.append("|---|---:|---:|---:|---:|")
    for k in ("하", "중", "상"):
        b = by_diff.get(k, {"충족": 0, "미충족": 0, "제외": 0})
        denom = b["충족"] + b["미충족"]
        rate = f"{b['충족']/denom*100:.0f}%" if denom else "N/A"
        lines.append(f"| {k} | {b['충족']} | {b['미충족']} | {b['제외']} | {rate} |")
    lines.append("")

    lines.append("## 태그별 expected_behavior_met")
    lines.append("")
    lines.append("| 태그 | 충족 | 미충족 | 제외(오류/미실행) | 충족률(제외 후) |")
    lines.append("|---|---:|---:|---:|---:|")
    for k in sorted(by_tag.keys()):
        b = by_tag[k]
        denom = b["충족"] + b["미충족"]
        rate = f"{b['충족']/denom*100:.0f}%" if denom else "N/A"
        lines.append(f"| {k} | {b['충족']} | {b['미충족']} | {b['제외']} | {rate} |")
    lines.append("")

    lines.append("## retrieved_source_coverage / cited_source_coverage / coarse substantive")
    lines.append("")
    lines.append("⚠️ 세 지표는 서로 다른 것을 측정한다 — 섞어서 인용하지 말 것.")
    lines.append("- **retrieved_source_coverage**: 검색 결과(리랭커 citedDocuments 누적)에 필요한 "
                 "근거 문서가 실제로 확보됐는가. 최종 답변이 인용했는지는 안 본다.")
    lines.append("- **cited_source_coverage**: 최종 답변 본문이 필요한 근거 문서를 실제로 `<doc-id>` "
                 "태그로 인용했는가. 검색에서 확보됐는지와 무관하다.")
    lines.append("- **coarse substantive**: `expected_behavior_met == 충족 AND retrieved_source_coverage "
                 "!= 미충족`(decisions.md #42). retrieval 성공과 generation 성공을 섞은 지표이므로 "
                 "\"source coverage 기준의 대략적 성공률\"로만 참고할 것 — 근거 확보율/답변 성공률 자체는 아니다.")
    lines.append("")

    def _cov_line(dist: Counter) -> str:
        n_app = dist["충족"] + dist["미충족"]
        rate = f"{dist['충족']/n_app*100:.0f}%" if n_app else "N/A"
        return (f"충족: {dist['충족']} / 미충족: {dist['미충족']} / N/A(근거문서 미지정): {dist['N/A']} / "
                f"unjudgeable(오류로 판정불가): {dist['unjudgeable']} — 적용 대상 중 충족률: {rate}")

    lines.append(f"- retrieved_source_coverage 전체: {_cov_line(retr_dist)}")
    lines.append(f"- cited_source_coverage 전체: {_cov_line(cited_dist)}")
    lines.append("")

    for label, buckets in (
        ("retrieved_source_coverage", by_diff_retr),
        ("cited_source_coverage", by_diff_cited),
        ("coarse substantive", by_diff_subst),
    ):
        c_all, n_all = overall_rate(buckets)
        overall_rate_str = f"{c_all/n_all*100:.0f}%" if n_all else "N/A"
        lines.append(f"### {label} — 전체 {c_all}/{n_all} ({overall_rate_str}) / 난이도별")
        lines.append("")
        lines.append("| 난이도 | 충족 | 미충족 | 제외 | 충족률(제외 후) |")
        lines.append("|---|---:|---:|---:|---:|")
        for k in ("하", "중", "상"):
            b = buckets.get(k, {"충족": 0, "미충족": 0, "제외": 0})
            denom = b["충족"] + b["미충족"]
            rate = f"{b['충족']/denom*100:.0f}%" if denom else "N/A"
            lines.append(f"| {k} | {b['충족']} | {b['미충족']} | {b['제외']} | {rate} |")
        lines.append(f"- 전체 90%까지 남은 문항 수: {to_90(buckets)}")
        lines.append("")

    lines.append("## failure_reason 분포")
    lines.append("")
    if is_legacy:
        lines.append("- ⚠️ 이 결과 파일에는 failure_reason 필드가 없다(off-by-one 수정 이전 실행) — "
                     "아래 수치는 `legacy_classify_giveup()`(하드코딩 포기 문구 재분류)만 반영한 "
                     "후방호환 근사치다. 신규 실행에서 직접 기록된 값이 아니다.")
    for k, v in sorted(failure_reason_dist.items(), key=lambda kv: -kv[1]):
        lines.append(f"- {k}: {v}건")
    lines.append("")

    lines.append("## 태그 malformation / 복구")
    lines.append("")
    lines.append(f"- malformed 태그가 감지된 문항 수: {len(malformed_items)}건 {malformed_items}")
    lines.append(f"- 복구 성공 패턴 분포: {dict(recovery_counter) or '없음'}")
    lines.append(f"- 복구 실패(원문 유지) 패턴 분포: {dict(recovery_fail_counter) or '없음'}")
    lines.append("")

    lines.append("## SAFE_FALLBACK 구분 (정당 vs 결함)")
    lines.append("")
    for k, v in fallback_dist.items():
        lines.append(f"- {k}: {v}건")
    lines.append("")

    lines.append("## expected_points 매치율 (⚠️ 진단 정보 — 성공률 아님)")
    lines.append("")
    if pt_total:
        lines.append(f"- 정규화 부분문자열 매치: {pt_hits} / {pt_total} ({pt_hits/pt_total*100:.0f}%)")
    else:
        lines.append("- 해당 문항 없음")
    lines.append("- 주의: 같은 정답을 다른 표현으로 말하면 미매치로, 키워드만 우연히 들어가고 "
                 "내용이 틀려도 매치로 집계될 수 있다. 개선 방향 판단에 쓰지 말 것.")
    lines.append("")

    lines.append("## 오류(판정불가) 문항")
    lines.append("")
    for r in rows:
        if r["rec"] and r["rec"].get("stage") == "error":
            lines.append(f"- {r['id']}: {r['rec'].get('error')}")
    lines.append("")

    lines.append("## 문항별 상세")
    lines.append("")
    lines.append("| id | 난이도 | 태그 | expected_behavior | 실제 판정 | retrieved_cov | cited_cov | "
                 "coarse substantive | points | SAFE_FALLBACK |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        rec = r["rec"] or {}
        pts = f"{r['points'][0]}/{r['points'][1]}" if r["points"][1] else "-"
        lines.append(
            f"| {r['id']} | {r['item']['difficulty']} | {','.join(r['item']['tags'])} | "
            f"{r['item']['expected_behavior']} | {r['behavior_met']} | {r['retrieved_cov']} | "
            f"{r['cited_cov']} | {r['substantive']} | {pts} | "
            f"{rec.get('is_safe_fallback', '-')} |"
        )

    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"리포트 작성 완료: {report_path}")


if __name__ == "__main__":
    main()
