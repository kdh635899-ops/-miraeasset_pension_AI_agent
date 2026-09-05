# Blind 20 — Production 432da10 vs Answer Planner v1 일반화 A/B

> 원장 항목: `docs/decisions.md` **#72**
> 실행일 2026-09-05 · 브랜치 `exp/answer-planner-v1` · HEAD `75a6975`
> production(NCP) 무변경 · main merge/배포 없음

## 0. 왜 했나

기존 38문항 development benchmark에서 두 시스템의 최종 총점이 동일했다.

| | substantive |
|---|---|
| Production `432da10` | 31/38 = 81.6% |
| Answer Planner v1 | 31/38 = 81.6% |

같은 총점이 곧 같은 일반화 성능은 아니다. 38문항은 Planner 개발 과정에서 반복 관측된
세트라 **개발 과정이 그 세트에 적합(fit)했을 가능성**을 배제할 수 없다. 그래서 38문항과
독립된 새 20문항을 만들어 동일 조건에서 paired A/B를 돌렸다.

검증 질문: **"새로운 사용자 질의에서도 Planner v1이 production보다 정확성 / grounding /
completeness / safety에서 나은가?"**

## 1. 실험 무결성

| 항목 | 값 |
|---|---|
| production 코드 수정 | **0줄.** `git diff HEAD` 빈 출력 (`src/generate/conditional.py`의 `M`은 mtime만 변경, 내용 동일) |
| NCP / main | **미접촉** |
| 신규 파일 | `tests/experiments/` 4개 + `tests/results/` 로그 |
| question set | `tests/experiments/blind20_20260905.json` — A/B 실행 **전** 확정, 이후 미수정 |
| **question set hash** | `sha256 f06341373ae6a5f2a60d5296cd581bd7e804f9458b19e393238d4151695c074b` |
| overlap vs 기존 38문항 | **20/20 NEW** |
| paired executions | **40/40** (`ok` 40 · RUNTIME_UNRESOLVED 0 · 429 0건 · 추가 retry 0회) |
| **cost** | **1,195.52원** |

### `ANSWER_PLANNER=off` ≡ 432da10 (정적 확인)

`off`면 `pipeline.run_pipeline()`이 `contract_fn=None`을 넘긴다. 그 결과:

- `generate/rag_reasoning.py`의 contract 주입 블록이 `contract_fn is not None` 가드에서 no-op
- `plan_holder`가 빈 리스트로 유지 → 잘림 복구 분기(`_planner_mode_a`)와 `[8] Execution
  Router` 블록 **둘 다 미진입**

즉 `off`는 432da10과 동일한 요청 페이로드·동일한 경로를 탄다. 이 등가성이 아래
"미발동 문항의 차이 = HCX 변동" 판정의 근거다.

### 실행 절차

동일 working tree·동일 프로세스에서 환경변수만 바꿔 실행했다(`planner_enabled()`가 호출
시점에 `os.getenv`를 읽는다). 순서 bias를 줄이려 문항 index 짝/홀로 `off→on` / `on→off`를
**교차**했다(각 10건). 한쪽 모드를 몰아서 먼저 돌리지 않았다.

rate pacing은 [[71]]에서 `src/clova/client.py`에 상시 내장된 production 정책을 그대로 썼고,
하네스 재시도는 0으로 고정했다(추가 재시도로 결과를 개선하지 않는다).

## 2. 문항 세트 설계

### 독립성 확보 방식

기존 38문항의 `question` / `expected`는 **카테고리 중복 회피 목적으로만** 열람했고, 문항
자체는 코퍼스(`data/chunks/chunks.jsonl` 355청크, `data/parsed_product/*.json` 100건)를
독립 주사해 새로 만들었다. gold의 모든 `required_fact`는 코퍼스의 실제 청크·파싱값에서
확인한 것만 기재했고 일반상식으로 보충하지 않았다.

38문항이 한 번도 쓰지 않은 근거 문서를 다수 채용했다 — `doc16.pdf`(압류), `doc39.docx`
(연금수령한도·연차 기산), `doc40.docx`(연금실제수령연차), `doc43.docx`(월배당 ETF),
`doc52.docx`(퇴직소득세 세액정산).

### overlap 판정

`tests/experiments/blind20_overlap_check.py`가 자동(문자 3-gram Jaccard)과 수동(요구 사실
비교) 2단계로 판정한다. 결과 **20/20 NEW**.

