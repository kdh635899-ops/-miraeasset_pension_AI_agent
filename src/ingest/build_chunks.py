"""안내문서 파싱 결과(data/parsed/*.json)를 검색용 청크(data/chunks/chunks.jsonl)로 정규화한다.

- 300자 미만 섹션: 인접 섹션과 병합(병합 후 1000자 초과 시 병합 안 함)
- 1000자 초과 섹션: 줄바꿈 경계로 분할, 앞뒤 100자 오버랩
- 표는 마크다운 테이블로 변환(평문 flatten 금지). 표 자체가 1000자를 넘으면
  헤더를 반복하며 행 단위로 쪼갠다 (열 밀림 없이 원본 행 구조를 그대로 유지)
- 임베딩/인덱싱은 여기서 하지 않는다

실행: 프로젝트 루트에서 `python src/ingest/build_chunks.py`
"""
from __future__ import annotations

import json
import random
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

ROOT = Path(__file__).resolve().parent.parent.parent
PARSED_DIR = ROOT / "data" / "parsed"
OUT_DIR = ROOT / "data" / "chunks"
CHUNKS_PATH = OUT_DIR / "chunks.jsonl"
REPORT_PATH = OUT_DIR / "_chunk_report.md"

MIN_CHARS = 20      # 미만이면 청크 생성 안 함 (빈 섹션)
MERGE_BELOW = 300   # 미만이면 인접 섹션과 병합 시도
MAX_CHARS = 1000    # 초과하면 분할
OVERLAP = 100       # 분할 시 앞뒤 오버랩 글자 수

EXCLUDED_FLAGS = {"scanned"}  # 이 플래그가 붙은 문서는 청크 생성 대상에서 제외


# ------------------------------------------------------------- 표 렌더링 ----

def render_table(rows: list[list[str]]) -> str:
    """표를 마크다운 테이블 문자열로 변환한다 (열 밀림 방지를 위해 원본 행 순서 그대로)."""
    if not rows:
        return ""
    width = max(len(r) for r in rows)

    def cell(v: str) -> str:
        return str(v).replace("\n", "<br>").replace("|", "\\|").strip()

    padded = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(cell(c) for c in padded[0]) + " |"]
    lines.append("| " + " | ".join(["---"] * width) + " |")
    for r in padded[1:]:
        lines.append("| " + " | ".join(cell(c) for c in r) + " |")
    return "\n".join(lines)


def split_table_rows(rows: list[list[str]], limit: int = MAX_CHARS) -> list[list[list[str]]]:
    """표 마크다운이 limit자를 넘으면 헤더를 반복하며 행 단위로 쪼갠다."""
    if len(rows) <= 1:
        return [rows]
    header, data = rows[0], rows[1:]
    groups: list[list[list[str]]] = []
    cur = [header]
    for row in data:
        trial = cur + [row]
        if len(cur) > 1 and len(render_table(trial)) > limit:
            groups.append(cur)
            cur = [header, row]
        else:
            cur = trial
    groups.append(cur)
    return groups


# --------------------------------------------------------------- 블록 처리 ----
# 블록 = (kind, content, raw_table) 튜플. kind는 "text" 또는 "table".

def build_blocks(text: str, tables: list[dict], limit: int = MAX_CHARS) -> list[tuple[str, str, dict | None]]:
    blocks: list[tuple[str, str, dict | None]] = []
    for line in text.split("\n"):
        line = line.strip()
        if line:
            blocks.append(("text", line, None))
    for table in tables:
        rows = table["rows"]
        md = render_table(rows)
        if len(md) <= limit:
            blocks.append(("table", md, {"rows": rows}))
        else:
            for group in split_table_rows(rows, limit=limit):
                blocks.append(("table", render_table(group), {"rows": group}))
    return blocks


def group_to_text(group: list[tuple[str, str, dict | None]]) -> str:
    return "\n\n".join(content for _, content, _ in group)


def group_tables(group: list[tuple[str, str, dict | None]]) -> list[dict]:
    return [raw for kind, _, raw in group if kind == "table" and raw]


