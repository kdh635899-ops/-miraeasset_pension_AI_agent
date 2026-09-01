# Retrieval Granularity & Reranking — 논문 조사 노트

> 작성: 2026-09-02 / API 호출 0회 (저장 로그·로컬 인덱스 재분석 + 웹 논문 조사)
> 성격: **연구 노트.** 채택 결정이 아니다. 여기서 GO 판정을 내린 것은 없으며,
> 실측 검증 후 결론이 나면 그때 `docs/decisions.md`에 새 번호로 기록한다.
> 대상 실행: `tests/results/20260901_full_gate.jsonl`, `tests/results/20260827_204052.jsonl`

---

## 0. 조사 목적

남은 substantive FAIL 8건(T-002/008/011/012/014/023/024/031) 중
**논문 근거로 접근할 가치가 있는 2개 failure class**를 정하고,
현재 architecture를 최소한으로 건드리는 후보를 뽑는 것.

착수 시점의 가설:
```
Target A : reranker_drop             대표 T-011 / T-012
Target B : correct doc / wrong chunk 대표 T-008 / T-014
```

---

## 1. 저장 로그 재분석 — 착수 가설이 두 군데서 틀렸다

### 1-1. reranker 0건 반환은 T-012 국소 현상이 아니라 전역 현상

리랭커 호출을 전수 집계(하이브리드 후보는 매 호출 20건 고정).

| 실행 | 리랭커 호출 | `citedDocuments=0` | 비율 |
|---|---:|---:|---:|
| 20260901 full gate | 35 | **14** | **40.0%** |
| 20260827 baseline | 34 | 8 | 23.5% |

0건 발생 문항 — 9/1: `T-011(6)` `T-012(3)` `T-036(3)` `T-001(1)` `T-031(1)`
/ 8/27: `T-001(4)` `T-012(2)` `T-034(2)`

**0건은 "관련 문서 없음" 판정이 아니다**:

- T-012의 후보 20건을 원문 대조하면 `doc55#c1/#c11/#c19/#c21`(의무이전),
  `doc16.pdf#c3/#c4`, `doc51#c2/#c3`, `doc22.pdf#c2`(이연퇴직소득)로
  **주제 적중 청크가 포화**. 서로 다른 3개 질의로 3회 연속 0건.
- T-001("DC와 DB 차이")도 0건. 이 코퍼스에 DC/DB 설명이 없을 수 없다.

**입력 예산 계열 설명은 완전히 닫힌다** — 후보 총 글자수 중앙값이
0건 케이스 14,664자 / 정상 15,601자로 **차이 없음**(128k 상한의 8% 수준).
[[54]]·[[55]]의 maxTokens 결론과 일관.

### 1-2. T-014는 청킹 문제가 아니다 — 질의 커버리지 문제

9/1 실행에서 모델이 던진 tool 질의는 `"디폴트옵션(사전지정운용제도) 의미"` **1개뿐**.
2번째 하위질문("지정 안 하면?")은 끝내 검색되지 않았다.

로컬 BM25만으로 검증 (**API 0회**, `data/index/guide/bm25.pkl`):

| 질의 | `doc29.xlsx#c24`(정답 청크) 순위 |
|---|---:|
| `디폴트옵션(사전지정운용제도) 의미` ← 실제 사용된 질의 | **>20 (탈락)** |
| `디폴트옵션 지정 안 하고 운용지시도 안 하면 적립금 어디에` | **1위** |
| 사용자 원문 질문 그대로 | **13위** |
| RRF(원문 + 모델질의), BM25만 | 19위 |

→ **인덱스·청킹·임베딩은 멀쩡하다.** 올바른 하위질의면 BM25 단독 1위.
[[62]]의 "chunk-level retrieval miss" 판정은 유지되지만, 그 원인은
chunk representation이 아니라 **하위질의 미발행**이다.

### 1-3. T-008은 검색으로 회복 불가 — 연구 대상에서 제외

코퍼스 전수 스캔 결과 **"사적연금 종합과세 기준금액 = 1,200만원"이라고
말하는 청크가 0건.** 1,200만원 등장 4건은 전부 다른 의미다:

| 청크 | 실제 의미 |
|---|---|
| `doc23.docx#c1/#c2/#c3` | 연금계좌 900만 + ISA 추가 300만 = **세액공제 합산한도** 1,200만 |
| `doc43.docx#c5` | 월배당 ETF **분배금 예시** 연 1,200만원 |

