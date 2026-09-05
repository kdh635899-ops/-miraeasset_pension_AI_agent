# 의사결정 요약

현재 유효한 설계 상태만 추린 요약. 상세 근거·실측 데이터는 각 항목 뒤의 원본 번호로
`docs/decisions.md`(append-only 원장, 번호 불변)에서 찾을 것.

## 아키텍처

* 멀티에이전트 미채택, 단일 파이프라인 + 역할별 모듈 → #1
* 인덱스 이원화 (안내문서 / 투자설명서) → #2
* 투자설명서 5축 구조화 테이블을 텍스트 인덱스와 별도로 유지 → #3
* 하이브리드 검색(BM25+벡터, RRF k=60) + Kiwi 도메인 사전 + FAISS + CLOVA Embedding V2 → #7, #8, #9, #10
* **P2 raw-question RRF fusion** → #70 채택. `hybrid_search(..., extra_bm25_queries=[원문질문])`로 **사용자 원문 질문의 BM25 랭킹을 1개 더 융합**한다(BM25는 로컬이라 추가 API 호출 0회). 모델의 tool 질의가 사용자의 하위질문을 놓치면 정답 청크가 후보에 아예 못 들어오는 문제(T-014) 대응. ⭐ **효과 경로가 후보 집합만이 아니다** — 후보 순서가 바뀌면 리랭커 `suggestedQueries`가 바뀌고, 그게 `pipeline.py:125`를 타고 모델의 **다음 tool 질의**를 바꾼다(T-031 회복의 실제 경로). top-20 고정이라 평균 3.2건이 밀려나므로 인덱스·질의 분포가 바뀌면 이탈 재검증 필요
* `lookup_fund`(정확 매칭)를 `search_product`(의미 검색)와 분리 신설, match_type/query_span/conflict_with로 충돌 랭킹 → #20, #22
* RAG Reasoning에 "답변 전용 라운드"(`_finalize_answer`, tool_choice=none) 도입 — tool-call 소진/근거 확보 후 빈 답변 통합 처리 → #33

## 데이터 사실

* 6축 → 5축 축소, AUM은 데이터셋에 부재(0/100) → #4
* 위치 기반 파싱 금지, 전체 텍스트 패턴매칭만 유효(94/100 vs 45/100) → #6
* docx 청킹은 `run.bold` 휴리스틱 사용(Heading 스타일 0개) → #5
* 5축 최종 도달점: 위험등급 99, 상품분류 96, 총보수 82, 클래스 완전18+부분72, 수익률 완전47+부분29 → #18
* fund_name은 폴백 체인(summary_anchor/fallback_1/fallback_2)으로 100/100 확보 → #21
* 안내문서 내 "종합과세 기준금액" 1,200만원/1,500만원 혼재(문서 vintage 차이 추정, 미확정) → #31
* 원문 산술오류(148만5천만원 오타)는 원문 보존 + 태그 밖 계산근거 부기. 주최측도 "팀 설계판단 영역"으로 확인 → #12, #13, #26

## 검증 계층

