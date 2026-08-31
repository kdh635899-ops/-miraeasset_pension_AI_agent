# Dynamic Stopping — Go/No-Go 기준

> 작성 시점: HCX 행동 프로파일링 **실행 전**에 확정한 사전 기준.
> 실험 결과를 보고 만든 사후 기준이 아니다. (2026-08-27)

## 배경

현재 orchestration은 `MAX_TOOL_ROUNDS=3`을 tool 탐색 hard cap으로 두고,
마지막 round가 tool call로 끝나면 `toolChoice="none"` final-only 1회를 제공한다.
이를 향후 "근거 충분성 판단 기반 동적 종료"로 바꿀 필요가 있는지 판단하기 위한 게이트.
MAX_TOOL_ROUNDS를 없애는 것이 아니라, 정상 stopping rule이 아닌
runaway 방지용 hard cap으로 격하시키는 것이 목표.

## Go 조건

**조건 1**
필요한 evidence를 아직 충분히 확보하지 못한 상태에서
hard cap에 도달하여 탐색이 종료되는 사례가 반복 관측된다.
→ 현재 2차 benchmark(n=38)에서는 `tool_rounds_exhausted=0`으로 **관측되지 않음**.
  (다른 표본에서 나올 가능성은 배제하지 않는다)

**조건 2**
evidence 확보에 필요한 tool round가 문항별로 유의미하게 분산되고,
**현행 3-round cap 근처까지 필요한 사례가 반복 관측된다.**

**조건 3**
필요한 evidence가 이미 모두 확보된 이후에도
추가 tool call이 **반복적으로** 발생한다.

**조건 4**
복합질의에서 필요한 evidence가 검색 결과에 **존재함에도**
일부 요구사항을 누락한 채 답변을 종료하는 사례가 반복 관측된다.
⚠️ 근거 자체가 없어서 못 답한 것은 stopping 문제가 아니다. 반드시 구분할 것.

## GO 판정 원칙

⚠️ **단발성 1건만으로 GO하지 않는다.**
위 조건 중 하나가 **반복 관측**되거나,
현 구조가 실제 실패 원인임을 명확히 보여주는 사례가 확인될 때 GO.
10~15문항 소표본에서 우연히 1건 나온 것으로
전체 orchestration을 재설계하지 않는다.

## NO-GO 조건

현행 `hard cap + final-only` 구조에서 대부분 안정적으로 종결되고,
위 현상이 반복되지 않으면 NO-GO.

## NO-GO 시 대안

2차 benchmark의 최대 failure class부터 개선한다.
retrieval이 주범으로 올라오면 그때 arXiv 전처리·청킹 조사를 실행한다.

## 판정 방식

⚠️ "이 정도면 필요한가?" 식으로 흔들리지 말 것.
이 문서의 기준에 측정 데이터를 그대로 대조해서
**GO** 또는 **NO-GO**를 명시적으로 선언할 것.
조건별로 관측 여부와 구체적 수치를 함께 제시할 것.