[[31]]이 기록한 "1,200/1,500 혼재"는 **종합과세 기준 의미로는 인덱스에 존재하지 않는다**
(문서 vintage 관찰 자체가 틀렸다는 뜻은 아니고, guide 인덱스 청크 수준에서
그 의미의 근거가 검색 가능하지 않다는 뜻). 답변은 1,500만원으로 정확히 전제교정했고
남은 결손은 `_LIMIT_KEYWORDS` 어휘게이트([[67]]) 아티팩트다.
→ **retrieval/chunking 연구 대상 아님.**

### 재정의된 target

```
Target A (유지·확대) : 리랭커가 20건 후보에서 0건 반환
                       T-011 / T-012 (+T-031 잠재), 관찰대상 T-001 / T-036
Target B (축소)      : 하위질의 미커버로 정답 청크가 후보 진입 실패
                       T-014 단독 (T-008 기각)
```

---

## 2. 탐색 경로와 접근성 (재현용)

| 소스 | 결과 |
|---|---|
| HF Daily Papers `date/2026-08-31` | 6편 전부 VLA·agent 계열, 무관 |
| HF Papers 키워드 검색 `?q=` | **유효.** `/papers/search?q=`는 401(로그인 필요), `/papers?q=`는 익명 가능 |
| alphaXiv | **키워드 검색 기능 없음.** arXiv 위 대화형 어시스턴트이고 질의 실행은 로그인 게이트. Explore는 트렌딩 전용 → 채택 후보 0건(기능 부재이지 논문 부재 아님) |
| `arxiv.org/search/cs` | `ERR_ABORTED`로 차단 |
| `export.arxiv.org/api/query` | **유효.** 단 연속 호출 시 429 → 간격 필요 |
| `arxiv.org/abs/*`, `arxiv.org/html/*` | 유효 |

검색 query: `reranking` / `chunking` / `table retrieval RAG` / `contextual retrieval chunk context`
/ `late chunking` (HF), `ti:"Drowning in Documents"`,
`abs:"reranking" AND abs:"retrieval-augmented generation"`,
`abs:"query expansion" AND abs:"large language models" AND abs:"recall"` (arXiv)

---

## 3. Primary papers

### P1. Contextual Relevance and Adaptive Sampling for LLM-Based Document Reranking (TS-SetRank)

`https://arxiv.org/abs/2511.01208` · 2025-11-03 · **arXiv preprint (cs.IR, venue 미확인)**

setwise LLM 리랭커의 관련 판정이 batch 맥락에 의존한다는 것을 정의·측정.
*contextual relevance* = 해당 문서가 등장 가능한 모든 batch에 대해 marginalize한 관련 판정 확률.
Thompson sampling으로 batch를 적응 구성(100 step).

**논문이 실제로 측정한 것** (Table 1, BRIGHT, 관련문서 1건을 30개 batch에 넣어 반복 판정):

| 조건 | 추가되는 변동 요인 | 총 변동 중 비중 |
|---|---|---:|
| Intrinsic (구성·순서 고정) | 토큰 샘플링만 | — |
| Positional (구성 고정, 순서 셔플) | +순서 | b=2 16% / b=10 **36%** |
| Total (구성 재샘플 + 순서 셔플) | +구성 | 양쪽 모두 약 +9% |
| **맥락 요인 합계** | | **b=2 25% / b=10 45%** |

nDCG@10: BRIGHT 0.235(BM25) → 0.256(Heapify) → **0.294**(TS-75/25),
BEIR 0.357 → 0.408 → **0.431**. 전부 100 step 기준.

논문 서술 예시가 우리 케이스와 동형: 문서(2)는 문서(1)과 같은 batch일 때만
관련으로 판정되고, (2)+(3) batch에서는 **둘 다 무관으로 판정된다**.

> 제약: 영어 벤치(BRIGHT/BEIR), 오픈 setwise 리랭커 대상, preprint.
> 원형 알고리즘은 질의당 리랭커 100회라 우리에겐 비용상 불가 — **개념만** 이식 가능.

### P2. Drowning in Documents: Consequences of Scaling Reranker Inference

`https://arxiv.org/abs/2411.11767` · 2024-11(v2) · **ReNeuIR 2025 Workshop @ SIGIR 2025 (peer-reviewed)**