* L0(빈 답변) / L1(산술 재계산) / L1.5(잘림 감지 + 재시도 1회) / L2(인용 태그 ⊆ citedDocuments) → #13, #19, #24
* finalize(답변 전용 라운드)는 verify가 아닌 generation 계층에서 처리 — 검증은 텍스트를 만들지 않는다는 불변식 유지 → #33, #48
* malformed citation deterministic 복구 **3종**: XML속성형·`>`누락형(#29, #30) + **literal_placeholder(#62)**. 셋 다 allowlist 정확일치가 전제. literal_placeholder는 #30에서 "다중 인용 시 경계 모호"로 제외됐으나 T-020 실측 원문(8/27·8/31 재현)으로 경계 규칙이 확정됨 — **근거 문장은 다음 `</doc>` 또는 다음 `<doc>` 중 먼저 나오는 쪽에서 끝난다** → #62
* **E1' 순열 재질의** → #68 채택. 리랭커 `citedDocuments`가 **0건일 때만** 동일 후보 20개의 순서만 바꿔(reverse·odd-even) 2회 추가 호출하고 세 호출의 `citedDocuments`를 **Union**한다. 후보 집합은 절대 바뀌지 않고, Union에 들어가는 것은 리랭커가 실제 반환한 것뿐이라 allowlist 불변식(#19·#60)이 유지된다. `permutation_recovery=False`로 끌 수 있음. **Vote≥2는 NO-GO**(회복분이 전부 단일 순열에서만 나와 2표 후보 0건)
* ⭐ **`citedDocuments=0`은 단일 실패 모드가 아니다** → #68. **(a) 명시적 abstention**("정보가 제공되지 않습니다" + 태그 0개)과 **(b) 태그 없는 실질 답변**(정답 본문을 완전히 서술하고도 태그 0개, #48·#49의 `finalize_omission`이 리랭커 계층에서 재현)으로 갈린다. 순열은 (b)만 고치고 (a)는 뚫지 못했다 — **리랭커 0건 진단 시 `raw_answer_text` 확인이 필수**이며, 둘을 하나의 결함으로 묶어 처방하지 말 것
* **답변 정형화는 검증 이후 코드가 담당**(모델 순응도에 의존하지 않음) → #63, #64. 조건부 추천 질의에 §3 ①전제조건·④확인항목 부착(#63), `rank_funds` 사용 시 정렬 축 커버리지 한계 고지 부착(#64). 둘 다 L2 통과 후 실행해 승인된 태그 집합을 건드리지 않고, SAFE_FALLBACK에는 붙이지 않는다
* ⚠️ **`_LIMIT_KEYWORDS`(`aggregate_testset.py:83`)는 benchmark 계측 결함** → #67. `answer_with_limit` 6문항(T-008/021/023/028/029/034)의 판정이 어휘 정확일치라 **양방향으로 틀린다** — 패러프레이즈된 정당한 한계 고지를 FAIL로, 사실과 다른 "확인할 수 없습니다"를 PASS로 찍는다. 과거 리포트와의 비교가능성 때문에 로직은 건드리지 않되, **`answer_with_limit` 문항의 판정 변화는 반드시 답변 원문을 읽고 귀속할 것**
* 🔴 `tagged_ids=∅ → L2 통과`는 임시 정책 — 실측 4건(T-001/003/027/029) 전부 내용이 정확·정책부합이라 폐기 시 순손실, 당장 변경하지 않음 → #49. **#72에서 이 정책의 첫 실측 피해 확인**: blind20 B20-16(국민연금 수령액, 코퍼스 부재)에서 태그 0건 자유서술이 L2를 통과하며 **"월평균 약 95만 원"이라는 근거 없는 수치**를 내보냈다. #49의 "실측상 무해" 근거가 더 이상 무조건 성립하지 않는다 — 다만 처방은 여전히 단순 차단이 아니다(정당한 한계 고지·역질문도 태그 0건이다). Future Work 1순위이며 **정식 38문항 게이트 없이 채택 금지**
* formal(비어있지 않음) vs substantive(coarse, 실질 충족) 지표 분리, retrieved/cited 커버리지 분리 측정 → #42, #44, #46
* `expected_source_all_of` 도입 — any_of만으로는 복합질의 하위요구사항 부분누락(T-012류)이 은폐됨 → #45
* **benchmark 이중 추적(original / adjudicated)** → #61. `tests/testset.jsonl`(원본, 수정 금지) / `tests/testset_v2.jsonl`(adjudication 반영). `aggregate_testset.py`가 둘 다 집계해 리포트 상단에 비교표를 내고 상세 집계는 항상 original 기준. **accuracy 보고 시 두 수치를 항상 함께 제시하며, 내부 v2 점수를 외부 평가 예측으로 쓰지 않는다.**

## 기각·보류된 접근 (근거 없이 반복 금지)

* citation 형식 명시 지시(id 형태 변경, system 메시지 추가) → #27, #28 / NO-GO: 실측상 invalid_citation 악화(62.5%→75%, 0%→75%)
* 재시도(resampling)로 malformed citation 복구 → #25, #30 / NO-GO: 동일 messages 재샘플링 0/8 복구
* seed 고정 → #38 / NO-GO: 변동성 감소 근거 없음(역전 사례 존재)
* Dynamic Stopping(hard cap 확장) → #39(최초 GO, 복합질의 한정) → #40, #41 / NO-GO로 최종 정정(지표 혼동·원인 오분류 확인)
* ~~literal_placeholder 복구~~ → #29, #30 NO-GO였으나 **#62에서 채택** — 기각 사유였던 경계 모호성이 실측 구조로 해소됨(위 검증 계층 참조)
* 조건부 추천을 **prompt로 지시**하기 → #59 NO-GO. 같은 목표를 **코드 부착**으로 달성 → #63 채택. 메커니즘이 다르므로 #59의 NO-GO는 프롬프트 경로에만 유효
* 복합질의 **쿼리 분해 개입** → #65 / NO-GO: 저장 로그 전수 대조 결과 "미분해"가 실패의 필요조건도 충분조건도 아님(미분해 7건 중 PASS 3건, T-012는 3개로 분해하고도 실패). 통과 중인 문항까지 흔들 위험만 큼
* **non-engagement(tool call 0 + 빈 답변)에 검색 강제** → #67 / NO-GO: 해당 분기(`rag_reasoning.py:204`)는 버그 경로가 아니라 **도메인 밖 질의(T-035)가 4/4 실행에서 정답을 내는 유일한 정상 종료 경로**다. in-domain 게이트를 만들 수단도 없다(`guard_input`은 인젝션 패턴만 봄 → 트리거 조건 1이 항상 참). T-036은 8/31에 혼자 이 분기를 벗어나 검색했다가 실제로 미충족 판정을 받았다 — #60 revert와 동일 메커니즘의 **실측 증거**. `lookup_fund` 정확매칭 우회안도 기각(T-023 질의 원문 0건 / T-036 무관 1건)
* toolChoice 가설 A(none/auto) → #50 / PENDING: 429·표본부족으로 판정 보류, 재실험 설계만 완료(#51), 미실행
* 조건부 추천 정책(§2-마) system 메시지 주입 → #59 / NO-GO: 목표 효과("?" 역질문) 8회 중 0회, 무관 문항(T-025) 회귀 신호(n=1)
* **리랭커 순열 aggregation을 Vote≥2로 하기** → #68 / NO-GO: 회복된 후보가 전부 단일 순열(reverse)에서만 나와 3회 중 2표를 받은 후보가 **한 건도 없다**. A0 대비 순증 0이고 Union이 회복한 근거를 오히려 버린다. Union만 채택
* **E1 원안(20 → 10+10 split → rerank twice)** → #68 / 미실행·폐기: 후보 집합이 호출마다 달라져 "순서 효과"와 "후보 감소 효과"가 섞인다. 전체 20개 유지 + 순서만 변경(E1')으로 대체
* 리랭커 citedDocuments=0건 폴백("hybrid 후보 있으면 top-3 노출") → #58 채택 → **#60 revert**: 정식 38문항 재실행에서 순증 0(T-012 +1, T-036 -1), T-036 회귀가 도메인 밖 질의에 무관 근거로 hedging 답변을 만드는 안전성 위반이라 되돌림. 재시도하려면 "hybrid 존재만"이 아닌 관련성 임계값이 필요(#60)

## 미해결

* finalize_omission(무태그 답변, [A][C] 경로 100% 집중) → #48, #49, 배포 후 toolChoice 구조실험(#51) 재검토 대상
* 복합질의 하위요구사항 부분누락(쿼리 분해 문제, T-011/T-012) — **T-011과 T-012는 동일 원인이 아님** → #40, #48, **#52로 재정리: T-011은 이번 실행 1건 한정 query_formulation 판정(일반 HCX 메커니즘으로 확정된 것 아님) · T-012 round1·2는 reranker 출력(citedDocuments) 0건이 로그로 직접 확인되어 `reranker_drop`으로 재분류(구 `queried_zero` 정정, raw candidate에는 doc55 존재) · T-012 round3은 `requirement_not_queried`.** **#53으로 청크 단위 확정: doc55의 "의무이전" 청크(#c1/#c11/#c19/#c21, 원문 대조로 관련성 확인)가 raw candidate뿐 아니라 reranker input에도 실제로 도달했음을 확인(dropped_count=0, pipeline.py에 RRF 이후 별도 merge/slicing 단계 없음) → 판정 (c) 확정(관련 청크가 reranker input에 있었는데도 output 0건). 핵심 결론: retrieval은 근거를 확보했고 reranker input에도 전달됐으나 output에서 사라졌다 — 이 두 라운드에 한해 청킹/retrieval을 뜯어고칠 이유는 없다. 같은 실행 round3(doc41 포함 5건 인용 성공)과의 대조는 "결합형 질의 → 항상 0건"이라는 결정론적 설명의 반례일 뿐, HCX 비결정성상 결합형 질의가 확률적 요인인지까지는 판단 불가 — 내부 원인은 리랭커가 reasoning을 반환하지 않아 로그만으로 확정 불가(가설: max_tokens=1024 출력절단, 미검증).** **#54로 1024측 실측: historical payload 재현 4/4 동일 출력(`output_tokens=90`, 상한 1024와 934 토큰 차이, 문장 정상 종결, 인용 태그 자체가 미생성) — output-cap truncation 가설은 이번 관찰과 부합하지 않는 방향의 강한 보조 증거 확보(단, `finish_reason` 미확인으로 기각 단정은 아님). maxTokens parameter-effect 가설은 4095 조건 429로 표본 0건이라 판정 보류(미검증) 유지. 동일 payload+maxTokens=1024 조건에서 4/4 재현성 확보(단, HCX 결정론 일반화는 금지).** **#55로 4095측 실측 완료: 4095 조건 3회 전부 citedDocuments=0건, output_tokens=90, 생성 텍스트가 1024 조건과 바이트 단위로 동일 → 이 frozen payload·이 표본(1024 4회+4095 3회)에서는 maxTokens parameter-effect 가설을 지지하는 근거 없음(일반화 금지, 표본 3회 한계 명시). production `max_tokens=1024` 기본값은 이번 라운드에서 변경하지 않음.** 국소 수정 0건(원인 미특정으로 "명백한 버그" 조건 불성립). 원인이 서로 다른 계층(쿼리 작성 vs reranker candidate 보존)이라 tool-description 단일 처방으로 묶지 않음 — 아래 우선순위 1·2로 분리
* literal_placeholder 재발(T-020, 기존 한계) → #25, #29, #30, #48, 새 결함 아님·미해결 유지
* 검색 0건: non-engagement(T-031)와 집계 기능 부재(T-034, "전체 중 최고"는 스펙 밖) → #47, 국소 수정 없음
* toolChoice 가설 A 재실험(#51 스크립트만 작성, 미실행) → 배포 후 실행 대상
* `thinking_content` 라운드별 미보존(마지막 값만 덮어써 저장, `rag_reasoning.py:176`) → #52, 진단 인프라 한계로 식별, 배포 후 로깅 개선 후보(우선순위 낮음 — 진단 능력 개선이지 직접적 정확도 개선은 아님)

### benchmark 측정 교정 결과 (#61, 20260827 결과 재집계 · API 0회)

* FAIL 5문항(T-002/005/009/010/014)의 대체 근거 문서를 원문 대조로 blind adjudication → **5건 전부 정당**(T-002 `doc14.pdf` / T-005 `doc27.pdf` / T-009 `doc51.docx` / T-010 `doc38.docx`·`doc39.docx`·`doc5.pdf` / T-014 `doc29.xlsx`). **benchmark가 실제로 과소평가하고 있었다**
* 단, source가 정당해도 answer가 부족하면 substantive FAIL 유지 — **T-014는 실질 오답**(미지정 시 "사전에 지정한 디폴트옵션으로 자동매수"라 답, 정답은 대기성자금/현금성자산), **T-010은 연령별 차등 누락**
* substantive: original 25/38(65.8%) / adjudicated coarse 30/38(78.9%) / **내용 검토 반영 28/38(73.7%)** — 세 수치를 섞어 인용하지 말 것
* 갱신된 substantive FAIL(내용 기준 10건): T-008, T-010, T-011, T-012, T-014, T-020, T-024, T-031, T-032, T-034
* **35/38까지 필요한 순증(original 기준) = 10문항.** adjudication은 순증에 포함하지 않는다(측정 교정이지 개선이 아님)

### 현재 accuracy accounting (20260901 정식 게이트 + #67 재귀속)

| 지표 | 8/27 baseline | 9/1 게이트 | 9/2 게이트(E1') | **9/2 최종(E1'+P2)** |
|---|---:|---:|---:|---:|
| original coarse substantive | 25/38 = 65.8% | 28/38 = 73.7% | 27/38 (**2건 429 미측정**) | **29/38 = 76.3%** |
| adjudicated coarse | 30/38 | 31/38 | 31/36 | **32/38** |
| **adjudicated substantive(내용 검토 반영)** | 28/38 = 73.7% | 30/38 = 78.9% | — (미측정 2건으로 산출 불가) | **31/38 = 81.6%** |
| cited_source_coverage | — | 17/30 = 56.7% | 17/29 | **19/30 = 63.3%** |

* ✅ **최종 게이트는 38/38 전부 정상 측정**(#70). `--pace` 적용으로 **429 0건**. T-004 1건이 400 Bad Request로 실패했으나 단독 재실행에서 통과 → 일과성, 동일 결과표에 병합
* **최종 순증 +1의 내역**: **T-031 +1(P2 직접, `suggestedQueries` 경로)** / **T-002 +1(#66 라이브 재확인, P2 무관)** / **T-009 −1(HCX 변동 — `truncated` → SAFE_FALLBACK, 검색 문제 아님)**
* ⚠️ **T-014는 coarse만 올랐다** — P2가 검색·인용은 고쳤으나(`doc55.docx` 인용 획득) 답변 본문이 #61이 지적한 오답("사전에 지정한 디폴트옵션으로 자동매수", 정답은 대기성자금/현금성자산)을 그대로 반복 → **substantive FAIL 유지**. coarse 상승을 실질 회복으로 인용하지 말 것
* 🔴 **T-014 종료 → #71 NO-GO, production 변경 0건.** frozen payload(`tests/frozen_t014_generation_20260902.json`)로 retrieval·리랭커 재실행 없이 generation만 5회 재생: **5/5 전부 오답 주장 포함**. 순열(gold-first/reverse)은 정답 사실의 *등장*만 3/3으로 안정화시켰을 뿐 틀린 결론 문장은 한 번도 못 지웠다 → **Case 3 systematic evidence-utilization bias**. 근거가 모순인 게 아니라 **인접 조건절 붕괴**다: `doc32.pdf#c5`("**부담금투자비율** 미등록 → 사전에 **지정한** 디폴트옵션 자동매수" = 지정한 사람 케이스)를 `doc55.docx#c2`("투자비율 미등록 **및 디폴트옵션 미지정** → 현금성자산" = 질문자 케이스)로 일반화한다. T-014 전용이 안 되는 결정론적 규칙이 없어 NO-GO → full gate 재실행 안 함, accuracy 31/38 유지, **T-014 연구 종료**
* 🔴 **정정(#71): 연구노트 §1-2가 지목한 T-014 정답 청크 `doc29.xlsx#c24`는 generation에 도달한 적이 없다** — 하이브리드 17위까지만 오르고 리랭커가 인용하지 않았다. generation에 실제로 간 정답 근거는 `doc55.docx#c2` 하나뿐이며 tool 결과 **7건 중 7번째**에 놓였다
* 🟡 **부수 관측(#71, 수정 안 함)**: `cited_chunks()`(`retrieve/rerank.py:157`)가 리랭커 순위를 버리고 **하이브리드 순위순**으로 tool 결과를 만든다(T-014 정답 근거는 리랭커 2/7위 → 모델에겐 7/7). 일반적 개선 여지는 있으나 실험상 T-014를 못 고치고, retrieval 불가침·accuracy 종료(#70)에 저촉되며 채택 시 full 38 gate가 전제 → **별도 지시 없이 착수 금지**
* ⚠️ **T-012의 "충족→미충족"은 9/2 E1' 게이트 대비 수치다.** 9/1 baseline에서도 `cited_files=[]` 미충족이었으므로 baseline 대비 변화 없음 → 회귀로 계산하지 말 것
* **E1' 이번 게이트 직접 순증 0** — 순열 11스텝 발동 / 2스텝 회복(둘 다 T-011, 5건·4건)이나 T-011은 답변 계층에서 실패. E1' retain 근거는 **T-036 안전성**(순열 5스텝 전부 0건, SAFE_FALLBACK 유지)과 #68의 T-012 회복 기록
* 🔴 **accuracy 작업 종료(#70)** — 새 후보(논문 조사·m=5/m=10·새 리랭커·청킹/임베딩 교체·새 폴백·프롬프트 튜닝) 시작 금지. 다음 단계는 **deployment / E2E / 제출 안정화**. 명백한 production-breaking bug만 별도 처리

* ⚠️ **9/2 게이트는 T-011·T-036이 429로 미측정이라 38문항 수치를 9/1과 직접 비교할 수 없다.** 측정된 **공통 36문항 기준 27/36 → 27/36(순증 0)**이며, 내역은 **T-012 +1(E1' 귀속, 순열 발동 확인) / T-021 −1(non-engagement #67, 순열 미발동으로 무관) / T-002 +1(HCX 변동, 순열 미발동)**이다 → #68. **총점 정체를 E1' 무효로 읽지 말 것** — E1' 귀속 순증은 +1
* ✅ ~~429 미해결(#68)~~ → **#69에서 근본원인 규명 + 테스트 하네스 해결**. 상한은 요청 수가 아니라 **60초당 토큰**이 먼저 걸린다(헤더 실측: reranker **45,000 tok/60s**, rag_reasoning **30,000 tok/60s**, embedding 40,000 tok/60s). 9/1 실측에서 **T-011 혼자 리랭커 50,370토큰**을 써 상한을 넘겼다 — 문항 1건이 창을 혼자 넘기므로 **문항 간 sleep으로는 원리적으로 못 막고**, `post_with_retry` 백오프(최대 3초)도 60초 창을 못 넘긴다. → #68이 적은 "백오프 상향"은 **처방이 틀렸다**. 필요한 것은 재시도가 아니라 pacing. `scripts/run_testset.py --pace`(`_TokenPacer`, 60초 슬라이딩 창·상한 80%)로 해결했고 **production 재시도 정책은 한 줄도 바꾸지 않았다**
* ✅ ~~production에는 pacing이 없다(#69, #70)~~ → **#71에서 해결.** `_TokenPacer`를 하네스(`--pace`)에서 **중앙 transport(`src/clova/client.py`)로 이동** — 하네스와 production이 같은 limiter를 쓴다(하네스 중복 약 120줄 삭제). `post_with_retry(..., stage=)`가 호출 직전 60초 창을 확인해 pacing하고, 429 시 **`Retry-After` 우선** → 없으면 창 기준(상한 30초). 롤백 `CLOVA_PACING=off`. 새 dependency 0개. `run_pipeline()`이 `reset_usage()` 옆에서 `start_request()`만 호출하고 **sleep은 전부 client.py에 있다**
* 🔴 **#71의 핵심 발견 — pacing만 넣으면 오히려 나빠지는 문항이 있다.** T-036 실측이 **413.7초**로 평가 타임아웃 300초를 초과했다(리랭커 21회·209,628토큰 — E1'이 0건 스텝 7개에서 3배 발동. 45,000 tok/60s 상한에서 **어떤 pacing으로도 최소 280초** 필요 = 물리적 한계, pacer 버그 아님). pacing이 없던 때는 같은 문항이 429로 **빨리 죽어** SAFE_FALLBACK(= T-036의 정답, #69 SAFETY PASS)을 제때 냈다 → **"느린 성공"이 "타임아웃 무응답"으로 악화**. → **요청 단위 pacing 예산 180초**(`CLOVA_PACING_BUDGET`) 도입: 예산 초과 시 대기를 멈추고 그대로 호출, 429면 재시도 없이 즉시 실패시켜 `main.py`가 SAFE_FALLBACK을 타임아웃 전에 반환한다. **느리게 맞히는 것보다 제때 안전 응답**
* ✅ **#71 신뢰성 실측**: heavy T-036 413.7초 → **185.6초**(SAFE_FALLBACK 정상·스키마 동일) / 순차 3건 총 134.3초(28.9·72.4·33.1) **429 0건** / 순차 4건 **429 0건**·E1' 회복 로그 확인 / light는 빈 창 즉시 통과 / runaway retry 없음. accuracy 로직(E1'·P2·retrieval·prompt·maxTokens·toolChoice·SAFE_FALLBACK·L0~L2·citation 복구·answer schema) **전부 불변**
* ⚠️ **#71 한계**: limiter가 **프로세스 로컬** → `Dockerfile` CMD에 `--workers 1`을 명시 고정(기본값과 동일, 동작 변화 없음). 워커를 늘리면 쿼터 보호 불가. 다음 호출 토큰 추정에 **관측 최대치(peak)**를 써 보수적. 180초 예산은 튜닝 상수(평가 환경 지연이 크면 조정). 예산 소진 경로는 답변 품질이 아니라 안전 응답으로 종료된다. T-036류의 E1' 3배 발동 비용을 줄이는 것은 accuracy 로직 변경이라 하지 않았다

* **production 변경에 귀속되는 순증: +2** (T-020 = #62 `literal_placeholder` / T-032 = #63 스캐폴드). **#66의 "+3"에서 T-034를 뺀 값** — #67 audit 결과 T-034의 판정 반전은 `_LIMIT_KEYWORDS` artifact + #63만으로도 발생하므로 #64에 귀속 불가(판정 C)
* benchmark/evaluator correction: T-005·T-010·T-014(#61 adjudication), T-034 8/31 FAIL(#67 어휘게이트 artifact)
* HCX 회차 변동: ↑ T-009·T-010 / ↓ T-002·T-012·T-023 (셋 다 본 라운드 변경과 인과 없음이 로그로 확정)
* **현재 substantive FAIL 7건**(#70 최종 게이트): T-008, T-009, T-011, T-012, T-014, T-023, T-024 — 실패 계층은 각각 **데이터 부재+계측(T-008) / 출력 잘림(T-009) / 답변 계층(T-011) / reranker abstention(T-012) / evidence utilization(T-014) / 데이터 부재(T-023) / 스키마 예외+잘림(T-024)**. 검색·리랭커 계층으로 더 풀 수 있는 것은 T-012 하나뿐이고 그것도 #68에서 순열로 뚫리지 않음이 확인됐다
* **35/38까지 필요한 순증 = +4** (adjudicated 기준). T-002는 #70 최종 게이트에서 **라이브 재확인 완료**(#66 효과 확인)
* ~~**#67 결론: 현재 코드에 남은 안전한 deterministic lever 없음**~~ — **#68에서 부분 정정**. reranker_drop 계열에 남아 있던 lever가 하나 있었다: 후보 집합을 그대로 두고 **순서만 바꾸는 것**. T-012가 이 경로로 회복됐고 T-011은 근거까지 회복됐다. 나머지 사유(데이터 부재 / 3층 동시수정 / evidence utilization)는 그대로 유효하다. 단 #68은 결정론적 개입이 아니다 — HCX 비결정성에 그대로 노출되며 표본 n=1이다

### 다음 작업 우선순위 (#60 갱신, #61 반영)

1. ~~T-012 reranker 0건 폴백~~ — **채택 후 revert(#58→#60)**: targeted regression(소표본)은 통과했으나 정식 38문항 재실행에서 T-036(도메인 밖) 안전성 회귀를 유발, 순증 0으로 확인돼 되돌림. 재시도하려면 "hybrid 존재만"이 아닌 관련성 임계값 등 더 좁은 조건이 필요(#60).
2. ~~조건부 추천 정책 system 메시지~~ — **NO-GO(#59)**: 목표 효과 0/8, T-025 회귀 신호. 문구 재튜닝 반복 금지, 카테고리 자체를 이번 라운드 후보에서 제외.
> 🔴 **#70으로 accuracy 개선 작업 종료.** 아래 1'~5는 **더 이상 착수하지 않는다** — 기록으로만 남긴다.
> 다음 단계는 **deployment / E2E / 제출 안정화**다.

0. ✅ ~~429 완화 후 T-011·T-036 포함 정식 재측정~~ — **#69 완료.** T-036 SAFETY PASS로 E1' RETAIN 확정, T-011은 미충족(답변 계층).
1'. **T-011 — 근거는 회복됐고 답변 계층이 남았다** → #68. E1'로 `doc20/doc27/doc39/doc51` 확보 + 태그 4건 + `all_of` 충족까지 갔으나 답변이 **인용 블록 나열**이고 역질문이 없다. 조건부 스캐폴드(#63)는 `is_selection_query()`가 **상품 추천 질의 전용**이라 세제·절차형 조건부 질의에 설계상 닿지 않는다. #61 우선순위 5(확보한 근거를 답변이 활용하지 못하는 계층)와 같은 층 — retrieval/reranker 개입으로 더 풀 문제가 아니다.
2'. ✅ ~~P2 — raw-question RRF fusion~~ — **#70 완료·채택.** 오프라인 시뮬레이션(충실도 28/28) GO → production 구현 → production이 시뮬레이션과 28/28 일치 확인 → 최종 게이트. **T-031 회복 +1**(단, 회복 경로는 예상했던 "후보 집합"이 아니라 `suggestedQueries` 변화였다). T-014는 coarse만 회복.
3. **T-011 query decomposition A/B** — T-012와 별도 문제로 다룰 것(원인 계층이 다름). tool description 개입은 소규모 실험(#51 payload-capture 방식) 전제, 실측 없이 채택 금지. `run_rag_reasoning(system_prompt=...)` 배선은 #59에서 이미 완료돼 재사용 가능.
4. **`thinking_content` 라운드별 보존** — 진단 능력 개선이지 직접적 정확도 개선은 아님, 우선순위 낮음.
5. **T-014 / T-010 — #61에서 새로 확정된 실제 실패**. 둘 다 근거는 검색·확보됐는데 답변이 그걸 안 썼다(T-014는 `doc29.xlsx`가 `cited_source_files`에 있는데 `doc32.pdf`만 인용해 오답, T-010은 `doc38.docx`의 연령별 표 대신 감면율 부분만 사용). "retrieval 실패"가 아니라 **확보한 근거 중 요구 사실을 담은 청크를 답변이 선택하지 못하는 문제** — [[52]]·[[53]]의 reranker_drop과는 다른 계층이니 묶지 말 것.

## 배포

* 기동 시점에 필수 환경변수 6개·인덱스 파일 8개 존재를 검증, 누락 시 fail-fast 종료(값은 로그에 남기지 않음) — 조용한 `.env` 누락이 200+SAFE_FALLBACK으로 감춰져 평가 중 전 문항 0점을 아무도 못 알아채는 상황 방지 → #56
* Dockerfile 베이스 이미지는 patch 버전까지 고정(`python:3.14.7-slim-bookworm`, Docker Hub 태그 실존 확인) — 제출물 재현성 → #57
* faiss-cpu/kiwipiepy/pymupdf는 abi3 manylinux wheel(3.14 전용 아님), numpy만 cp314 전용 wheel — "cp314 전용 wheel 전부 존재"는 부정확한 표현이었음, 결론(3.14 유지)엔 영향 없음 → #57
* **rate limit pacing은 `src/clova/client.py`에 상시 내장**(#71). 엔드포인트별 60초 토큰 창 + 요청당 180초 pacing 예산. 환경변수 `CLOVA_PACING=off`(롤백) / `CLOVA_PACING_BUDGET=180`(예산 조절). `Dockerfile` CMD는 `--workers 1` 고정 — limiter가 프로세스 로컬이라 워커를 늘리면 429가 재발한다
* `scripts/run_testset.py --pace`는 #71 이후 **no-op**(하위호환용). pacing이 production 경로에 상시 켜져 있어 하네스가 따로 설치할 것이 없다. `--selftest`는 client의 limiter를 API 0회로 점검한다

## 갱신 규칙

`decisions.md`에 새 결정이 추가되어 위 상태가 바뀌면 이 파일도 함께 갱신한다.
원본 decision 번호는 절대 재사용·재정리하지 않는다.
