"""인덱스(guide/product 등)에 대한 하이브리드 검색 (벡터 + BM25).

- 벡터: CLOVA Embedding V2로 질의를 임베딩 → FAISS 코사인 유사도 검색
- 키워드: Kiwi 형태소 분석 → rank_bm25 (BM25Okapi)
- 결합: RRF(Reciprocal Rank Fusion). BM25 점수(코퍼스 크기에 따라 스케일이
  들쭉날쭉한 비정규 점수)와 코사인 유사도(-1~1로 유계)는 척도가 달라 가중합을
  쓰려면 정규화 튜닝이 필요하다. RRF는 점수가 아니라 순위(rank)만 쓰므로
  척도 차이에 영향받지 않고, 표준 상수 k=60 외에 튜닝이 필요 없다.

실행: 프로젝트 루트에서 `python src/retrieve/search.py` (5개 테스트 질의로
벡터 단독/BM25 단독/하이브리드 결과를 비교 출력한다)
"""
from __future__ import annotations

import json
import pickle
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

import faiss  # noqa: E402
import numpy as np  # noqa: E402
from kiwipiepy import Kiwi  # noqa: E402
from rank_bm25 import BM25Okapi  # noqa: E402

from clova.client import embed  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent
INDEX_ROOT = ROOT / "data" / "index"
# guide는 build_index.py가 이미 이 경로에 만들어둔 레거시 위치라 회귀 방지를 위해
# 예외로 유지한다. 그 외 인덱스(product 등)는 data/index/{index_name}/chunks.jsonl이 표준 경로.
_GUIDE_CHUNKS_PATH = ROOT / "data" / "chunks" / "chunks.jsonl"


def _chunks_path(index_name: str) -> Path:
    if index_name == "guide":
        return _GUIDE_CHUNKS_PATH
    return INDEX_ROOT / index_name / "chunks.jsonl"

# BM25 토큰화 시 남길 품사 (명사/외국어/한자/숫자 — 조사·어미는 검색에 잡음이라 제거)
KEEP_TAGS = ("NNG", "NNP", "SL", "SH", "SN")

# Kiwi 기본 사전이 어색하게 쪼개거나(예: "옵트인"→"옵트"+"이"+"ㄴ"), 통짜로
# 남겨야 검색 정확도가 좋은 연금 도메인 복합명사 (build_index.py의 확인 결과 기반)
DOMAIN_TERMS = [
    "중도인출", "세액공제", "연금저축", "디폴트옵션", "옵트인", "실물이전",
    "확정기여형", "확정급여형", "퇴직연금", "연금수령한도", "위험등급", "총보수",
    "연금계좌", "이연퇴직소득", "부득이한사유", "운용지시", "가입자부담금",
    "재원확정", "계약이전", "중도해지", "연금외수령",
]

RRF_K = 60
RRF_POOL = 50


_kiwi: Kiwi | None = None


def get_kiwi() -> Kiwi:
    global _kiwi
    if _kiwi is None:
        k = Kiwi()
        for term in DOMAIN_TERMS:
            k.add_user_word(term, "NNG")
        _kiwi = k
    return _kiwi


def tokenize(text: str) -> list[str]:
    return [t.form for t in get_kiwi().tokenize(text) if t.tag in KEEP_TAGS]


@dataclass
class Resources:
    index_name: str  # "guide" | "product" 등 — RetrievalStep/think_trace에서 출처 표시용
    chunks: dict  # chunk_id -> chunk dict
    id_map: list[str]  # FAISS/BM25 행 순서 → chunk_id
    index: faiss.Index
    bm25: BM25Okapi


def load_resources(index_name: str = "guide") -> Resources:
    """data/index/{index_name}/에서 FAISS·BM25·id_map을 로드한다 (chunks.jsonl 경로는
    _chunks_path() 참고 — guide만 레거시 경로 유지)."""
    index_dir = INDEX_ROOT / index_name
    chunks = {}
    with _chunks_path(index_name).open(encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            chunks[c["chunk_id"]] = c
    id_map = json.loads((index_dir / "id_map.json").read_text(encoding="utf-8"))
    index = faiss.read_index(str(index_dir / "vectors.faiss"))
    with (index_dir / "bm25.pkl").open("rb") as f:
        bm25 = pickle.load(f)
    return Resources(index_name=index_name, chunks=chunks, id_map=id_map, index=index, bm25=bm25)


def _to_result(chunk_id: str, score: float, resources: Resources) -> dict:
    c = resources.chunks[chunk_id]
    return {
        "chunk_id": chunk_id,
        "source_file": c["source_file"],
        "heading": c["heading"],
        "text": c["text"],
        "score": score,
    }


def embed_query(query: str) -> np.ndarray:
    vec = np.array(embed(query).vector, dtype="float32").reshape(1, -1)
    faiss.normalize_L2(vec)
    return vec


def vector_search(query: str, resources: Resources, top_k: int = 20) -> list[dict]:
    vec = embed_query(query)
    scores, idxs = resources.index.search(vec, min(top_k, len(resources.id_map)))
    results = []
    for score, idx in zip(scores[0], idxs[0]):
        if idx < 0:
            continue
        results.append(_to_result(resources.id_map[idx], float(score), resources))
    return results


def bm25_search(query: str, resources: Resources, top_k: int = 20) -> list[dict]:
    tokens = tokenize(query)
    scores = resources.bm25.get_scores(tokens)
    order = np.argsort(scores)[::-1][:top_k]
    return [_to_result(resources.id_map[i], float(scores[i]), resources) for i in order]


def hybrid_search(
    query: str,
    resources: Resources,
    top_k: int = 20,
    extra_bm25_queries: tuple[str, ...] | list[str] = (),
) -> list[dict]:
    """query의 벡터·BM25 랭킹을 RRF로 융합해 top_k를 돌려준다.

    extra_bm25_queries(P2, docs/decisions.md #70): BM25 랭킹을 더 융합한다.
    호출부는 여기에 **사용자 원문 질문**을 넘긴다 — 모델이 만든 tool 질의가 사용자의
    하위질문을 담지 못하면 정답 청크가 후보에 아예 못 들어오기 때문이다
    (T-014 실측: 정답 청크 doc29.xlsx#c24가 tool 질의로는 후보 밖, 원문 BM25에서는 13위).
    BM25는 로컬 인덱스라 **추가 API 호출이 0회**이고, 임베딩·인덱스·청킹은 건드리지 않는다.

    tool 질의와 원문이 같은 문자열이어도 중복 제거하지 않는다 — 오프라인 시뮬레이션
    (scripts/experiments/p2_rawquestion_rrf_offline.py)이 그 조건 그대로 측정됐고,
    production이 시뮬레이션과 다른 결과를 내면 그 근거가 무효가 된다.
    """
    rankings = [
        [r["chunk_id"] for r in vector_search(query, resources, RRF_POOL)],
        [r["chunk_id"] for r in bm25_search(query, resources, RRF_POOL)],
    ]
    rankings += [
        [r["chunk_id"] for r in bm25_search(q, resources, RRF_POOL)] for q in extra_bm25_queries
    ]

    rrf_scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, chunk_id in enumerate(ranking, start=1):
            rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)

    ranked = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
    return [_to_result(chunk_id, score, resources) for chunk_id, score in ranked]