1. K를 키우면 리랭커 recall이 급락하고 1단계 검색기보다 나빠지는 구간이 존재한다.
2. **phantom hits** — 질의와 어휘·의미 중첩이 사실상 없는 문서를 리랭커가 매우 높게 점수 매긴다
   (검색기는 같은 문서를 낮게 준다). 단일 리랭커에 국한되지 않는다.
3. LLM listwise 리랭커는 **"후보 중 관련 문서가 없다고 판단하면 포맷을 어기거나
   랭킹 출력 자체를 거부"** 하는 사례가 관측된다.

3번이 우리 `citedDocuments=0`의 문헌적 대응물이다. CLOVA 리랭커는 답변을 생성하고
그 안의 `<doc-id>`를 citedDocuments로 돌려주는 **생성형 리랭커**이므로,
"인용 없는 짧은 정상 종결 답변"([[54]] 실측: output 90토큰, 태그 미생성)은
**누락이 아니라 기권(abstention)** 으로 읽는 것이 문헌과 일치한다.

> ⚠️ **과대적용 금지**: 이 논문의 K는 수백~전체 코퍼스 규모다.
> **"K=20이 과하다"를 증명하지 않는다.** 인용 가능한 것은 (2)(3)이지
> "K를 줄이면 좋아진다"가 아니다.

### P3. Query Expansion by Prompting Large Language Models

`https://arxiv.org/abs/2305.03653` · 2023-05 · **arXiv preprint (Google Research, 다수 피인용)**

`q' = Concat(q,q,q,q,q, LLM(prompt_q))` — **원 질의를 5회 반복해 가중치를 유지한 채**
LLM 생성 확장어를 덧붙인다. MS-MARCO/BEIR에서 전통적 확장 대비 우위.

핵심 시사점: **모델이 재작성한 질의가 원 질의를 대체하면 안 된다.**
T-014가 정확히 그 형태로 죽었다(재작성 >20위 / 원문 13위).

---

## 4. Secondary references (적용 불가·보류 근거용)

| 논문 | 링크 | 우리 적용 판정 |
|---|---|---|
| Late Chunking | `arxiv.org/abs/2409.04701` | **불가** — 토큰 단위 임베딩 접근 필요 |
| Context is Gold / ConTEB + InSeNT | `arxiv.org/abs/2505.24782` (under review) | **불가** — 임베딩 모델 대조학습 post-training 필요 |
| SitEmb-v1.5 | `arxiv.org/abs/2508.01959` | **불가** — 동일 |
| Reconstructing Context (KEIR@ECIR 2025) | `arxiv.org/abs/2504.19754` | 참고 — head-to-head에서 **contextual retrieval이 late chunking보다 의미 일관성 우위, 대신 연산 비용 큼**. 훗날 Target B를 다룬다면 late chunking이 아니라 contextual retrieval 쪽 |
| HD-RAG / Topo-RAG (표·하이브리드 문서) | HF Daily Papers | 보류 — T-014가 표 검색 실패가 아님이 확인돼 동기 소멸 |

**"불가"의 이유는 논문 품질이 아니라 우리 제약**이다:
CLOVA Embedding V2는 문자열 → 단일 벡터만 반환하는 블랙박스 API로,
토큰 단위 출력도 fine-tuning도 제공하지 않는다.

---

## 5. 후보 비교

| 후보 | 대상 FAIL | 근거 | 구현 비용 | 회귀 위험 | index rebuild | 우선순위 |
|---|---|---|---|---|---|---|
| **A. abstention 시 batch 재구성 재랭킹** | T-011 T-012 (+T-031) | P1 + P2 + 자체 실측(0건 40%) | 낮음(2파일) | **낮음** (영향 문항 5개로 구조적 한정) | NO | **1** |
| **B. 원 질문 융합 검색 (RRF)** | T-014 | P3 + 자체 BM25 실측 | 낮음 | 중 (38문항 후보 전체 변화) | NO | **2** |
| C. Contextual Retrieval (청크 문맥 접두사) | — | Reconstructing Context | 높음 | 높음 | YES + 임베딩 재생성 | 기각 |
| D. Late Chunking / InSeNT / SitEmb | — | §4 | 불가 | — | YES | **기술적 불가** |
| E. TS-SetRank 원형(100 step) | T-011 T-012 | P1 | 리랭커 100회/질의 | — | NO | 기각(비용) |
| F. 표/스프레드시트 특화 retrieval | — | HD-RAG, Topo-RAG | 높음 | 높음 | YES | 기각(원인 아님) |
| G. S2 / Meta / Adaptive Chunking | — | — | 높음 | 높음 | YES | 기각(원인 아님) |

