"""투자설명서(data/투자설명서/) 원문을 검색용 청크(data/index/product/chunks.jsonl)로 만든다.

프로젝트 지침 결정 #18 참조: 5축 구조화(data/parsed_product/)는 여기서 손대지 않고 그대로 재사용한다.
이 스크립트는 "원문 텍스트 인덱싱" 폴백 담당이다.

## 부분 인덱싱 (전량 아님)
문서당 평균 85,481자(100건 실측) 중 상당 부분(표본 20건 중 절반이 평균 65%)이 법정 제3부
이후로 추정되는 신탁계약서/약관 상용구 꼬리 구간이다. 참고 질의 5유형 어디에도 약관 조항
원문을 묻는 질의가 없고, 상용구가 92개 펀드에 걸쳐 근접 중복되면 BM25/벡터 검색 품질을
해친다(decisions.md #7과 동일한 실패 패턴). 따라서 전량이 아니라 "제3부 시작 전"까지만
기본 인덱싱한다.

## 안전장치 (사용자 확정, 2026-08-23)
1. 경계 탐지 실패 시 폴백: 문서 제외가 아니라 앞 40%까지 인덱싱.
2. 5축 관련 페이지(위험등급 문장/수수료표/수익률표)는 제3부 이후에 있어도 무조건 포함
   (실측: 투자실적 표가 문서 후반부에 있는 케이스 존재).
3. 5축 JSON(data/parsed_product/)의 검증된 값으로 별도 "구조화 요약" 청크를 만든다 —
   원문 표 재추출(PyMuPDF/pdfplumber 둘 다 열 밀림 오탐 실측됨, parse_prospectus.py 주석
   참조) 대신 이미 검증된 값을 그대로 마크다운으로 옮기므로 열 밀림 위험이 없다.
4. 전역적으로 표 그리드 추출은 하지 않는다(불안정함이 실측됨). 원문 페이지 텍스트는
   줄 단위로만 블록화해 표 셀을 하나의 문장으로 뭉개지 않는다(평문 flatten 금지 원칙).
   → ponytail: 이 페이지 텍스트 청크는 "구조 보존 마크다운 표"가 아니라 "원문 줄 구조
   보존" 수준의 안전한 폴백이다. 표별 정밀 구조화가 필요해지면 5축처럼 앵커 기반
   서브파서를 추가할 것.

실행: 프로젝트 루트에서 `python src/ingest/build_product_chunks.py`
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

import fitz  # noqa: E402

from ingest.build_chunks import (  # noqa: E402
    MAX_CHARS, MIN_CHARS, OVERLAP,
    add_overlap, build_blocks, group_to_text, pack_blocks, render_table,
)
from ingest.parse_prospectus import (  # noqa: E402
    RISK_GRADE_ALT_RE, RISK_GRADE_RE, RISK_GRADE_TRANSFER_RE, _norm,
)

ROOT = Path(__file__).resolve().parent.parent.parent
PROSPECTUS_DIR = ROOT / "data" / "투자설명서"
PARSED_PRODUCT_DIR = ROOT / "data" / "parsed_product"
OUT_DIR = ROOT / "data" / "index" / "product"
CHUNKS_PATH = OUT_DIR / "chunks.jsonl"
REPORT_PATH = OUT_DIR / "_chunk_report.md"

FRONT_MATTER_FALLBACK_RATIO = 0.4  # 경계 탐지 실패 시 앞 40%까지 인덱싱

FEE_ANCHOR_A, FEE_ANCHOR_B = "클래스 종류", "1,000만원 투자시"
RETURNS_ANCHOR_1Y = "최근 1년"
RETURNS_PERIOD_HINTS = ["설정일 이후", "최근 3년", "최근 5년"]
RETURNS_ANCHOR_ALT = "투자실적추이"
PART_RE = re.compile(r"제(\d)부")
PART_HEADER_MAX_OFFSET = 150  # 정규화 텍스트 기준, 페이지 앞부분에 있어야 "실제 헤더"로 인정
PERIOD_ORDER = ["1y", "2y", "3y", "5y", "since_inception"]
PERIOD_LABEL = {"1y": "1년", "2y": "2년", "3y": "3년", "5y": "5년", "since_inception": "설정일이후"}

LOOSE_5AXIS_KEYWORDS = ["위험등급", "총보수", "수익률", "클래스"]  # 제외구간 표본 확인용 (느슨한 신호)


# --------------------------------------------------------- 부(部) 경계 탐지 ----

def detect_part_headers(pages: list[str]) -> dict[int, int]:
    """법정 제1~5부의 실제 시작 페이지(1-indexed)를 추정한다.

    목차 페이지는 한 페이지에 여러 "제N부" 라벨이 몰려 나오므로 배제하고,
    페이지당 정확히 1개의 라벨이 텍스트 앞부분에 나오는 경우만 "실제 헤더" 후보로
    삼는다. 그 후보 중 1→2→3→4→5로 페이지 번호가 증가하는 조합만 채택해
    목차/각주 오탐을 배제한다.
    """
    candidates: dict[int, list[int]] = {n: [] for n in range(1, 6)}
    for i, text in enumerate(pages):
        norm = _norm(text)
        matches = [m for m in PART_RE.finditer(norm) if 1 <= int(m.group(1)) <= 5]
        if len(matches) == 1 and matches[0].start() < PART_HEADER_MAX_OFFSET:
            candidates[int(matches[0].group(1))].append(i + 1)
    chosen: dict[int, int] = {}
    prev_page = 0
    for n in range(1, 6):
        cands = [p for p in candidates[n] if p > prev_page]
        if cands:
            chosen[n] = min(cands)
            prev_page = chosen[n]
    return chosen


# --------------------------------------------------------- 5축 페이지 탐지 ----

def find_5axis_pages(pages: list[str]) -> dict[str, list[int]]:
    """5축 관련 페이지를 과다 포함(over-inclusive) 기준으로 찾는다.

    parse_prospectus.py와 동일한 앵커를 쓰되, 여기서는 "정확히 그 페이지를 골라야"
    하는 5축 JSON 추출과 달리 "놓치면 안 되는" 청킹 목적이라 더 느슨하게(페이지
    단위로만) 매칭한다. 과다 포함은 안전하다 — 청크가 하나 더 생길 뿐이다.
    """
    risk_pages, fee_pages, returns_pages = [], [], []
    for i, text in enumerate(pages):
        norm = _norm(text)
        if RISK_GRADE_RE.search(norm) or RISK_GRADE_ALT_RE.search(norm) or RISK_GRADE_TRANSFER_RE.search(norm):
            risk_pages.append(i + 1)
        if _norm(FEE_ANCHOR_A) in norm and _norm(FEE_ANCHOR_B) in norm:
            fee_pages.append(i + 1)
        has_1y = _norm(RETURNS_ANCHOR_1Y) in norm
        has_hint = any(_norm(h) in norm for h in RETURNS_PERIOD_HINTS)
        has_alt = _norm(RETURNS_ANCHOR_ALT) in norm
        if (has_1y and has_hint) or has_alt:
            returns_pages.append(i + 1)
    return {"risk_grade": risk_pages, "fees": fee_pages, "returns": returns_pages}


# --------------------------------------------------------- 5축 구조화 요약 청크 ----

def render_axis_summary(pj: dict) -> str:
    fund = pj.get("fund_name") or pj["isin"]
    lines = [f"[{fund} — 5축 구조화 요약 (data/parsed_product/{pj['isin']}.json 기반)]"]

    rg = pj.get("risk_grade") or {}
    rg_val = rg.get("value")
    if isinstance(rg_val, dict):
        lines.append(f"- 위험등급: {rg_val['before']}등급 (운용전환일 이후 {rg_val['after_transfer']}등급)")
    elif rg_val is not None:
        lines.append(f"- 위험등급: {rg_val}등급")
    else:
        lines.append("- 위험등급: 확인 불가")

    cat = pj.get("category")
    lines.append(f"- 상품분류: {', '.join(cat)}" if cat else "- 상품분류: 확인 불가")

    fees = pj.get("fees") or {}
    if fees:
        lines.append("- 총보수(클래스별, %): " + ", ".join(f"{k}={v}" for k, v in fees.items()))
    else:
        lines.append("- 총보수: 확인 불가")

    returns = pj.get("returns") or {}
    classes = pj.get("classes") or []
    present_periods = [p for p in PERIOD_ORDER if p in returns]
    if classes and present_periods:
        header = ["클래스"] + [PERIOD_LABEL[p] for p in present_periods]
        rows = [header]
        for c in classes:
            row = [c] + [
                "-" if returns[p].get(c) is None else str(returns[p][c])
                for p in present_periods
            ]
            rows.append(row)
        lines.append("- 수익률(연평균, %):")
        lines.append(render_table(rows))
    else:
        lines.append("- 수익률: 확인 불가")

    if pj.get("flags"):
        lines.append("- 파서 참고사항: " + "; ".join(pj["flags"]))
    return "\n".join(lines)


# --------------------------------------------------------- 청크 조립 ----

def section_label(page_no: int, part_headers: dict[int, int], forced: bool) -> str:
    started = [n for n, p in part_headers.items() if p <= page_no]
    label = f"제{max(started)}부" if started else "제1부"
    return f"{label} (5축 강제포함)" if forced else label


def make_chunk(source_file, isin, fund_name, idx, section, text, page, has_5axis, flags) -> dict:
    return {
        "chunk_id": f"{source_file}#c{idx}",
        "source_file": source_file,
        "isin": isin,
        "doc_type": "pdf",
        "index_name": "product",
        "fund_name": fund_name,
        "section": section,
        "heading": section,
        "text": text,
        "char_count": len(text),
        "has_5axis": has_5axis,
        "has_table": False,
        "tables": [],
        "page": page,
        "flags": flags,
    }


def group_pages(pages_included: list[int], part_headers: dict[int, int], forced_beyond: set[int]) -> list[tuple[str, list[int]]]:
    """포함 페이지를 (라벨 동일 + 페이지 연속) 기준으로 묶는다."""
    groups: list[tuple[str, list[int]]] = []
    cur_pages: list[int] = []
    cur_label: str | None = None
    for p in pages_included:
        label = section_label(p, part_headers, p in forced_beyond)
        if cur_pages and (label != cur_label or p != cur_pages[-1] + 1):
            groups.append((cur_label, cur_pages))
            cur_pages = []
        cur_pages.append(p)
        cur_label = label
    if cur_pages:
        groups.append((cur_label, cur_pages))
    return groups


def build_run_chunks(source_file, isin, fund_name, label, page_nums, page_texts, axis_all, counter, out_chunks):
    combined = "\n".join(page_texts[p - 1] for p in page_nums)
    if len(combined.strip()) < MIN_CHARS:
        return
    limit = MAX_CHARS - OVERLAP
    blocks = build_blocks(combined, [], limit=limit)
    packs = pack_blocks(blocks, limit=limit)
    texts = add_overlap([group_to_text(p) for p in packs])
    has_axis = bool(set(page_nums) & axis_all)
    for t in texts:
        counter[0] += 1
        flags = ["split"] if len(packs) > 1 else []
        out_chunks.append(make_chunk(
            source_file, isin, fund_name, counter[0], label, t,
            page_nums[0], has_axis, flags,
        ))


# --------------------------------------------------------- 문서 처리 ----

def process_document(isin: str, pj: dict | None, counter: list[int]) -> tuple[list[dict], dict]:
    source_file = f"R2_{isin}.pdf"
    pdf_path = PROSPECTUS_DIR / isin / source_file
    doc = fitz.open(pdf_path)
    pages = [page.get_text() for page in doc]
    n_pages = len(pages)
    doc.close()

    fund_name = (pj or {}).get("fund_name")
    part_headers = detect_part_headers(pages)
    axis_pages = find_5axis_pages(pages)
    axis_all = set(axis_pages["risk_grade"]) | set(axis_pages["fees"]) | set(axis_pages["returns"])

    if 3 in part_headers:
        boundary = max(0, part_headers[3] - 1)
        method = "anchor"
    else:
        boundary = max(1, round(n_pages * FRONT_MATTER_FALLBACK_RATIO))
        method = "fallback_40pct"

    forced_beyond = {p for p in axis_all if p > boundary}
    included = sorted(set(range(1, boundary + 1)) | forced_beyond)
    excluded = sorted(set(range(1, n_pages + 1)) - set(included))

    out_chunks: list[dict] = []

    if pj is not None:
        summary = render_axis_summary(pj)
        counter[0] += 1
        out_chunks.append(make_chunk(
            source_file, isin, fund_name, counter[0], "5축 구조화 요약", summary,
            axis_pages["risk_grade"][0] if axis_pages["risk_grade"] else None,
            True, [],
        ))

    for label, page_nums in group_pages(included, part_headers, forced_beyond):
        build_run_chunks(source_file, isin, fund_name, label, page_nums, pages, axis_all, counter, out_chunks)

    loose_hits_excluded = sum(
        1 for p in excluded if any(kw in _norm(pages[p - 1]) for kw in LOOSE_5AXIS_KEYWORDS)
    )

    doc_stat = {
        "isin": isin,
        "n_pages": n_pages,
        "included_pages": len(included),
        "ratio": len(included) / n_pages if n_pages else 0.0,
        "method": method,
        "boundary": boundary,
        "forced_beyond_count": len(forced_beyond),
        "forced_beyond_pages": sorted(forced_beyond),
        "excluded_pages": excluded,
        "loose_hits_excluded": loose_hits_excluded,
        "axis_all_in_excluded": sorted(axis_all & set(excluded)),  # 있으면 버그 신호 (기대: 항상 빈 리스트)
    }
    return out_chunks, doc_stat


# --------------------------------------------------------- 리포트 ----

def build_report(all_chunks: list[dict], doc_stats: list[dict]) -> str:
    lines = ["# 투자설명서 부분 인덱싱 청크 리포트", ""]
    lines.append(f"- 총 문서 수: {len(doc_stats)}")
    lines.append(f"- 총 청크 수: {len(all_chunks)}")
    anchor_n = sum(1 for d in doc_stats if d["method"] == "anchor")
    fallback_n = len(doc_stats) - anchor_n
    lines.append(f"- 제3부 경계 탐지: 성공(anchor) {anchor_n}건 / 폴백(앞 {int(FRONT_MATTER_FALLBACK_RATIO*100)}%) {fallback_n}건")
    forced_docs = [d for d in doc_stats if d["forced_beyond_count"] > 0]
    lines.append(f"- 5축 강제포함(경계 밖) 발생 문서: {len(forced_docs)}건, 총 {sum(d['forced_beyond_count'] for d in forced_docs)}페이지")
    avg_ratio = sum(d["ratio"] for d in doc_stats) / len(doc_stats)
    lines.append(f"- 문서당 평균 인덱싱 비율: {avg_ratio:.1%}")
    bug_hits = [d for d in doc_stats if d["axis_all_in_excluded"]]
    lines.append(f"- 제외 구간에 5축 앵커가 남은 문서(버그 신호, 기대값 0): {len(bug_hits)}건")
    lines.append("")

    lines.append("## 문서별 인덱싱 페이지 범위 (전체)")
    lines.append("")
    lines.append("| ISIN | 총 페이지 | 포함 페이지 | 비율 | 경계 탐지 | 강제포함(경계 밖) |")
    lines.append("|---|---:|---:|---:|---|---:|")
    for d in doc_stats:
        lines.append(
            f"| {d['isin']} | {d['n_pages']} | {d['included_pages']} | {d['ratio']:.1%} | "
            f"{d['method']} | {d['forced_beyond_count']} |"
        )
    lines.append("")

    lines.append("## 제외 구간 표본 확인 (5건)")
    lines.append("")
    lines.append("느슨한 키워드(위험등급/총보수/수익률/클래스)가 제외 페이지에 남아있는지 확인.")
    lines.append("0건이면 5축 관련 내용이 제외 구간으로 새지 않았다는 뜻(정밀 앵커는 이미 강제포함 처리됨).")
    lines.append("")
    sample = doc_stats[:5]
    for d in sample:
        lines.append(
            f"- {d['isin']}: 제외 {len(d['excluded_pages'])}페이지 중 느슨한 키워드 매칭 {d['loose_hits_excluded']}페이지, "
            f"정밀 5축 앵커 잔존 {len(d['axis_all_in_excluded'])}페이지"
        )
    lines.append("")

    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- self-check ----

def _selfcheck():
    pages = [
        "제1부 모집또는매출에관한사항\n내용1",
        "II. 요약\n최근 1년 최근 3년 설정일 이후\n1등급으로 분류하였습니다.",
        "제2부 발행인에관한사항\n내용2",
        "제3부 집합투자기구에관한사항\n약관 내용...",
        "약관 계속",
    ]
    headers = detect_part_headers(pages)
    assert headers.get(1) == 1 and headers.get(2) == 3 and headers.get(3) == 4, headers

    axis = find_5axis_pages(pages)
    assert 2 in axis["risk_grade"], axis
    assert 2 in axis["returns"], axis

    toc_page = "제1부...1페이지 제2부...5페이지 제3부...9페이지 제4부...20페이지 제5부...30페이지"
    headers2 = detect_part_headers([toc_page] + pages)
    # 목차 페이지(여러 라벨 동시 등장)는 후보에서 배제되어야 함
    assert headers2.get(1) == 2, headers2

    print("selfcheck OK")


def main():
    _selfcheck()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    isins = sorted(p.name for p in PROSPECTUS_DIR.iterdir() if p.is_dir())
    all_chunks: list[dict] = []
    doc_stats: list[dict] = []
    counter = [0]

    for isin in isins:
        pj_path = PARSED_PRODUCT_DIR / f"{isin}.json"
        pj = json.loads(pj_path.read_text(encoding="utf-8")) if pj_path.exists() else None
        chunks, stat = process_document(isin, pj, counter)
        all_chunks.extend(chunks)
        doc_stats.append(stat)

    with CHUNKS_PATH.open("w", encoding="utf-8") as f:
        for c in all_chunks:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")

    report = build_report(all_chunks, doc_stats)
    REPORT_PATH.write_text(report, encoding="utf-8")

    print(f"청크 생성 완료: {len(all_chunks)}개 -> {CHUNKS_PATH}")
    print(f"리포트 저장: {REPORT_PATH}")
    anchor_n = sum(1 for d in doc_stats if d["method"] == "anchor")
    print(f"경계 탐지: anchor {anchor_n}건 / fallback {len(doc_stats) - anchor_n}건")


if __name__ == "__main__":
    main()