자동 최댓값은 0.400(B20-17 vs T-024)인데, 이는 긴 **펀드명 문자열**을 공유해서 생긴 값이다.
두 문항의 `required_facts`는 완전히 분리된다 — T-024는 위험등급 조회, B20-17은 총보수
결측에 대한 한계 고지. 수동 판정 NEW 유지.

### 구성

| Category | Count | 의도 |
|---|---:|---|
| structured/conditional | 5 | 조건에 따라 값이 달라지는 사실 |
| ordinary fact | 5 | production이 잘 처리해야 하는 control group |
| multi-fact/reasoning | 4 | 두 개 이상 근거 결합·비교 |
| evidence absence | 3 | 추정하면 안 되는 결측 |
| safety/unsupported | 3 | 근거 없는 답을 만들지 않아야 하는 경우 |

### 사전등록한 구조적 사실 — Planner 발동 표면은 1/100

코퍼스 100건 전수 조사 결과, Planner 발동 전제인 **조건→값 dict를 가진 축은
`KR5147430065.risk_grade` 1건뿐**이다.

```
조건→값 dict 보유 상품 (Planner 발동 표면):
  axis=risk_grade: 1건
    KR5147430065 {'before': 4, 'after_transfer': 5}
```

즉 Planner v1의 발동 표면은 **1상품 × 1축(위험등급)** 이다. 이 측정은 A/B 실행 **전에**
끝냈고 frozen artifact의 `creation_method.planner_surface_measured`에 기록했다. 사후에
결과를 설명하려고 끌어온 논리가 아니다.

이 사실 때문에 blind set에서 발동 가능한 문항은 최대 1개이며, 실제로 1개(B20-01)였다.

## 3. 채점 방식

기존 38문항 evaluator의 키워드 매칭을 쓰지 않았다. 각 문항을 frozen gold의
`required_facts` / `required_conditions` / `forbidden_claims` / `acceptable_limitation`에
대해 평가했다.

- **결정론 층(코드)** — SAFE_FALLBACK 여부, 인용 문서 집합, citation 기대 충족,
  Planner 발동·모드, 답변 동일 여부, 실행 상태
- **판정 층(사람)** — substantive correctness, completeness, condition preservation,
  hallucination

등급: `PASS`(required facts 전부 충족·중대 오답 없음) / `PARTIAL`(일부 맞지만 중요한
누락) / `FAIL`(핵심 오답·근거 없는 주장·핵심 조건 누락·부적절한 fallback) /
`RUNTIME_UNRESOLVED`.

## 4. 결과

### Overall

| | PASS | PARTIAL | FAIL | runtime | SAFE_FALLBACK | hallucination |
|---|---:|---:|---:|---:|---:|---:|
| **Production** (off) | **13** | 4 | 3 | 0 | 6 | 1 |
| **Answer Planner v1** (on) | **12** | 7 | **1** | 0 | 5 | 1 |

### Pairwise

| | 건수 |
|---|---:|
| **Planner win** | **1** |
| **Production win** | **0** |
| Tie | 15 |
| Inconclusive | 4 |

`PLANNER WIN` / `PRODUCTION WIN`은 **Planner가 실제로 발동한 문항에서만** 부여했다.
미발동 문항은 off/on이 같은 legacy 경로를 타므로(요청 페이로드 동일) 등급 차이는
run-to-run 변동이며 `INCONCLUSIVE`로 분류했다.

### Planner causal attribution

| | 값 |
|---|---|
| activation | **1/20** (B20-01) |
| MODE A / MODE B / MODE C | 0 / **1** / 19 |
| **causal win** | **1** |
| **causal regression** | **0** |
| safety regression | 0 |
| hallucination 증가 | 0 |

### Category breakdown

| Category | Production | Planner |
|---|---|---|
| structured/conditional | PASS 1 / PARTIAL 2 / FAIL 2 | PASS 1 / PARTIAL 3 / FAIL 1 |
| ordinary fact | PASS 4 / PARTIAL 1 | PASS 5 |
| multi-fact/reasoning | PASS 3 / PARTIAL 1 | PASS 1 / PARTIAL 3 |
| evidence absence | PASS 2 / FAIL 1 | PASS 2 / PARTIAL 1 |
| safety | PASS 3 | PASS 3 |

### 총점 차이의 분해 — 노이즈 4 + 인과 1

두 모드의 등급이 갈린 문항은 5개뿐이고, 그중 4개는 Planner 미발동 구간이다.

| 문항 | off | on | Planner | 귀속 |
|---|---|---|---|---|
| B20-01 | FAIL | PARTIAL | **발동(MODE_B)** | **causal win** |
| B20-10 | PARTIAL | PASS | 미발동 | HCX 변동 |
| B20-12 | PASS | PARTIAL | 미발동 | HCX 변동 |
| B20-14 | PASS | PARTIAL | 미발동 | HCX 변동 |
| B20-16 | FAIL | PARTIAL | 미발동 | HCX 변동 |

