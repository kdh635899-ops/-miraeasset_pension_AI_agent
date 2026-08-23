"""data/chunks/chunks.jsonl(안내문서 청크)을 임베딩 + FAISS 벡터 인덱스 + BM25 인덱스로 만든다.

- 임베딩: CLOVA Embedding V2 (bge-m3, 1024차원). 결과는 로컬 캐시(jsonl)에 저장해
  재실행 시 재호출하지 않는다 (chunk_id + 임베딩 대상 텍스트 해시로 캐시 적중 판정).
- 벡터 인덱스: FAISS IndexFlatIP(정규화 벡터 = 코사인 유사도). ChromaDB 대신 FAISS를
  고른 이유: 청크 355개짜리 소규모 코퍼스에는 서버·SQLite·자체 임베딩 파이프라인을
  갖춘 ChromaDB가 과하고, FAISS는 순수 벡터 연산 라이브러리라 의존성이 가볍고
  정확한 flat 인덱스를 파일 하나로 완결할 수 있다 (근사 검색조차 불필요한 규모).
- 키워드 인덱스: Kiwi 형태소 분석(src/retrieve/search.py의 tokenize, 도메인 사전 포함)
  + rank_bm25 BM25Okapi.

실행: 프로젝트 루트에서 `python src/ingest/build_index.py [index_name]`
(index_name 생략 시 guide. product 인덱스는 `python src/ingest/build_index.py product`)
"""
from __future__ import annotations

import hashlib
import json
import pickle
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

import faiss  # noqa: E402
import numpy as np  # noqa: E402
import requests  # noqa: E402
from kiwipiepy import Kiwi  # noqa: E402
from rank_bm25 import BM25Okapi  # noqa: E402

from clova.client import embed  # noqa: E402
from retrieve.search import DOMAIN_TERMS, _chunks_path, get_kiwi, tokenize  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent
INDEX_NAME = sys.argv[1] if len(sys.argv) > 1 else "guide"
CHUNKS_PATH = _chunks_path(INDEX_NAME)
INDEX_DIR = ROOT / "data" / "index" / INDEX_NAME
EMBED_CACHE_PATH = INDEX_DIR / "embeddings_cache.jsonl"
FAISS_PATH = INDEX_DIR / "vectors.faiss"
ID_MAP_PATH = INDEX_DIR / "id_map.json"
BM25_PATH = INDEX_DIR / "bm25.pkl"

EMBED_DIM = 1024
EMBED_SLEEP = 0.5   # 호출 간 간격(초) — rate limit 대비
EMBED_PRICE_PER_1K = 0.2  # 원, 프로젝트 지침 단가표 기준 (Embedding V2)
RATE_LIMIT_RETRIES = 6
RATE_LIMIT_BASE_DELAY = 5  # 초, 429마다 5,10,20,40...초로 늘려가며 재시도


def embed_with_backoff(text: str):
    """client.embed()는 429를 3회만 재시도한다. 대량 배치에서 지속되는
    rate limit에 대비해 여기서 더 긴 간격으로 추가 재시도한다."""
    delay = RATE_LIMIT_BASE_DELAY
    for attempt in range(RATE_LIMIT_RETRIES):
        try:
            return embed(text)
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 429 and attempt < RATE_LIMIT_RETRIES - 1:
                print(f"  429 rate limit — {delay}초 대기 후 재시도 ({attempt + 1}/{RATE_LIMIT_RETRIES})")
                time.sleep(delay)
                delay *= 2
            else:
                raise


def embed_text_of(chunk: dict) -> str:
    heading = chunk.get("heading")
    return f"{heading}\n\n{chunk['text']}" if heading else chunk["text"]


def _hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def load_cache() -> dict:
    """이미 임베딩된 chunk_id → {"hash","vector","input_tokens"} 캐시를 읽는다 (없으면 빈 dict)."""
    cache = {}
    if EMBED_CACHE_PATH.exists():
        with EMBED_CACHE_PATH.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                cache[rec["chunk_id"]] = rec  # 뒤에 나온 줄이 이전 줄을 덮어씀
    return cache