# ------------------------------------------------------------------- 검색 테스트 ----

TEST_QUERIES = [
    "DC와 DB, 퇴직금이 정해지는 방식이랑 운용 주체가 어떻게 다른가요?",
    "연금저축이랑 IRP에 넣으면 세액공제 얼마까지 되나요? 다 합쳐서요.",
    "중도인출 하면 어떤 불이익이 있나요?",
    "디폴트옵션이 뭔가요?",
    "실물이전이 안 되는 경우는 언제인가요?",
]


def _print_result_row(rank: int, r: dict) -> None:
    preview = r["text"][:100].replace("\n", " ")
    print(f"  {rank}. [{r['score']:.4f}] {r['source_file']} / {r['heading']} / {preview}")


def run_test_queries(resources: Resources) -> None:
    for q in TEST_QUERIES:
        print(f"\n{'=' * 80}\n질의: {q}\n{'=' * 80}")
        for label, fn in (("벡터 단독", vector_search), ("BM25 단독", bm25_search), ("하이브리드(RRF)", hybrid_search)):
            print(f"\n--- {label} (top 5) ---")
            for i, r in enumerate(fn(q, resources, 5), start=1):
                _print_result_row(i, r)


def _demo() -> None:
    """hybrid_search의 RRF 융합(P2 extra_bm25_queries 포함) 자체 점검 — API 호출 0회.

    vector_search/bm25_search를 고정 랭킹으로 바꿔치기해 인덱스도 임베딩도 쓰지 않는다.
    """
    global vector_search, bm25_search
    ids = [f"c{i}" for i in range(1, 7)]
    resources = Resources(
        index_name="fake",
        chunks={i: {"source_file": "f.docx", "heading": "h", "text": i} for i in ids},
        id_map=ids, index=None, bm25=None,
    )
    bm25_by_query = {"tool": ["c1", "c2", "c4"], "raw": ["c5", "c6", "c3"]}
    original = (vector_search, bm25_search)
    try:
        vector_search = lambda q, r, k=20: [_to_result(i, 1.0, r) for i in ("c1", "c2", "c3")]  # noqa: E731
        bm25_search = lambda q, r, k=20: [_to_result(i, 1.0, r) for i in bm25_by_query[q]]  # noqa: E731

        base = [r["chunk_id"] for r in hybrid_search("tool", resources, top_k=6)]
        assert base == ["c1", "c2", "c3", "c4"], base  # 원문 랭킹이 없으면 c5/c6은 등장하지 않는다

        # 기본값(빈 extra)은 기존 동작과 완전히 같아야 한다 — P2를 끈 상태의 불변식.
        assert [r["chunk_id"] for r in hybrid_search("tool", resources, top_k=6, extra_bm25_queries=[])] == base

        p2 = [r["chunk_id"] for r in hybrid_search("tool", resources, top_k=6, extra_bm25_queries=["raw"])]
        assert set(p2) - set(base) == {"c5", "c6"}, p2  # 원문 BM25가 새 후보를 데려온다
        assert p2[0] == "c1", p2                        # 두 랭킹 모두 1위인 후보는 1위 유지
        assert p2.index("c3") < base.index("c4"), p2    # 원문에도 잡힌 c3가 위로 올라간다
        # 후보는 늘어나기만 하고 기존 후보가 통째로 사라지지는 않는다(top_k가 넉넉할 때).
        assert set(base) <= set(p2), (base, p2)
    finally:
        vector_search, bm25_search = original
    print("hybrid_search selftest ok (API 호출 0회)")


def main():
    resources = load_resources()
    run_test_queries(resources)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _demo()
    else:
        main()
