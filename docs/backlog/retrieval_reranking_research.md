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

> ⚠️ **§10 이후에서 이 E1 설계가 수정된다. 구현 시 §12의 E1'를 따를 것.**

---

# 부록 — 2차 조사 (ACL Anthology / Google Scholar), 2026-09-02

1차 조사는 HF Daily Papers + arXiv에서 멈췄다. 지시받은 STEP 2(Scholar·Semantic Scholar·
ACL Anthology)를 마저 수행한 결과, **근거 등급이 올라가고 E1 설계 한 곳이 수정된다.**

접근성: ACL Anthology 검색 **정상**, Google Scholar **정상(CAPTCHA 없음, 계정 불필요)**,
Semantic Scholar API는 429(공유 풀 소진)로 미사용. **계정 액세스가 필요한 지점은 없었다.**

## 10. 이번 조사에서 바뀐 것 (요약)

| # | 변화 | 영향 |
|---|---|---|
| 10-1 | **[[25]]·[[30]]·[[54]]의 "재샘플링 무효"가 P1을 기각하지 않는다** — 논문이 같은 negative result를 재현하고 그 이유를 설명 | **P1 유지 근거 강화** |
| 10-2 | P1 근거가 preprint 1 + 워크숍 1 → **NAACL 2024 main / EMNLP 2025 main / NAACL Findings 2025** 추가 | 근거 등급 **상** |
| 10-3 | **E1의 "batch 2분할"은 근거가 약하다.** K=20 규모에선 분할 이득이 없고, 잘 뒷받침되는 건 **순서 permutation** | **E1 → E1' 수정** |
| 10-4 | P2 근거가 preprint(Jagerman) → **ECIR 2024 peer-reviewed** 확보 | 근거 등급 **중상** |
| 10-5 | diversification의 위험 근거 확보(ACM CSUR 2025) | **T-036 하드 게이트 정당화** |
| 10-6 | 생성 단계에도 같은 order-bias가 있다는 peer-reviewed 근거(MoI) | **P3 후보 신규 기록** |

### 10-1. 가장 중요한 발견 — 과거 NO-GO가 P1에 적용되지 않는다

[[25]]·[[30]]은 *"동일 messages 재샘플링으로 malformed citation 복구 0/8"*,
[[54]]는 *"동일 payload 4/4 완전 동일 출력"* 을 근거로 **재시도 계열을 기각**했다.
이 기록 때문에 "리랭커를 한 번 더 부르는" 계열 전체가 죽은 것처럼 보였다.

**Found in the Middle (NAACL 2024)이 정확히 같은 실험을 하고 같은 결과를 얻었다:**

> "Self-consistency uses **temperature** as their sampling strategy to produce different
> outputs to aggregate over, **but it is ineffective for us**, perhaps because listwise
> ranking does not admit multiple reasoning paths like chain-of-thought prompting does."

그리고 결론이 "재샘플링은 안 된다"가 아니라 **"다양성이 샘플링 랜덤성이 아니라
입력 순열에서 와야 한다"** 였다. 같은 논지가 EMNLP 2025에서도 반복된다:

> "one-by-one methods are generally limited to repeating identical LLM calls,
> **relying only on LLM stochasticity**... Batched PW methods, however, can naturally
> **perturb the contexts** ... by using different co-candidate subsets and permutations."

→ **우리 과거 실험은 전부 "동일 입력 재호출"이었다.** 논문이 실패한다고 명시한 바로 그 조건이다.
**입력 순열을 바꾼 재호출은 한 번도 시도된 적이 없다.** [[25]]·[[30]]·[[54]]의 NO-GO는
이 경로에 대한 반증이 아니다 — 오히려 논문 예측과 우리 실측이 일치한다는 교차검증이다.

## 11. 2차 조사 primary papers

### P4. Found in the Middle: Permutation Self-Consistency Improves Listwise Ranking in LLMs

`aclanthology.org/2024.naacl-long.129` · arXiv 2310.07712 · **NAACL 2024 main, long (peer-reviewed)**
Tang, Zhang, Ma, Lin, Ture

- **black-box LLM 전용으로 설계됨** — CLOVA 리랭커와 동일한 접근 조건
- 방법: 지시문은 고정한 채 **입력 리스트만 반복 셔플** → 출력 랭킹들을 Kemeny–Young
  중심 랭킹으로 집계해 순서 편향을 marginalize
- 이론: 랜덤 섭동 하에서 참 랭킹으로 수렴함을 증명
- 실측: 5개 데이터셋에서 conventional inference 대비 **Mistral 34–52%, GPT-3.5 7–18%,
  LLaMA-2 70B 8–16%** 개선
- **샘플 수**: m=20 사용. **"a few calls already help, and returns rapidly diminish past 5–10 calls"**
  → 우리 2~3회는 곡선의 가파른 초반 구간
- 지연: 병렬화 가능하고 집계 시간은 샘플 수에 비례하지 않음