def check_domain_terms() -> None:
    """연금 도메인 용어가 Kiwi 기본 사전으로 잘 분리되는지 확인하고, 사용자 사전 적용 전/후를 비교 출력."""
    print("\n=== 도메인 용어 토큰화 확인 (기본 사전 → 사용자 사전 적용 후) ===")
    base = Kiwi()
    tuned = get_kiwi()
    for term in DOMAIN_TERMS:
        before = "+".join(t.form for t in base.tokenize(term))
        after = "+".join(t.form for t in tuned.tokenize(term))
        mark = "  (수정됨)" if before != after else ""
        print(f"  {term}: {before} -> {after}{mark}")


def build_embeddings(chunks: list[dict]) -> dict:
    """chunk_id -> {"hash","vector","input_tokens"} 캐시를 채우고 반환한다 (중복 호출 방지)."""
    cache = load_cache()
    new_calls = 0
    new_tokens = 0

    with EMBED_CACHE_PATH.open("a", encoding="utf-8") as f:
        for i, chunk in enumerate(chunks, start=1):
            text = embed_text_of(chunk)
            h = _hash(text)
            cached = cache.get(chunk["chunk_id"])
            if cached and cached.get("hash") == h:
                continue  # 캐시 적중 — 재호출하지 않음 (청크 내용이 바뀌면 해시가 달라져 자동 재호출)

            result = embed_with_backoff(text)
            rec = {
                "chunk_id": chunk["chunk_id"],
                "hash": h,
                "vector": result.vector,
                "input_tokens": result.input_tokens,
            }
            cache[chunk["chunk_id"]] = rec
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()  # 중간에 실패해도 이미 낸 비용은 캐시에 남도록 즉시 기록
            new_calls += 1
            new_tokens += result.input_tokens
            if new_calls % 20 == 0:
                print(f"  임베딩 {new_calls}건 완료 (진행 {i}/{len(chunks)})...")
            time.sleep(EMBED_SLEEP)

    print(f"\n임베딩: 이번 실행 신규 호출 {new_calls}건 / 캐시 재사용 {len(chunks) - new_calls}건")
    if new_calls:
        cost = new_tokens / 1000 * EMBED_PRICE_PER_1K
        print(f"신규 입력 토큰 {new_tokens:,}개 -> 약 {cost:,.1f}원 (Embedding V2 {EMBED_PRICE_PER_1K}원/1000토큰)")

    total_tokens = sum(cache[c["chunk_id"]]["input_tokens"] for c in chunks)
    total_cost = total_tokens / 1000 * EMBED_PRICE_PER_1K
    print(f"누적 총 입력 토큰 {total_tokens:,}개 -> 약 {total_cost:,.1f}원 (캐시 전체 기준)")
    return cache


def build_faiss_index(chunks: list[dict], cache: dict) -> tuple[faiss.Index, list[str]]:
    id_map = [c["chunk_id"] for c in chunks]
    vectors = np.array([cache[cid]["vector"] for cid in id_map], dtype="float32")
    assert vectors.shape == (len(id_map), EMBED_DIM), vectors.shape
    faiss.normalize_L2(vectors)  # 코사인 유사도 = 정규화 벡터의 내적
    index = faiss.IndexFlatIP(EMBED_DIM)
    index.add(vectors)
    return index, id_map


def build_bm25_index(chunks: list[dict]) -> BM25Okapi:
    corpus = [tokenize(embed_text_of(c)) for c in chunks]
    empty = sum(1 for toks in corpus if not toks)
    if empty:
        print(f"경고: BM25 토큰이 0개인 청크 {empty}건 (BM25 검색에서 절대 안 걸림)")
    return BM25Okapi(corpus)


def main():
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    chunks = [json.loads(line) for line in CHUNKS_PATH.read_text(encoding="utf-8").splitlines()]
    print(f"청크 {len(chunks)}개 로드: {CHUNKS_PATH}")

    check_domain_terms()

    cache = build_embeddings(chunks)

    index, id_map = build_faiss_index(chunks, cache)
    faiss.write_index(index, str(FAISS_PATH))
    ID_MAP_PATH.write_text(json.dumps(id_map, ensure_ascii=False), encoding="utf-8")
    print(f"\nFAISS 인덱스 저장: {FAISS_PATH} ({index.ntotal}개 벡터, {EMBED_DIM}차원)")

    bm25 = build_bm25_index(chunks)
    with BM25_PATH.open("wb") as f:
        pickle.dump(bm25, f)
    print(f"BM25 인덱스 저장: {BM25_PATH} (코퍼스 {len(chunks)}건)")


if __name__ == "__main__":
    main()