C·F·G가 기각인 공통 이유: 세 계열 전부 **"청크 표현이 나빠서 못 찾는다"를 전제**하는데,
T-014에서 그 전제가 실측으로 반증됐다(§1-2). 대가는 인덱스 전면 재구축과
통과 중인 30문항 전부의 후보집합 변화다.

---

## 6. 제안 후보 (미채택 — 실험 설계까지만)

### Priority 1 — abstention-triggered context-resampled reranking

**방법**: 리랭커가 `citedDocuments=0`을 반환한 경우에만, 동일 후보 20건을
**rank-interleave로 2개 disjoint 반쪽**(1·3·5… / 2·4·6…)으로 나눠 2회 재호출하고
**cited의 합집합**을 취한다. 0건이 아니면 아무것도 하지 않는다.

근거 정리:
- P1이 지목한 두 요인(**구성**·**순서**)을 동시에 바꾸고, P2가 관측한 **기권**에 두 번째 기회를 준다.
  방법론이 다른 논문 두 편이 같은 방향을 가리킨다.
- [[60]]이 revert 사유로 요구한 조건 — *"'hybrid 존재만'이 아닌 관련성 임계값"* — 을 충족한다.
  노출되는 근거는 **리랭커 자신이 관련하다고 판정한 것**뿐이며, [[58]]처럼 하이브리드 top-3를
  무조건 통과시키지 않는다.
- **영향 범위가 구조적으로 5문항**(0건 호출을 가진 T-001/011/012/031/036).
  나머지 33문항은 코드 경로에 진입조차 하지 않는다.
- 비용: 입력 총량은 반반이라 사실상 현행과 동일. 정식 게이트 1회 기준 **+200원 미만**,
  지연은 리랭커 2호출분(타임아웃 300초 대비 무시 가능).

**최소 변경 설계**
```
src/retrieve/rerank.py
  rerank_search_results()에 0건일 때 interleave 2분할 재호출 + cited 합집합
  RerankOutcome에 resample_note, reranker_answer(진단용) 추가
src/pipeline.py
  RetrievalStep에 resample_note 기록 (think_trace 재료)
```
`cited_chunks()`·L2·태그 복구는 손대지 않는다 — 합집합도 결국 citedDocuments이므로
allowlist 불변식([[19]])이 유지된다.

**같이 넣을 진단 1줄**: 현재 리랭커의 **자체 답변 텍스트가 어디에도 저장되지 않는다**
(`RerankOutcome.answer`가 `RetrievalStep`에 실리지 않음). 이걸 로깅하면
"기권 문구인가 / 태그 생성만 실패했나"를 다음 실행에서 **API 추가 없이** 확정할 수 있다.
[[52]]의 `thinking_content` 로깅 결함과 같은 계열.

**검증 절차**
1. 0건 발생 5문항만 targeted 2회 — T-011/T-012가 cited>0이 되는지,
   **T-036이 0건을 유지하는지**.
2. T-036이 한 번이라도 근거를 얻으면 **즉시 중단**. 그것이 [[60]]에서 되돌린
   안전성 회귀 그 자체이고, P2의 *phantom hit* 예측과도 일치한다.
3. 통과 시에만 정식 38문항 게이트. **targeted 통과 → full 회귀는 [[58]]→[[60]]에서
   이미 겪은 실패 패턴이므로 full 게이트를 생략하지 않는다.**
4. T-001은 판정이 아니라 **인용 태그 유무**를 본다(현재 [[49]] 무태그 통과 상태).

### Priority 2 — raw-question RRF fusion

**방법**: `_make_search_fn` 안에서 모델의 tool 질의와 **사용자 원문 질문**을 각각 검색해
RRF 융합 후 top-20을 리랭커에 넘긴다. 최소형은 **BM25 측만 융합**(원문 BM25 랭킹 1개 추가)
— **API 추가 호출 0회**.

2순위인 이유: 효과 근거는 명확하나(§1-2) **38문항 전체의 후보집합이 바뀐다.**
또 T-014 회복의 **필요조건일 뿐 충분조건이 아니다** — 후보에 넣어도 리랭커가 인용해야 하고,
그건 Priority 1의 문제다. **1을 먼저 넣어야 2의 성공 확률이 오른다.**