| 항목 | 내용 |
|---|---|
| failure class | **A** |
| T-xxx | T-011 / T-012 (+T-031) |
| index rebuild | **NO** |
| 추가 API | abstention 시에만 +2회 |
| 구현 난이도 | **낮음** (후보 리스트 순서만 바꿔 재호출) |
| 근거 강도 | **상** (top conference main track + 이론 보장 + black-box 조건 일치) |
| ⚠️ 차이 | 논문은 **랭킹**을 Kemeny 집계. 우리는 **binary set**(citedDocuments)만 받으므로 union 또는 vote만 가능 |

### P5. Batched Self-Consistency Improves LLM Relevance Assessment and Ranking

`aclanthology.org/2025.emnlp-main.1661` · arXiv 2505.12570 · **EMNLP 2025 main (peer-reviewed)**
Korikov, Du, Sanner, Rekabsaz

우리 상황(한 번의 호출에 여러 passage → 관련성 판정)과 **가장 근접한 셋업**.
GPT-4o / Claude Sonnet 3 / Amazon Nova Pro, 3개 데이터셋.

Table 2 (AUC-PR, m=1 → m=15):

| 설정 | Legal | DL-19 | Covid |
|---|---|---|---|
| one-by-one PW (m=1→15) | 32 → 41 | 39 → 52 | 70 → 78 |
| **shallow 30건, 전체 1배치 + 순서셔플** | 30 → **45** | 37 → **58** | 69 → **80** |
| shallow 30건, 10건씩 3분할(STB) | 31 → 46 | 39 → 57 | 69 → 80 |
| deep 90건, 전체 1배치 | 16 → 26 | 22 → 48 | 52 → 67 |
| **deep 90건, 30건씩 3분할** | **20 → 36** | 29→52 | 60 → 75 |

**핵심 판독 — E1 수정 근거**:
- **shallow(30건)에서는 전체 1배치와 분할이 사실상 동률.** 분할 이득은 deep(90건)에서만 크다.
  **우리 K=20은 shallow 영역이므로 쪼갤 이유가 없다.**
- 이 논문의 주장 자체가 "여러 passage를 **함께** 봐야 판정 품질이 올라간다"이다.
  분할은 그 이점을 절반 버린다.
- m을 올리면 모든 방법이 개선되지만 **batch permutation/composition을 쓰는 쪽이 더 빠르게** 개선된다.

### P6. Inference Scaling for Bridging Retrieval and Augmented Generation (MoI)

`aclanthology.org/2025.findings-naacl.409` · **NAACL 2025 Findings (peer-reviewed)**

**generator bias** — 검색 결과를 개선해도 최종 출력이 나빠질 수 있다 — 를
**retrieved context의 순열을 바꿔 여러 번 호출하고 집계**해 완화. MS MARCO ROUGE-L /
HotpotQA EM **약 +7점**. 검색기 prior를 써서 필요한 순열 수를 줄이는 방법도 제시.

→ **같은 order-bias가 리랭킹 단계뿐 아니라 생성 단계에도 있다.** 우리 파이프라인에서는
`rag_reasoning.py:307`의 `search_result` 배열 순서가 여기 해당한다.
현재 FAIL 8건에는 직접 해당 문항이 없어 **P3 후보로만 기록**한다([[61]] T-010류
evidence-utilization 실패가 재발하면 첫 번째로 꺼낼 카드).

### P7. GenQREnsemble: Zero-Shot LLM Ensemble Prompting for Generative Query Reformulation

`arxiv.org/abs/2404.03746` · **ECIR 2024 (peer-reviewed, Springer)** · Dhole & Agichtein

zero-shot 지시문의 **paraphrase 여러 개**로 서로 다른 키워드 집합을 생성해 앙상블.
4개 IR 벤치마크에서 이전 zero-shot SOTA 대비 **nDCG@10 상대 +18%, MAP +24%**.

→ **P2(원 질문 융합)의 peer-reviewed 근거.** "질의 표현 하나에 걸지 말고 여러 개를 융합하라"가
ECIR 본회의 수준에서 검증됐다. 우리 최소형(원문 BM25 랭킹 1개 추가)은 이 앙상블의 n=2 축소판.

## 12. ⭐ E1 수정 → E1'

```
E1  (구안, §9): citedDocuments=0 → 후보 20건을 rank-interleave 2분할해 2회 재호출
E1' (수정안)  : citedDocuments=0 → 후보 20건 전체를 순서만 바꿔 2회 재호출
                (① 역순  ② interleave 셔플 — 고정 순열, 난수 시드 불필요)
                집계: 1차는 union. T-036 회귀 시 ≥2 vote로 강화
```