def pack_blocks(blocks, limit: int = MAX_CHARS) -> list[list[tuple[str, str, dict | None]]]:
    """블록을 순서대로 그리디하게 묶어 limit자 이하 조각으로 만든다 (표/줄 블록은 쪼개지 않음)."""
    groups: list[list] = []
    cur: list = []
    for b in blocks:
        trial = cur + [b]
        if cur and len(group_to_text(trial)) > limit:
            groups.append(cur)
            cur = [b]
        else:
            cur = trial
    if cur:
        groups.append(cur)
    return groups


def add_overlap(texts: list[str]) -> list[str]:
    """분할된 조각 사이에 앞뒤 100자를 덧붙인다."""
    out = []
    for i, t in enumerate(texts):
        pieces = []
        if i > 0:
            pieces.append(texts[i - 1][-OVERLAP:])
        pieces.append(t)
        if i < len(texts) - 1:
            pieces.append(texts[i + 1][:OVERLAP])
        out.append("\n".join(pieces))
    return out


# ------------------------------------------------------------------ 유틸 ----

def section_page(section_id: str, doc_type: str) -> int | None:
    if doc_type != "pdf":
        return None
    m = re.search(r"#p(\d+)$", section_id)
    return int(m.group(1)) if m else None


def make_chunk(source_file, doc_type, idx, heading, text, tables_raw, page, doc_flags, extra_flags) -> dict:
    flags = list(extra_flags)
    for f in doc_flags:
        if f not in EXCLUDED_FLAGS and f not in flags:
            flags.append(f)
    return {
        "chunk_id": f"{source_file}#c{idx}",
        "source_file": source_file,
        "doc_type": doc_type,
        "index_name": "guide",
        "heading": heading,
        "text": text,
        "char_count": len(text),
        "has_table": bool(tables_raw),
        "tables": tables_raw,
        "page": page,
        "flags": flags,
    }


# --------------------------------------------------------------- 문서 처리 ----

def process_document(data: dict, stats: dict) -> list[dict]:
    source_file = data["source_file"]
    doc_type = data["doc_type"]
    doc_flags = data.get("flags", [])

    # Phase A: 섹션별 본문+표 결합, 20자 미만 제거
    segs = []
    for sec in data["sections"]:
        text = sec["text"].strip()
        tables = sec.get("tables", [])
        table_md = [render_table(t["rows"]) for t in tables]
        full = "\n\n".join(p for p in [text] + table_md if p)
        if len(full) < MIN_CHARS:
            stats["dropped_empty"].append(sec["section_id"])
            continue
        segs.append({
            "section_id": sec["section_id"],
            "heading": sec.get("heading"),
            "text": text,
            "tables": tables,
            "full": full,
            "char_count": len(full),
            "page": section_page(sec["section_id"], doc_type),
        })

    # Phase A: 300자 미만 섹션을 인접 섹션과 병합 (1000자 넘으면 병합 안 함)
    groups: list[list[dict]] = []
    buf: list[dict] = []
    buf_len = 0

    def flush():
        nonlocal buf, buf_len
        if buf:
            groups.append(buf)
        buf, buf_len = [], 0

    for seg in segs:
        if seg["char_count"] > MAX_CHARS:
            flush()
            groups.append([seg])  # 단독 그룹 → Phase B에서 분할
            continue
        if not buf:
            buf, buf_len = [seg], seg["char_count"]
            continue
        combined_len = buf_len + 2 + seg["char_count"]
        if (buf_len < MERGE_BELOW or seg["char_count"] < MERGE_BELOW) and combined_len <= MAX_CHARS:
            buf.append(seg)
            buf_len = combined_len
        else:
            flush()
            buf, buf_len = [seg], seg["char_count"]
    flush()

    # Phase B: 그룹 → 최종 청크 (1000자 초과 단독 그룹은 분할)
    chunks = []
    counter = 0
    for group in groups:
        if len(group) == 1 and group[0]["char_count"] > MAX_CHARS:
            seg = group[0]
            # 분할 후 앞뒤 100자 오버랩을 더할 것이므로, 오버랩 반영 후에도 1000자에
            # 최대한 맞도록 표 쪼개기·블록 패킹 목표치를 모두 100자 낮춰둔다 (MAX_CHARS - OVERLAP)
            split_limit = MAX_CHARS - OVERLAP
            blocks = build_blocks(seg["text"], seg["tables"], limit=split_limit)
            packs = pack_blocks(blocks, limit=split_limit)
            texts = add_overlap([group_to_text(p) for p in packs])
            if len(packs) > 1:
                stats["split_sections"] += 1
            for i, (p, t) in enumerate(zip(packs, texts)):
                counter += 1
                extra = []
                if len(packs) > 1:
                    extra.append("split")
                elif len(t) > MAX_CHARS:
                    extra.append("oversized")
                heading = seg["heading"]
                if len(packs) > 1 and i > 0 and heading:
                    heading = f"{heading} (계속)"
                chunks.append(make_chunk(
                    source_file, doc_type, counter, heading, t,
                    group_tables(p), seg["page"], doc_flags, extra,
                ))
        else:
            counter += 1
            headings = [s["heading"] for s in group if s["heading"]]
            heading = " / ".join(dict.fromkeys(headings)) if headings else None
            text = "\n\n".join(s["full"] for s in group)
            tables_raw = [t for s in group for t in s["tables"]]
            extra = ["merged"] if len(group) > 1 else []
            chunks.append(make_chunk(
                source_file, doc_type, counter, heading, text,
                tables_raw, group[0]["page"], doc_flags, extra,
            ))
    return chunks