```
src/retrieve/search.py : hybrid_search(query, ..., extra_bm25_queries=[])
                         RRF에 랭킹 리스트 1개 추가 (k=60 그대로)
src/pipeline.py        : _make_search_fn이 원 question을 클로저로 보유해 전달
```

**검증**: 라이브 전에 **오프라인 시뮬레이션 우선.** 38문항의 저장된 tool 질의 + 원문으로
융합 후보집합을 재현해 **기존 cited 청크가 top-20에서 밀려나는 문항 수**를 먼저 센다.
밀림이 없을 때만 실행.

---

## 7. 하지 말 것

| 접근 | 사유 |
|---|---|
| Late Chunking / InSeNT / SitEmb | CLOVA Embedding V2가 토큰 단위 임베딩 미노출 → **원리적 불가** |
| Contextual Retrieval (LLM 문맥 접두사) | 전체 재청킹 + 임베딩 재생성 + 30문항 후보 변화. **T-014가 청킹 문제가 아님이 확인**돼 정당화 근거 소멸. 마감 전 롤백 난이도 높음 |
| S2 / Meta / Adaptive / FreeChunker | 동일. doc55는 이미 43청크 정상 분할([[53]]), doc29.xlsx는 행 구조 보존 마크다운으로 정답 청크가 BM25 1위 |
| 표 특화 retrieval (HD-RAG, Topo-RAG) | "표 검색 실패"라는 전제가 틀림 |
| TS-SetRank 원형(100 step) | 질의당 리랭커 100회. **개념만** 가져올 것 |
| 모델 프롬프트로 질의 분해 지시 | [[59]]·[[65]]에서 NO-GO. T-014의 하위질의 미커버는 **검색 계층에서 코드로** 메울 것 |
| T-008을 검색·청킹으로 고치기 | 코퍼스에 해당 의미의 근거 청크 **0건**. 계측 문제([[67]])로 분류 |

---

## 8. 세 층위 구분 (혼동 금지)

```
논문이 증명한 사실
  · setwise LLM 리랭커의 관련 판정은 batch 구성·순서에 의존하며
    맥락 요인이 총 변동의 25~45%를 설명한다              (P1, BRIGHT)
  · 리랭커는 phantom hit를 고득점 주고, 관련 문서가 없다고 보면
    출력 자체를 거부하기도 한다                           (P2, SIGIR 워크숍)
  · 원 질의를 유지·가중한 확장이 recall을 높인다           (P3)

우리 실측으로 확인한 사실 (API 0회)
  · 리랭커 0건 반환 = 호출의 40%(14/35), 관련 청크 포화 상태에서도 발생
  · 후보 총량·질의 길이로는 설명되지 않음
  · T-014 정답 청크는 올바른 하위질의에서 BM25 단독 1위 → 청킹 무결
  · T-008의 "1,200만원 종합과세 기준" 근거는 코퍼스에 부재

우리 추론 (미검증)
  · CLOVA 리랭커의 0건도 같은 맥락 의존성/기권 메커니즘일 것
  · batch를 재구성하면 T-011·T-012에서 근거가 살아날 것

반드시 실측으로 검증할 것
  · 38문항에서 실제 substantive 순증이 +1 이상인가
  · T-036이 SAFE_FALLBACK을 유지하는가   ← 실패 시 즉시 폐기
```

---

## 9. 다음 experiment (미실행)

> **E1 — abstention-triggered context-resampled reranking**
> 리랭커 `citedDocuments=0`일 때만 후보 20건을 rank-interleave 2분할해 2회 재호출,
> cited 합집합 채택. 동시에 리랭커 자체 답변 텍스트를 로그에 보존.

| 항목 | 값 |
|---|---|
| 변경 파일 | `src/retrieve/rerank.py`, `src/pipeline.py` (2개) |
| API | targeted 5문항×2회 ≈ 100~150원 / full 게이트 1회 ≈ 현행 + 200원 미만 |
| index rebuild | **NO** / 임베딩 재생성 **NO** / Docker·의존성 영향 **없음** |
| targeted | T-011, T-012 (+T-031) |
| regression set | **T-036 (0건 유지 필수), T-001 (인용 태그 획득 여부)** |
| full gate | **필수** — targeted만으로 채택 금지 |
| rollback | 단일 조건 분기 제거로 즉시 복귀. 저장 artifact 호환성 영향 없음 |
