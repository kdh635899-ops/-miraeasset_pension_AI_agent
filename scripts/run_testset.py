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
from collections import deque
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

# --------------------------------------------------- 429 완화 (harness 전용) ----
# 2026-09-02 응답 헤더 실측: 엔드포인트별로 60 requests/60s + 토큰 상한이 따로 걸린다.
#   embedding 40,000 tok/60s / reranker 45,000 tok/60s / rag_reasoning 30,000 tok/60s
# 문항 1건이 이 창을 혼자 넘길 수 있다(9/1 게이트 실측: T-011 리랭커 50,370토큰/6호출
# → 45,000 상한 초과). 문항 간 sleep으로는 못 막고, client.py의 백오프(1s·2s·3회)로도
# 60초 창을 넘기지 못해 429가 그대로 실패로 남는다(docs/decisions.md #68).
#
# 그래서 **테스트 실행에서만** 호출 직전에 60초 창의 누적 토큰을 보고 필요한 만큼 잠든다.
# production의 재시도·백오프 정책(clova/client.py post_with_retry)은 건드리지 않는다 —
# 여기서 하는 일은 재시도가 아니라 애초에 창을 넘기지 않도록 하는 pacing이다.
RATE_LIMITS = {"embedding": 40_000, "reranker": 45_000, "rag_reasoning": 30_000}
RATE_WINDOW = 60.0  # 초 (x-ratelimit-reset-*가 전부 60s)
RATE_SAFETY = 0.8   # 상한의 80%만 쓴다 (추정 오차·서버측 창 정렬 차이 여유분)
RATE_MAX_REQUESTS = 48  # 60 req/60s의 80%


class _TokenPacer:
    """엔드포인트 1개의 60초 슬라이딩 창을 추적해, 다음 호출이 상한을 넘길 것 같으면
    가장 오래된 호출이 창 밖으로 빠질 때까지 잠든다.

    호출 전에는 이번 호출이 몇 토큰일지 알 수 없으므로 **지금까지 관측된 최대치**를
    보수적 추정치로 쓴다. 창이 비어 있으면(=혼자서도 상한을 넘는 호출) 더 기다려도
    소용없으므로 그대로 진행한다.
    """

    def __init__(self, stage: str, limit: int) -> None:
        self.stage = stage
        self.budget = limit * RATE_SAFETY
        self.events: deque[tuple[float, int]] = deque()  # (단조시각, 토큰수)
        self.peak = 0

    def _prune(self, now: float) -> int:
        while self.events and now - self.events[0][0] > RATE_WINDOW:
            self.events.popleft()
        return sum(tok for _, tok in self.events)

    def wait(self) -> None:
        while True:
            now = time.monotonic()
            used = self._prune(now)
            if not self.events:
                return  # 창이 비었다 — 더 기다려도 얻을 게 없다
            if used + self.peak <= self.budget and len(self.events) < RATE_MAX_REQUESTS:
                return
            sleep_for = RATE_WINDOW - (now - self.events[0][0]) + 0.5
            print(f"  [pace] {self.stage}: 60초창 {used:,}tok/{len(self.events)}req "
                  f"+ 예상 {self.peak:,}tok > 예산 {self.budget:,.0f} → {sleep_for:.0f}초 대기")
            sys.stdout.flush()
            time.sleep(sleep_for)

    def record(self, tokens: int) -> None:
        self.events.append((time.monotonic(), tokens))
        self.peak = max(self.peak, tokens)


def install_rate_pacing() -> None:
    """CLOVA 호출 지점을 pacing 래퍼로 감싼다. 각 모듈이 import 시점에 client의 함수를
    자기 전역으로 바인딩해두므로(`from clova.client import rerank as _rerank_call`),
    clova.client가 아니라 **호출하는 모듈 쪽 이름**을 교체해야 한다."""
    import generate.rag_reasoning as gen_rag
    import retrieve.rerank as ret_rerank
    import retrieve.search as ret_search

    def wrap(module, attr: str, stage: str, tokens_of) -> None:
        pacer = _TokenPacer(stage, RATE_LIMITS[stage])
        original = getattr(module, attr)

        def paced(*args, **kwargs):
            pacer.wait()
            result = original(*args, **kwargs)
            pacer.record(tokens_of(result))
            return result

        setattr(module, attr, paced)

    wrap(ret_rerank, "_rerank_call", "reranker", lambda r: r.total_tokens)
    wrap(gen_rag, "_rag_reasoning_call", "rag_reasoning", lambda r: r.total_tokens)
    wrap(ret_search, "embed", "embedding", lambda r: r.input_tokens)
    print(f"rate pacing 활성화: {RATE_LIMITS} (창 {RATE_WINDOW:.0f}초, 안전계수 {RATE_SAFETY})")


def _pacer_selftest() -> None:
    """_TokenPacer 자체 점검 — API 호출 0회, 실제 대기 0초.

    time.sleep과 time.monotonic을 함께 가짜로 바꾼다. sleep만 바꾸면 시계가 멈춰 있어
    창이 영원히 안 비고 wait()가 busy-loop을 돈다(실측: 60초 소모).
    """
    slept: list[float] = []
    clock = [1_000.0]
    real_sleep, real_monotonic = time.sleep, time.monotonic

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    time.sleep, time.monotonic = fake_sleep, lambda: clock[0]  # type: ignore[assignment]
    try:
        p = _TokenPacer("reranker", 45_000)  # 예산 36,000
        p.wait()
        assert not slept, "창이 비었으면 대기하지 않는다"

        p.record(10_000)  # 창 10,000 / peak 10,000 → 10,000+10,000 <= 36,000
        p.wait()
        assert not slept, "예산 안이면 대기하지 않는다"

        p.record(10_000)
        p.record(10_000)  # 창 30,000 + peak 10,000 = 40,000 > 36,000 → 대기
        p.wait()
        assert slept, "예산 초과 시 대기해야 한다"
        # 가장 오래된 호출이 창 밖으로 빠질 만큼만 잔다(창 전체를 자지 않는다).
        assert 0 < slept[0] <= RATE_WINDOW + 1, f"대기 시간이 비정상: {slept[0]}"
        # 한 번 자고 나면 창이 비워져 곧바로 통과해야 한다(busy-loop 방지).
        assert len(slept) == 1, f"대기가 {len(slept)}회 반복됨 — 창이 비워지지 않았다"

        # 혼자서도 예산을 넘는 호출은 더 기다려도 소용없으므로 창이 비면 그대로 진행한다.
        solo = _TokenPacer("rag_reasoning", 30_000)
        solo.record(99_999)
        solo.events.clear()
        slept.clear()
        solo.wait()
        assert not slept, "창이 비었으면 peak가 예산을 넘어도 진행한다"
    finally:
        time.sleep = real_sleep
    print("pacer selftest ok (API 호출 0회)")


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
    parser.add_argument("--pace", action="store_true", help="엔드포인트별 60초 토큰 창을 추적해 429를 예방 (harness 전용, production 재시도 정책은 불변)")
    parser.add_argument("--retry-429", type=int, default=0, help="문항이 429로 실패하면 창이 비워질 때까지 기다렸다 재실행 (최대 N회, 무한 재시도 금지)")
    parser.add_argument("--selftest", action="store_true", help="_TokenPacer 자체 점검만 하고 종료 (API 호출 0회)")
    args = parser.parse_args()

    if args.selftest:
        _pacer_selftest()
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

    if args.pace:
        install_rate_pacing()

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