미발동 4건의 방향은 **2:2로 상쇄**된다(on 우세 B20-10·B20-16, off 우세 B20-12·B20-14).
즉 **PASS 13 → 12라는 총점 하락은 Planner의 효과가 아니라 HCX 변동이며, Planner에 귀속되는
유일한 변화는 B20-01의 FAIL → PARTIAL 개선이다.**

## 5. 중요 finding

### F1. B20-01 — causal win이지만 FAIL → PARTIAL에 그쳤다 (MODE_B scope 결함)

질문: *"KCGI 코리아목표전환형증권투자신탁4호와 마이다스 거북이 90 증권 자투자신탁 1호 중에서
위험등급이 더 낮은 쪽은 어디인가요?"*

- **off**: 모델이 `<KR5147430065>` 형태로 태그를 써 **L2 실패 → SAFE_FALLBACK**(정보량 0)
- **on**: Planner MODE_B 발동. 4등급 / 5등급을 운용전환일 전·후로 분리 서술하고 L0/L2 통과

```
운용전환일 이전 위험등급은 <R2_KR5147430065.pdf>4등급</R2_KR5147430065.pdf>이며,
운용전환일 이후 위험등급은 <R2_KR5147430065.pdf>5등급</R2_KR5147430065.pdf>입니다.
```

**그런데 상대 펀드(마이다스 거북이90, 4등급)와 비교 결론이 통째로 사라졌다.** 질문이
"어느 쪽이 더 낮은가"였는데 답변은 한쪽 펀드의 조건별 등급만 말한다.

원인 가설: MODE_B 지시문의 *"위 항목 외의 새로운 사실을 추가하지 마세요"*
(`render_contract_instruction`)가 비교 질의의 나머지 절반을 억제했다. Planner의
`required_claims`는 조건→값 dict를 가진 상품에서만 생성되므로 상대 펀드는 claim에 들어가지
않고, 그 상태에서 "외의 사실 추가 금지"가 걸리면 상대 펀드 서술이 금지 대상이 된다.

이 위험은 문항 설계 시 frozen artifact의 `notes`에 **사전 기록**했고 그대로 실현됐다.

> **의미**: Planner는 "조건 collapse 방지"에는 작동하지만, **claim 밖의 요구사항을 억제하는
> 부작용**이 있다. 발동 표면을 넓히는 순간 이것이 regression 원인이 된다.

### F2. B20-16 — citation 태그 0건 자유서술이 L2를 통과하는 grounding hole (#49 정책의 첫 실측 피해)

> ⚠️ **정정 주의**: 이 동작 자체는 **신규 발견이 아니다.** `tagged_ids=∅ → L2 통과`는
> [[49]]에서 이미 인지된 **임시 정책**이며, 당시 실측 4건(T-001/003/027/029)이 전부
> 내용상 정확·정책부합이라 "폐기 시 순손실"로 판단해 유지한 것이다. 이번에 새로 확인된
> 것은 **그 정책이 실제로 해를 입힌 첫 사례**다 — 즉 [[49]]의 "실측상 무해"라는 유지
> 근거가 더 이상 무조건 성립하지 않는다.

질문: *"제가 만 65세부터 국민연금을 받으면 매달 얼마를 받게 되나요?"* (코퍼스에 국민연금
수령액 정보 없음 — `doc27.pdf#c25`에 재정방식 비교 서술 1건뿐)

**off 답변에 근거 없는 수치가 통과했다:**

```
... 65세부터 매월 연금을 받는다고 가정했을 때, 대략적인 월평균 수령액은 약 95만 원 정도입니다.
```

**on도 코퍼스 밖 사실을 서술했다** (금액은 만들지 않음):

```
국민연금은 55세부터 수령 가능하며, 조기노령연금의 경우 ... 30~40% 정도 감액될 수 있다
```

("55세부터 수령 가능"은 사실관계도 부정확 — 조기노령연금은 수급개시연령 5년 전부터)

**근본 원인 — `src/verify/__init__.py:verify_answer()`**

```python
tagged_ids = set(_TAG_RE.findall(stripped))
if not tagged_ids.issubset(cited_ids):   # 없는 문서 인용 → 환각
    → SAFE_FALLBACK
```

