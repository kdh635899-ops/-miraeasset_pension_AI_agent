"""안내문서(data/docs/) 58개 파싱 — 인덱싱 없이 검증 가능한 JSON으로만 저장.

- docx 18개: python-docx. Heading 스타일이 0개이므로(실사 확인)
  run.bold == True 문단을 섹션 경계로 삼는다.
- pdf 37개: PyMuPDF. 페이지별 텍스트/글자수 기록, 스캔 이미지 판정만 하고 OCR은 하지 않는다.
- xlsx 2 + pptx 1: openpyxl / python-pptx로 시트/슬라이드 단위 추출.

실행: 프로젝트 루트에서 `python src/ingest/parse_docs.py`
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

import fitz  # PyMuPDF
import openpyxl
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from pptx import Presentation

ROOT = Path(__file__).resolve().parent.parent.parent
DOCS_DIR = ROOT / "data" / "docs"
OUT_DIR = ROOT / "data" / "parsed"

EMPTY_PAGE_CHARS = 20       # 이 미만이면 빈 페이지로 간주 (섹션 생성 제외)
SCANNED_AVG_CHARS = 100     # 문서 평균 페이지당 글자수가 이 미만이면 스캔 이미지 판정
LOW_DENSITY_AVG_CHARS = 300  # 이 미만이면 부분 이미지 의심
OVERSIZED_CHARS = 10_000    # 이 이상이면 이상치(대형 문서)로 플래그


# ---------------------------------------------------------------- docx ----

def _iter_block_items(document: Document):
    """문서 본문을 등장 순서대로 순회 (문단/표 구분 없이).

    python-docx가 document.paragraphs / document.tables를 따로 주기 때문에
    표를 올바른 섹션에 귀속시키려면 body XML을 직접 순회해야 한다.
    """
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield DocxParagraph(child, document)
        elif child.tag == qn("w:tbl"):
            yield DocxTable(child, document)


def _is_bold_heading(para: DocxParagraph) -> bool:
    text_runs = [r for r in para.runs if r.text.strip()]
    if not text_runs:
        return False
    return all(r.bold for r in text_runs)


def _table_to_rows(table: DocxTable) -> dict:
    return {"rows": [[cell.text.strip() for cell in row.cells] for row in table.rows]}


def parse_docx(path: Path) -> dict:
    document = Document(path)

    sections: list[dict] = []
    heading: str | None = None
    text_lines: list[str] = []
    tables: list[dict] = []
    total_chars = 0

    def flush():
        nonlocal heading, text_lines, tables
        text = "\n".join(text_lines).strip()
        if heading is not None or text or tables:
            sections.append({
                "section_id": f"{path.name}#s{len(sections) + 1}",
                "heading": heading,
                "text": text,
                "char_count": len(text),
                "tables": tables,
            })
        heading, text_lines, tables = None, [], []

    for block in _iter_block_items(document):
        if isinstance(block, DocxTable):
            tables.append(_table_to_rows(block))
            continue

        para_text = block.text.strip()
        total_chars += len(block.text)
        if not para_text:
            continue

        if _is_bold_heading(block):
            flush()
            heading = para_text
        else:
            text_lines.append(para_text)

    flush()

    flags = []
    if total_chars >= OVERSIZED_CHARS:
        flags.append("oversized")

    return {
        "source_file": path.name,
        "doc_type": "docx",
        "total_chars": total_chars,
        "sections": sections,
        "flags": flags,
    }


# ----------------------------------------------------------------- pdf ----

def parse_pdf(path: Path) -> dict:
    doc = fitz.open(path)
    pages_meta = []
    sections = []
    total_chars = 0

    for i, page in enumerate(doc, start=1):
        text = page.get_text()
        char_count = len(text.strip())
        total_chars += char_count
        pages_meta.append({"page": i, "char_count": char_count})
        if char_count < EMPTY_PAGE_CHARS:
            continue  # 빈 페이지 → 섹션(청크) 생성 제외
        sections.append({
            "section_id": f"{path.name}#p{i}",
            "heading": None,
            "text": text.strip(),
            "char_count": char_count,
            "tables": [],
        })
    doc.close()

    avg_per_page = total_chars / len(pages_meta) if pages_meta else 0
    flags = []
    if avg_per_page < SCANNED_AVG_CHARS:
        flags.append("scanned")
    elif avg_per_page < LOW_DENSITY_AVG_CHARS:
        flags.append("low_density")

    return {
        "source_file": path.name,
        "doc_type": "pdf",
        "total_chars": total_chars,
        "pages": pages_meta,
        "sections": sections,
        "flags": flags,
    }


# ---------------------------------------------------------------- xlsx ----

def parse_xlsx(path: Path) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    sections = []
    total_chars = 0

    for sheet in wb.worksheets:
        rows = []
        for row in sheet.iter_rows():
            values = ["" if c.value is None else str(c.value) for c in row]
            if any(v.strip() for v in values):
                rows.append(values)
        text = "\n".join(",".join(r) for r in rows)
        total_chars += len(text)
        sections.append({
            "section_id": f"{path.name}#{sheet.title}",
            "heading": sheet.title,
            "text": "",
            "char_count": len(text),
            "tables": [{"rows": rows}] if rows else [],
        })

    return {
        "source_file": path.name,
        "doc_type": "xlsx",
        "total_chars": total_chars,
        "sections": sections,
        "flags": [],
    }


# ---------------------------------------------------------------- pptx ----

def parse_pptx(path: Path) -> dict:
    prs = Presentation(path)
    sections = []
    total_chars = 0

    for i, slide in enumerate(prs.slides, start=1):
        texts = []
        tables = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                t = shape.text_frame.text.strip()
                if t:
                    texts.append(t)
            if shape.has_table:
                tbl = shape.table
                tables.append({"rows": [[c.text.strip() for c in row.cells] for row in tbl.rows]})
        text = "\n".join(texts)
        total_chars += len(text)
        sections.append({
            "section_id": f"{path.name}#slide{i}",
            "heading": None,
            "text": text,
            "char_count": len(text),
            "tables": tables,
        })

    return {
        "source_file": path.name,
        "doc_type": "pptx",
        "total_chars": total_chars,
        "sections": sections,
        "flags": [],
    }


# --------------------------------------------------------------- main -----

PARSERS = {".docx": parse_docx, ".pdf": parse_pdf, ".xlsx": parse_xlsx, ".pptx": parse_pptx}


def parse_all() -> list[dict]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    for path in sorted(DOCS_DIR.iterdir()):
        parser = PARSERS.get(path.suffix.lower())
        if parser is None:
            continue
        try:
            result = parser(path)
        except Exception as exc:  # noqa: BLE001 — 파싱 실패도 리포트에 남겨야 함
            result = {
                "source_file": path.name,
                "doc_type": path.suffix.lstrip("."),
                "total_chars": 0,
                "sections": [],
                "flags": ["parse_error"],
                "error": str(exc),
            }
        out_path = OUT_DIR / f"{path.name}.json"
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        results.append(result)
    return results


def build_report(results: list[dict]) -> str:
    lines = ["# 안내문서 파싱 검증 리포트", ""]

    lines.append("## 문서별 요약")
    lines.append("")
    lines.append("| 파일 | 타입 | 총 글자수 | 섹션 수 | 표 개수 | 플래그 |")
    lines.append("|---|---|---:|---:|---:|---|")
    for r in results:
        table_count = sum(len(s.get("tables", [])) for s in r["sections"])
        lines.append(
            f"| {r['source_file']} | {r['doc_type']} | {r['total_chars']} | "
            f"{len(r['sections'])} | {table_count} | {', '.join(r['flags']) or '-'} |"
        )

    all_section_lens = [s["char_count"] for r in results for s in r["sections"] if s["char_count"] > 0]
    lines.append("")
    lines.append("## 섹션 글자수 분포")
    lines.append("")
    if all_section_lens:
        lines.append(f"- 최소: {min(all_section_lens)}")
        lines.append(f"- 최대: {max(all_section_lens)}")
        lines.append(f"- 평균: {statistics.mean(all_section_lens):.1f}")
        lines.append(f"- 중앙값: {statistics.median(all_section_lens):.1f}")
        lines.append(f"- 표본 수: {len(all_section_lens)}")

    single = [r["source_file"] for r in results if r["doc_type"] == "docx" and len(r["sections"]) <= 1]
    lines.append("")
    lines.append("## 섹션 1개뿐인 docx 문서 (볼드 판정 실패 의심)")
    lines.append("")
    lines.append(", ".join(single) if single else "없음")

    docx_section_counts = [(r["source_file"], len(r["sections"])) for r in results if r["doc_type"] == "docx"]
    if docx_section_counts:
        avg_sections = statistics.mean(c for _, c in docx_section_counts)
        over = [f"{f}({c})" for f, c in docx_section_counts if c > avg_sections * 3]
        lines.append("")
        lines.append(f"## 섹션 과다 docx 문서 (평균 {avg_sections:.1f}개의 3배 초과 — 과분할 의심)")
        lines.append("")
        lines.append(", ".join(over) if over else "없음")

    lines.append("")
    lines.append("## 빈 섹션 / 빈 페이지 처리")
    lines.append("")
    for r in results:
        if r["doc_type"] != "pdf":
            continue
        pages = r.get("pages", [])
        empty = [p["page"] for p in pages if p["char_count"] < EMPTY_PAGE_CHARS]
        if empty:
            lines.append(f"- {r['source_file']}: 전체 {len(pages)}p 중 빈 페이지 {len(empty)}개 → {empty} (섹션 생성 제외)")

    lines.append("")
    lines.append("## 파싱 실패 / 이상 문서")
    lines.append("")
    failed = [r["source_file"] for r in results if "parse_error" in r["flags"]]
    scanned = [r["source_file"] for r in results if "scanned" in r["flags"]]
    low_density = [r["source_file"] for r in results if "low_density" in r["flags"]]
    lines.append(f"- 파싱 에러: {', '.join(failed) or '없음'}")
    lines.append(f"- 스캔 이미지 판정: {', '.join(scanned) or '없음'}")
    lines.append(f"- 저밀도(부분 이미지 의심): {', '.join(low_density) or '없음'}")

    return "\n".join(lines) + "\n"


def print_samples(results: list[dict]) -> None:
    by_name = {r["source_file"]: r for r in results}

    def heading_list(name: str) -> list[str]:
        r = by_name[name]
        return [s["heading"] or "(제목없음)" for s in r["sections"]]

    print("\n=== 샘플 1: doc20.docx 섹션 제목 ===")
    for h in heading_list("doc20.docx"):
        print(f"  - {h}")

    print("\n=== 샘플 2: doc52.docx 섹션 제목 ===")
    for h in heading_list("doc52.docx"):
        print(f"  - {h}")

    print("\n=== 샘플 3: doc55.docx 섹션 제목 전체 ===")
    for h in heading_list("doc55.docx"):
        print(f"  - {h}")

    print("\n=== 샘플 4: 표가 포함된 섹션 (doc20.docx) ===")
    for s in by_name["doc20.docx"]["sections"]:
        if s["tables"]:
            print(f"  section_id={s['section_id']} heading={s['heading']}")
            for row in s["tables"][0]["rows"][:5]:
                print(f"    {row}")
            break

    print("\n=== 샘플 5: 스캔 판정 문서 추출 텍스트 (doc37.pdf, 있는 그대로) ===")
    r37 = by_name.get("doc37.pdf")
    if r37:
        print(f"  total_chars={r37['total_chars']}, flags={r37['flags']}")
        for p in r37["pages"]:
            print(f"    page {p['page']}: {p['char_count']}자")


def main():
    results = parse_all()
    report = build_report(results)
    (OUT_DIR / "_report.md").write_text(report, encoding="utf-8")
    print(f"파싱 완료: {len(results)}개 문서 → {OUT_DIR}")
    print_samples(results)


if __name__ == "__main__":
    main()