# -------------------------------------------------------------------- 검증 ----

def reason_for_small(chunk: dict) -> str:
    if "split" in chunk["flags"] or "oversized" in chunk["flags"]:
        return "표/텍스트 분할 후 남은 마지막 조각 (더 병합할 인접 섹션 없음)"
    return "인접 섹션과 병합 시 1000자를 초과하여 단독 청크로 남음"


def reason_for_big(chunk: dict) -> str:
    if "split" in chunk["flags"]:
        return "분할 후 앞뒤 100자 오버랩을 더해 1000자를 근소 초과"
    if chunk["has_table"]:
        return "표의 헤더+단일 행 자체가 1000자를 초과하여 더 쪼갤 수 없음 (행 단위 유지)"
    return "줄바꿈 없는 단일 블록이 1000자를 초과하여 더 쪼갤 수 없음"


def build_report(chunks: list[dict], stats: dict) -> str:
    lines = ["# 청크 정규화 검증 리포트", ""]

    lines.append(f"- 총 청크 수: {len(chunks)}")
    lines.append(f"- 스캔 문서 제외: {', '.join(stats['excluded']) or '없음'}")
    lines.append(f"- 빈 섹션(20자 미만) 제거: {len(stats['dropped_empty'])}건")
    lines.append(f"- 병합이 발생한 청크 수: {sum(1 for c in chunks if 'merged' in c['flags'])}")
    lines.append(f"- 분할이 발생한 원본 섹션 수: {stats['split_sections']} (결과 청크 {sum(1 for c in chunks if 'split' in c['flags'])}개)")
    lines.append(f"- 표 포함 청크 수: {sum(1 for c in chunks if c['has_table'])}")
    lines.append("")

    char_counts = [c["char_count"] for c in chunks]
    lines.append("## 청크 글자수 분포")
    lines.append("")
    lines.append(f"- 최소: {min(char_counts)}")
    lines.append(f"- 최대: {max(char_counts)}")
    lines.append(f"- 평균: {statistics.mean(char_counts):.1f}")
    lines.append(f"- 중앙값: {statistics.median(char_counts):.1f}")
    lines.append(f"- 표준편차: {statistics.pstdev(char_counts):.1f}")
    lines.append("")

    lines.append("## 문서별 청크 수 (상위 10개)")
    lines.append("")
    counts = Counter(c["source_file"] for c in chunks)
    for name, cnt in counts.most_common(10):
        lines.append(f"- {name}: {cnt}개")
    lines.append("")

    small = [c for c in chunks if c["char_count"] < MERGE_BELOW]
    lines.append(f"## 300자 미만으로 남은 청크 ({len(small)}개)")
    lines.append("")
    if small:
        for c in small:
            lines.append(f"- {c['chunk_id']} ({c['char_count']}자): {reason_for_small(c)}")
    else:
        lines.append("없음")
    lines.append("")

    big = [c for c in chunks if c["char_count"] > MAX_CHARS]
    lines.append(f"## 1000자 초과로 남은 청크 ({len(big)}개)")
    lines.append("")
    if big:
        for c in big:
            lines.append(f"- {c['chunk_id']} ({c['char_count']}자): {reason_for_big(c)}")
    else:
        lines.append("없음")
    lines.append("")

    return "\n".join(lines) + "\n"