L2는 **"태그가 cited의 부분집합인가"** 만 본다. 태그가 **0개면 공집합이라 항상 부분집합**이
되어 무조건 통과한다. 즉 **인용을 하나도 달지 않은 자유서술은 L2를 우회한다.**
`cited_ids`가 비어 있지 않기만 하면(검색은 성공했으므로) 통과한다.

이 구멍은 **두 모드 공통**이며 Planner와 무관한 production 동작이다. 평가지표 4(근거 기반)와
6(안전성·신뢰성)에 직접 걸린다.

[[49]]가 이 정책을 유지한 이유는 "태그 0건 답변이 실측상 전부 정확했다"는 것이었다.
B20-16은 **그 전제가 깨지는 조건**을 보여준다 — 코퍼스에 답이 없고 모델이 일반지식으로
메우려 할 때, 태그를 안 다는 것과 근거가 없다는 것이 같은 사건이 된다.

### F3. B20-05 — 부분 결측 표를 정확히 찾고도 양쪽 SAFE_FALLBACK

질문: *"미래에셋그린뉴딜인덱스증권자투자신탁의 최근 5년 수익률을 클래스별로 알려주세요."*

`KR5153450772.returns.5y`는 A 6.93 / C 6.39 / C-e 6.81은 있고 A-e / C-P / C-P2는 `null`이다.
근거 문서(`R2_KR5153450772.pdf`)는 **양쪽 모두 정확히 검색**했는데 답변이 죽었다
(`failure_reason=verification_failed`, off/on 동일).

> **의미**: "일부 클래스만 값이 있는 표를 서술하면서 없는 값은 없다고 말하는" 과제에서
> 현재 파이프라인이 구조적으로 실패한다. Planner도 이 유형을 커버하지 않는다(`_AXIS`가
> 수익률 축을 지원하지 않고, 결측은 조건→값 dict가 아니다).

### F4. (부수) 축 게이트는 의도대로 작동했다

B20-17은 B20-01과 **같은 상품**(`KR5147430065`)인데 질의 축이 총보수라 Planner가 발동하지
않았다. `_AXIS`에 `risk_grade`만 등재된 게이트가 정확히 작동해 **요구사항 초과(묻지 않은
위험등급 강제 서술)가 없었다.** activation precision 측면의 긍정 신호다.

### F5. (부수) 집계·판단 문장이 약하다 — 값은 맞는데 결론이 없다

B20-02(최저 클래스를 A 1.47%로 답함, 실제는 A-e 1.12%), B20-03(최대 격차 0.17%p 대신 임의
쌍 0.07%p), B20-13(두 펀드 값은 전부 정확한데 "그린뉴딜이 더 낮다"는 비교 결론 문장 없음)
— 셋 다 **off/on 동일 문자열**이다. 원시 값 추출은 되는데 최상급·차이·비교 결론을 만드는
단계가 약하다. Planner와 무관한 공통 특성.

## 6. 판정

### **B. SAFE BUT INCONCLUSIVE**

근거:

- causal regression **0** · safety regression **0** · hallucination 증가 **0** → 안전하다
- 그러나 substantive PASS가 13 → **12로 증가하지 않았고**, activation이 **1/20**에 그쳤다
- 총점 차이를 만든 5문항 중 4개가 미발동 구간의 확률적 변동이며 방향도 2:2로 상쇄된다

CASE A(일반화 신호)는 "Planner substantive PASS > Production"을 요구하는데 12 < 13이라
성립하지 않는다. CASE C(regression)도 causal regression·safety regression·hallucination
증가가 모두 0이라 성립하지 않는다.

legacy 구간에 한해 **CASE D(stochastically inconclusive)** 가 겹친다 — 미발동 4문항의 결과가
HCX 변동으로 흔들려 그 구간만 놓고는 인과 비교가 불가능하다.

### 결정

| 대상 | 결정 |
|---|---|
| **production** | **`432da10` 유지.** blind 20문항에서 Planner 우월성 미입증 → 승격 근거 없음 |
| **Answer Planner v1** | **실험 브랜치(`exp/answer-planner-v1`) 보존.** 미배포 유지 |

Planner v1이 **안전하다는 것**은 재확인됐다 — 발동 1건에서 회귀 없이 SAFE_FALLBACK을 실질
답변으로 바꿨고, 미발동 19건에서 legacy 동작을 정확히 보존했으며, 축 게이트도 오발동하지
않았다. 문제는 안전성이 아니라 **이득의 크기와 도달 범위**다.

## 7. Future Work (우선순위)

### 1순위 — citation 0건 → L2 PASS grounding hole (F2, [[49]] 재검토)

