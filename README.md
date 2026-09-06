# 연금 AI Agent (pen-140)

미래에셋 AI Festival 2026 예선 제출용 연금 상담 AI Agent.

📄 **[기술제안서 (docs/technical_proposal.md)](docs/technical_proposal.md)**

## 평가용 End-point

```
http://49.50.142.42/answer
```

| 항목 | 값 |
|---|---|
| 경로 | `/answer` (고정) |
| 메서드 | `GET` |
| 포트 | 80 (HTTP 기본 포트, 생략 가능) |
| 요청 헤더 | 없음 (인증 없음) |
| 타임아웃 | 300초 |
| 프로토콜 | HTTP (도메인·HTTPS 불필요 — 주최측 확인) |

### 요청 스키마 (query string)

| 파라미터 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `question_id` | string | O | 평가 질의 ID (예: `Q-001`) |
| `question` | string | O | 평가 질의 원문 (URL 인코딩) |

### 응답 스키마 (`application/json`, 모든 필드 string)

| 필드 | 타입 | 설명 |
|---|---|---|
| `question_id` | string | 요청받은 질의 ID 그대로 반환 |
| `question` | string | 요청받은 질의 원문 그대로 반환 |
| `retrieved_context` | string | 답변 생성에 참고한 검색 문서 (`[doc-id]\n본문`을 개행 2회로 연결) |
| `think_trace` | string | 검색·검증 단계를 구조화해 조립한 사고 과정 |
| `answer` | string | 최종 생성 답변 |

에러 발생 시에도 5xx 대신 위 스키마 그대로 200을 반환한다(안전 응답).

### 호출 예시

```bash
curl -G "http://49.50.142.42/answer" \
  --data-urlencode "question_id=Q-001" \
  --data-urlencode "question=연금저축 세액공제 한도가 얼마인가요?"
```

응답 예시:

```json
{
  "question_id": "Q-001",
  "question": "연금저축 세액공제 한도가 얼마인가요?",
  "retrieved_context": "[doc20.docx#3]\n연금저축 납입액은 연 600만원 한도로 ...",
  "think_trace": "[1] guide 조회: '연금저축 세액공제 한도' → 근거 3건\n[검증] L0/L1/L2 통과",
  "answer": "연금저축의 세액공제 대상 납입 한도는 연 600만원입니다. <doc20.docx>"
}
```

## 실행 방법

### 1. 환경 구성

```bash
pip install -r requirements.txt   # 의존성 설치 (Python 3.11+ / 배포 이미지는 3.14)
```

프로젝트 루트에 `.env` 생성 — 아래 6개 키가 **전부** 있어야 서버가 기동한다
(누락 시 로그에 항목명을 남기고 즉시 종료하는 fail-fast 구조):

```dotenv
CLOVA_STUDIO_API_KEY=...
CLOVA_CHAT_ENDPOINT=...
CLOVA_RAG_REASONING_ENDPOINT=...
CLOVA_RERANKER_ENDPOINT=...
CLOVA_SEGMENTATION_ENDPOINT=...
CLOVA_EMBEDDING_ENDPOINT=...
```

### 2. 인덱스 빌드 (최초 1회)

`data/`는 git에 포함되지 않으므로 원본 데이터를 배치한 뒤 아래를 순서대로 실행한다.

```bash
python src/ingest/parse_docs.py            # 안내문서 파싱
python src/ingest/build_chunks.py          # 안내문서 청킹 → data/chunks/chunks.jsonl
python src/ingest/build_index.py guide     # 안내문서 BM25 + FAISS 인덱스
python src/ingest/parse_prospectus.py      # 투자설명서 5축 구조화
python src/ingest/build_product_chunks.py  # 투자설명서 청킹
python src/ingest/build_index.py product   # 투자설명서 BM25 + FAISS 인덱스
```

### 3. 서버 실행

```bash
uvicorn src.main:app --host 0.0.0.0 --port 8000
```

## Docker

```bash
docker build -t pension-agent .
docker run -d -p 80:8000 --env-file .env --name pension-agent pension-agent
```

컨테이너는 8000번에서 listen하고, 배포 서버는 이를 **80번 포트로 매핑**해 공개한다
(평가용 End-point가 `http://49.50.142.42/answer`인 이유). 로컬 확인만 할 때는 `-p 8000:8000`도 무방하다.

- `Dockerfile` — `python:3.14.7-slim-bookworm` 단일 스테이지. `requirements.txt` → `src/` → `data/` 순으로 COPY(레이어 캐시). `uvicorn --workers 1` 고정 — CLOVA rate limiter가 프로세스 로컬이라 워커를 늘리면 429가 발생한다.
- `.dockerignore` — `.env`·`*.key`·`.git`·원본 PDF/DOCX·임베딩 캐시 제외. 런타임에 필요한 인덱스(`data/index/`, `data/chunks/`, `data/parsed_product/`)만 이미지에 포함.
- `requirements.txt` — 전 패키지 버전 핀 고정.
- 이미지에 `.env`는 포함되지 않으므로 `--env-file`(또는 `-e`)로 반드시 주입할 것.

## 프로젝트 구조

- `src/main.py` — FastAPI 진입점, `/answer` 라우트
- `src/clova/` — CLOVA Studio API 클라이언트 (RAG Reasoning, 리랭커, Segmentation, Embedding)
- `src/ingest/` — 데이터 파싱·청킹·인덱싱
- `src/retrieve/` — BM25 + 벡터 검색
- `src/generate/` — 답변 생성 파이프라인
- `src/verify/` — L0/L1/L1.5/L2 검증 (빈 답변/산술 재검증/잘림 감지/근거성)
- `docs/` — 설계 문서 (`연금Agent_개발계획.md`가 상세 설계 원본)
- `data/` — 원천 데이터 (git 미포함, 468MB)

자세한 제약·설계 근거는 프로젝트 지침과 `docs/연금Agent_개발계획.md` 참조.