def print_samples(chunks: list[dict]) -> None:
    def show(label: str, c: dict):
        print(f"\n=== {label}: {c['chunk_id']} ({c['char_count']}자, flags={c['flags']}) ===")
        print(f"heading: {c['heading']}")
        print(c["text"])
        if c["tables"]:
            print(f"  [tables: {len(c['tables'])}개, 첫 표 {len(c['tables'][0]['rows'])}행]")

    random.seed(0)
    print("\n########## 육안 검증용 샘플 ##########")
    for i, c in enumerate(random.sample(chunks, min(3, len(chunks)))):
        show(f"무작위 청크 {i + 1}", c)

    table_chunk = next((c for c in chunks if c["has_table"]), None)
    if table_chunk:
        show("표 포함 청크", table_chunk)

    merged_chunk = next((c for c in chunks if "merged" in c["flags"]), None)
    if merged_chunk:
        show("병합된 청크", merged_chunk)

    # 분할된 청크 앞뒤 2개 (오버랩 확인용)
    for i in range(len(chunks) - 1):
        if "split" in chunks[i]["flags"] and "split" in chunks[i + 1]["flags"] \
                and chunks[i]["source_file"] == chunks[i + 1]["source_file"]:
            show("분할 청크 (앞)", chunks[i])
            show("분할 청크 (뒤)", chunks[i + 1])
            break


# ------------------------------------------------------------------- self-check ----

def _selfcheck():
    md = render_table([["a", "b"], ["1", "2|3"], ["x\ny", "z"]])
    assert md.count("\n") == 3 and "\\|" in md and "<br>" in md

    long_rows = [["h1", "h2"]] + [[f"r{i}", "x" * 50] for i in range(30)]
    groups = split_table_rows(long_rows, limit=200)
    assert all(len(render_table(g)) <= 200 or len(g) == 2 for g in groups)
    assert all(g[0] == long_rows[0] for g in groups)  # 헤더가 매 그룹에 반복

    packs = pack_blocks([("text", "x" * 400, None), ("text", "y" * 400, None), ("text", "z" * 400, None)], limit=1000)
    assert len(packs) == 2  # 400+400=802<=1000, +400 세번째는 넘어가서 새 그룹

    texts = add_overlap(["A" * 900, "B" * 900])
    assert texts[0].endswith("B" * 100) and texts[1].startswith("A" * 100)

    print("selfcheck OK")


def main():
    _selfcheck()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stats = {"excluded": [], "dropped_empty": [], "split_sections": 0}
    all_chunks = []

    for path in sorted(PARSED_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if EXCLUDED_FLAGS & set(data.get("flags", [])):
            stats["excluded"].append(data["source_file"])
            continue
        all_chunks.extend(process_document(data, stats))

    with CHUNKS_PATH.open("w", encoding="utf-8") as f:
        for c in all_chunks:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")

    report = build_report(all_chunks, stats)
    REPORT_PATH.write_text(report, encoding="utf-8")

    print(f"청크 생성 완료: {len(all_chunks)}개 → {CHUNKS_PATH}")
    print(f"리포트 저장: {REPORT_PATH}")
    print_samples(all_chunks)


if __name__ == "__main__":
    main()