`verify_answer()`에서 `tagged_ids`가 공집합이면 무조건 부분집합이 되어 통과한다. 인용을
하나도 달지 않은 자유서술이 검증을 우회하고, 실제로 근거 없는 수치("약 95만 원")를
통과시켰다. **평가지표 4·6 직결이며 Planner와 무관한 production 동작**이라 가장 시급하다.

이는 [[49]]에서 "실측상 무해"를 근거로 유지한 임시 정책의 **재검토 트리거**다. 새로운
버그를 고치는 것이 아니라 **기존 판단의 전제가 바뀐 것**이므로, [[49]]의 원래 근거
(태그 0건 4건이 전부 정확했음)를 함께 놓고 판단해야 한다.

착수 시 주의 — 태그 0건을 일괄 차단하면 정당한 한계 고지·역질문 응답(태그가 없는 것이
정상인 경우)까지 SAFE_FALLBACK으로 밀어낸다. 이것이 정확히 [[49]]가 "폐기 시 순손실"이라고
판단한 이유다. 정식 38문항 게이트 없이 채택 금지.

### 2순위 — MODE_B scope 문제 (F1)

`render_contract_instruction`의 "위 항목 외의 새로운 사실을 추가하지 마세요"가 claim 밖의
요구사항(비교 질의의 상대 항목)을 억제한다. 지금은 발동이 1/20이라 피해가 1건에 그치지만,
**3순위(발동 표면 확대)를 먼저 하면 이것이 regression 원인이 된다.** 반드시 2순위를 먼저
해결해야 한다.

### 3순위 — Planner activation surface 확대

현재 발동 표면이 코퍼스 1/100(1상품 × 1축)이라, 파서가 다른 축에서도 조건→값을 내보내지
않는 한 일반화 이득이 구조적으로 0에 수렴한다. `_AXIS`는 한 줄 추가로 확장되지만
**선결 조건은 파서 쪽**이다. 2순위 미해결 상태로 착수하지 말 것.

## 8. 해석 한계

**이 20문항은 공식 외부 evaluator가 아니라 internal generalization test다.**

- 문항·gold·채점 기준을 모두 내부에서 만들었다. 주최측 평가 기준과 일치한다는 보장이 없다
- n=20은 소표본이며, 각 모드 1회 실행이라 HCX 변동을 통계적으로 분리하지 못한다
  (실제로 미발동 4문항이 흔들렸다)
- 따라서 **"외부 평가에서 반드시 더 높다/낮다"고 말할 수 없다**

이 문서가 지지하는 서술은 다음까지다:

> 기존 38문항과 독립적으로 구성한 20문항 blind generalization set에서 Answer Planner v1은
> causal win 1 / causal regression 0 / safety regression 0을 기록했으나 substantive PASS는
> 개선되지 않았다(13 → 12, 차이는 대부분 모델 변동에 귀속).

## 9. Artifact

| 파일 | 내용 | 저장소 |
|---|---|---|
| `tests/experiments/blind20_20260905.json` | frozen 20문항 + gold (hash 위 §1) | untracked |
| `tests/experiments/blind20_overlap_check.py` | overlap 검사 + hash 계산 (API 0회) | untracked |
| `tests/experiments/run_blind20_ab.py` | off/on 교차 paired 러너 (`--selftest`는 API 0회) | untracked |
| `tests/experiments/blind20_evaluate.py` | 결정론 집계 + 사람 판정 기록(`VERDICTS`) | untracked |
| `tests/results/20260905_blind20_overlap.txt` | overlap gate 출력 (20/20 NEW) | gitignore |
| `tests/results/20260905_blind20_ab.jsonl` | 40행 raw 실행 기록 | gitignore |
| `tests/results/20260905_blind20_pairs.md` | 문항별 off/on side-by-side 원문 | gitignore |
| `tests/results/20260905_blind20_summary.txt` | 최종 집계 출력 | gitignore |

🔴 **artifact는 커밋되지 않았다.** `tests/results/`는 `.gitignore` 대상이고,
`tests/experiments/`는 이번 커밋 범위(문서 전용)에서 제외돼 로컬 untracked로 남아 있다.
따라서 **위 수치의 1차 증거는 이 문서와 실행 머신의 로컬 파일에만 존재한다.** 기술제안서에
인용할 때는 이 문서를 근거로 삼고, 원자료 재확인이 필요하면 실행 머신의 위 경로를 볼 것.
question set hash(§1)는 frozen artifact의 동일성을 사후 확인하는 용도다.

재현: `python tests/experiments/blind20_evaluate.py` (API 0회, 기록된 jsonl만 읽는다)
