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
import logging
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
# rate pacing은 docs/decisions.md #71에서 하네스(--pace)를 떠나 production transport
# (clova/client.py)로 옮겼다 — 이제 하네스와 production이 **같은 limiter**를 쓴다.
# 여기서는 상수와 selftest만 빌려 쓴다(중복 구현 없음).
from clova.client import RATE_LIMITS, RATE_WINDOW, pacer_selftest  # noqa: E402
from pipeline import run_pipeline, try_load_product_resources  # noqa: E402
from retrieve.search import load_resources  # noqa: E402
from verify import SAFE_FALLBACK, guard_input  # noqa: E402
from verify.tag_normalize import cited_source_files  # noqa: E402

# client.py의 pacing·429 로그(logger.info/warning)를 콘솔에서 보이게 한다.
# production은 main.py가 같은 설정을 이미 하고 있다.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

TESTSET_PATH = ROOT / "tests" / "testset.jsonl"
RESULTS_DIR = ROOT / "tests" / "results"
DEFAULT_SLEEP = 2.0  # 초 — 문항 간 최소 스로틀(60초 토큰 창 pacing은 client.py가 담당)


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
    parser.add_argument("--pace", action="store_true", help="(#71 이후 무의미 — pacing은 clova/client.py에 상시 내장. 하위호환용으로만 남김)")
    parser.add_argument("--retry-429", type=int, default=0, help="문항이 429로 실패하면 창이 비워질 때까지 기다렸다 재실행 (최대 N회, 무한 재시도 금지)")
    parser.add_argument("--selftest", action="store_true", help="토큰 창 limiter 자체 점검만 하고 종료 (API 호출 0회)")
    args = parser.parse_args()

    if args.selftest:
        pacer_selftest()
        return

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

    print(f"rate pacing(clova/client.py 내장): {RATE_LIMITS} (창 {RATE_WINDOW:.0f}초)")
    if args.pace:
        print("  (--pace는 #71 이후 no-op입니다 — pacing이 production 경로에 상시 켜져 있습니다)")

    guide_resources = load_resources("guide")
    product_resources = try_load_product_resources()

    grand_total = 0.0
    with open(out_path, "a", encoding="utf-8") as f:
        for i, item in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {item['id']}: {item['question'][:40]}")
            for attempt in range(args.retry_429 + 1):
                try:
                    record = run_one(item, guide_resources, product_resources)
                except Exception as e:  # noqa: BLE001 — 평가 중 5xx 방지 원칙과 동일하게, 1건 실패로 전체 실행을 죽이지 않는다
                    record = {"question_id": item["id"], "question": item["question"], "stage": "error", "error": str(e)}
                    print(f"  !! 오류: {e}")
                if not (record.get("stage") == "error" and "429" in record.get("error", "")):
                    break
                if attempt < args.retry_429:
                    # rate 창(60초)이 통째로 비워질 때까지 기다린 뒤 문항을 처음부터 다시 실행한다.
                    # 재시도 횟수는 CLI로 상한이 걸려 있어 무한 루프가 되지 않는다.
                    print(f"  429 → {RATE_WINDOW:.0f}초 대기 후 재실행 ({attempt + 1}/{args.retry_429})")
                    time.sleep(RATE_WINDOW + 5)
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            grand_total += record.get("cost_krw", {}).get("total", 0.0)
            if i < len(todo):
                time.sleep(args.sleep)

    print(f"완료. 이번 실행분 비용: {grand_total:.2f}원 → {out_path}")


if __name__ == "__main__":
    main()
