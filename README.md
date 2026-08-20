# 연금 AI Agent (pen-140)

미래에셋 AI Festival 2026 예선 제출용 연금 상담 AI Agent.

## 실행 방법

```bash
pip install -r requirements.txt
# .env에 CLOVA_STUDIO_API_KEY 등 직접 채우기
uvicorn src.main:app --host 0.0.0.0 --port 8000
```

## End-point

```
GET http://{server-ip}:8000/answer?question_id={id}&question={질의}
```

## 프로젝트 구조

- `src/main.py` — FastAPI 진입점, `/answer` 라우트
- `src/clova/` — CLOVA Studio API 클라이언트 (RAG Reasoning, 리랭커, Segmentation, Embedding)
- `src/ingest/` — 데이터 파싱·청킹·인덱싱
- `src/retrieve/` — BM25 + 벡터 검색
- `src/verify/` — L0~L3 검증 (스키마/정책/근거성/요구사항 충족)
- `docs/` — 설계 문서 (`연금Agent_개발계획.md`가 상세 설계 원본)
- `data/` — 원천 데이터 (git 미포함, 468MB)

자세한 제약·설계 근거는 프로젝트 지침과 `docs/연금Agent_개발계획.md` 참조.
