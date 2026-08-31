"""tests/testset.jsonl 전체를 파이프라인에 통과시켜 tests/results/{timestamp}.jsonl에 저장.

문항별 가드레일 통과 여부를 scripts/test_pipeline.py와 동일한 순서로 재현한다
(가드레일 → run_pipeline). 429/5xx 재시도는 clova/client.py의 post_with_retry()가
이미 처리하므로, 여기서는 문항 간 최소 스로틀(sleep)만 추가한다.

재개(resume): 같은 --out 경로에 --resume을 주면 이미 기록된 question_id는 건너뛰고
나머지만 이어서 실행한다(결과 파일은 append, 중간에 끊겨도 다시 실행하면 이어짐).

실행: python scripts/run_testset.py [--out tests/results/foo.jsonl] [--resume] [--sleep 2.0]
"""
import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402
from verify import SAFE_FALLBACK, guard_input  # noqa: E402
from verify.tag_normalize import cited_source_files  # noqa: E402

TESTSET_PATH = ROOT / "tests" / "testset.jsonl"
RESULTS_DIR = ROOT / "tests" / "results"
DEFAULT_SLEEP = 2.0  # 초 — 429 대비 최소 스로틀(client.py의 지수 백오프 재시도를 보완)


def load_testset() -> list[dict]:
    with open(TESTSET_PATH, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_done_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    done = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                done.add(json.loads(line)["question_id"])
    return done


def run_one(item: dict, guide_resources, product_resources) -> dict:
    question_id, question = item["id"], item["question"]

    blocked = guard_input(question)
    if blocked is not None:
        return {
            "question_id": question_id,
            "question": question,
            "stage": "guardrail_blocked",
            "answer": blocked,
            "retrieved_context": "",
            "think_trace_steps": [],
            "thinking_content": None,
            "cited_source_files": [],
            "verify_summary": None,
            "arithmetic_annotations": [],
            "tag_recovery_log": [],
            "retry_note": None,
            "failure_reason": None,
            "rounds_used": 0,
            "token_usage": {},
            "cost_krw": {"total": 0.0},
            "is_safe_fallback": True,
        }

    result = run_pipeline(question, guide_resources, product_resources)
    return {
        "question_id": question_id,
        "question": question,
        "stage": "pipeline",
        "answer": result.answer,
        "retrieved_context": "\n\n".join(f"[{d['id']}]\n{d['doc']}" for d in result.cited_documents),
        "think_trace_steps": [asdict(s) for s in result.retrieval_steps],
        "thinking_content": result.thinking_content,
        "cited_source_files": sorted(cited_source_files(result.cited_documents)),
        "verify_summary": result.verify_summary,
        "arithmetic_annotations": [asdict(a) for a in result.arithmetic_annotations],
        "tag_recovery_log": [asdict(r) for r in result.tag_recovery_log],
        "retry_note": result.retry_note,
        "failure_reason": result.failure_reason,
        "rounds_used": result.rounds_used,
        "token_usage": result.token_usage,
        "cost_krw": result.cost_krw,
        "is_safe_fallback": result.answer.strip() == SAFE_FALLBACK,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=str, default=None, help="결과 저장 경로 (기본: tests/results/{timestamp}.jsonl)")
    parser.add_argument("--resume", action="store_true", help="--out 파일에 이미 있는 question_id는 건너뛰고 이어서 실행")
    parser.add_argument("--sleep", type=float, default=DEFAULT_SLEEP)
    parser.add_argument("--limit", type=int, default=None, help="앞에서부터 N건만 실행 (calibration용)")
    parser.add_argument("--ids", type=str, default=None, help="지정한 question_id만 실행 (쉼표 구분, 소규모 targeted regression용)")
    args = parser.parse_args()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else RESULTS_DIR / f"{datetime.now():%Y%m%d_%H%M%S}.jsonl"

    done_ids = load_done_ids(out_path) if args.resume else set()
    if done_ids:
        print(f"이어서 실행: {len(done_ids)}건 이미 완료됨 → {out_path}")

    items = load_testset()
    todo = [it for it in items if it["id"] not in done_ids]
    if args.ids:
        wanted = {s.strip() for s in args.ids.split(",") if s.strip()}
        todo = [it for it in todo if it["id"] in wanted]
    if args.limit:
        todo = todo[: args.limit]
    print(f"전체 {len(items)}건 중 {len(todo)}건 실행 예정 → {out_path}")

    guide_resources = load_resources("guide")
    product_resources = try_load_product_resources()

    grand_total = 0.0
    with open(out_path, "a", encoding="utf-8") as f:
        for i, item in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {item['id']}: {item['question'][:40]}")
            try:
                record = run_one(item, guide_resources, product_resources)
            except Exception as e:  # noqa: BLE001 — 평가 중 5xx 방지 원칙과 동일하게, 1건 실패로 전체 실행을 죽이지 않는다
                record = {"question_id": item["id"], "question": item["question"], "stage": "error", "error": str(e)}
                print(f"  !! 오류: {e}")
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            grand_total += record.get("cost_krw", {}).get("total", 0.0)
            if i < len(todo):
                time.sleep(args.sleep)

    print(f"완료. 이번 실행분 비용: {grand_total:.2f}원 → {out_path}")


if __name__ == "__main__":
    main()