**왜 바꾸는가**
1. P5 Table 2 — K=20 규모(shallow)에서 분할의 이득이 **없다**. 분할 이득은 K≈90에서만 나타난다.
2. P5의 핵심 주장이 "함께 봐야 좋다"이므로 분할은 그 이점을 스스로 깎는다.
3. P4/P5/P6 세 편이 공통으로 지목하는 지배 요인은 **순서**다.
   ([[P1]] TS-SetRank의 분해와도 일치: b=10에서 순서 36% vs 구성 9%)
4. 구현이 더 단순하다 — 분할·재조립 로직이 없고 리스트 순서만 바꾼다.

**비용 차이(정직하게)**: 분할안은 입력 총량이 현행과 같았지만, E1'는 매 재호출이
20건 full이라 **입력 토큰이 2배**가 된다. 0건 호출 14회 × 2회 × 약 10k토큰 ×
1.25원/1k ≈ **+350원/게이트**. 여전히 무시 가능한 수준.

**논문과 우리의 차이(반드시 명시)**
- 논문들은 **점수 평균 / Kemeny 중심 랭킹**으로 집계한다. 우리는 리랭커가 binary set만
  주므로 **union 또는 vote**만 가능하다. union은 recall 최대·precision 최소다.
- 논문 수치는 m=15~20 기준이다. **우리 m=3(원본+2)에서 같은 폭을 기대하면 안 된다.**
  다만 P4가 "a few calls already help"를 명시했으므로 부분 효과는 기대 가능하다.

**안전 게이트(강화)**: ACM Computing Surveys 2025(*Towards Trustworthy RAG*)는
*"diversity ... can introduce noisy passages that hurt reliability"* 를 지적한다.
[[60]]의 T-036 회귀와 P2(*Drowning in Documents*)의 phantom hit이 같은 현상이다.
→ **T-036이 SAFE_FALLBACK을 잃으면 union을 버리고 ≥2 vote로 내린다. vote로도 안 되면 폐기.**

## 13. P1 / P2 결론 변화

| | 1차 조사 후 | 2차 조사 후 |
|---|---|---|
| P1 채택 여부 | 유지 | **유지, 근거 상향(preprint→top conference 3편)** |
| P1 설계 | batch 2분할 | **순서 permutation (E1')** |
| P1 최대 위협 | "[[25]]/[[30]]/[[54]]가 이미 기각한 것 아닌가" | **해소** — 논문이 동일 negative result를 재현하고, 실패 원인이 "동일 입력 재호출"임을 규명 |
| P2 채택 여부 | 2순위 | **2순위 유지, 근거 상향(ECIR 2024)** |
| P2 위험 | 38문항 후보 전체 변화 | **위험 확인** — 검색기는 사소한 질의 변형에도 크게 흔들린다(*Investigating the robustness of RAG at the query level*, 2025). 오프라인 시뮬레이션 선행 원칙 유지 |
| 신규 | — | **P3 (MoI, 생성단계 순열집계)** — 현재 FAIL엔 미해당, evidence-utilization 재발 시 사용 |

**결론을 뒤집는 근거는 나오지 않았다.** 방향은 그대로이고, 근거 등급이 오르고
설계 한 곳(분할 → 순열)이 교정됐다.

## 14. 2차 조사에서 검토했으나 채택하지 않은 것

| 논문 | venue | 미채택 사유 |
|---|---|---|
| REALM: Recursive Relevance Modeling | EMNLP 2025 main | LLM 상대점수를 Gaussian으로 모델링해 Bayesian 갱신 — **CLOVA는 점수를 반환하지 않는다**(binary set만) |
| Query Decomposition for RAG: Balancing Exploration-Exploitation | EACL 2026 long | bandit + 문서 단위 relevance feedback 필요. 우리 예산·기간에 과함. 단 **분해가 유효한 lever임을 뒷받침**하므로 [[65]]의 전면 NO-GO는 "프롬프트 개입 경로"로 한정 해석할 것 |
| DIVA (Diversify-Verify-Adapt) | NAACL 2025 long | "단일 검색은 모든 해석을 못 담는다"는 진단은 T-014와 정확히 일치하나, 프레임워크 전체가 추가 LLM 호출 다수를 요구 |
| Corrective RAG (CRAG) | arXiv 2401.15884 (742 cit.) | "retrieval 품질 평가 → 교정 행동" 아키텍처는 E1'와 동형이지만, 웹 검색 폴백 등 우리 규정상 쓸 수 없는 교정 수단이 핵심 |

## 15. 2차 조사 검색 기록 (재현용)

```
ACL Anthology
  permutation self-consistency listwise ranking
  query decomposition multi-aspect coverage retrieval augmented generation
  LLM relevance judgment false negatives missed relevant passages reranking
  ensemble of query reformulations rank fusion improves recall zero-shot retrieval

Google Scholar (계정 불필요, CAPTCHA 없음)
  GenQREnsemble zero-shot LLM ensemble prompting generative query reformulation
  when query rewriting hurts retrieval augmented generation degradation robustness (as_ylo=2024)

Semantic Scholar Graph API → 429 (공유 rate limit), 미사용
```
