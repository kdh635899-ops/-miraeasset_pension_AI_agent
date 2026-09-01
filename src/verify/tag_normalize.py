"""<doc-id> 태그 정규화 — RAG Reasoning 답변의 근거 태그를 원본 데이터문서 이름으로 통일.

원인 (2026-08-22 조사, docs/decisions.md #11): chunk_id에 "#"이 포함된 형태
(예: doc41.docx#c1, 355개 청크 전부)를 RAG Reasoning tool 응답의 "id" 필드로
그대로 넘기면, 모델이 "#" 뒤 접미사(c1/c2/c3)를 답변 태그 내용 맨 앞에 흘리는
현상이 실측 3회 중 2회(66%) 발생했다: <doc41.docx>c1>실제 문장...
→ pipeline.py는 safe_doc_id()로 "#"을 "__"로 바꾼 id를 모델에 넘기고,
   최종 답변은 이 모듈의 normalize_answer_tags()로 정규화한다.

L1 검증(향후 src/verify/__init__.py)에서도 cited_source_files()로 재사용한다.
"""
import re
from dataclasses import dataclass


# ⚠️ 닫는 태그를 여는 태그와 동일 문자열로 강제하는 backreference(</\1>)를 쓰지 않는다.
# 실측(라이브 E2E, 2026-08-25): 모델이 여는 태그에만 "문서 " 라벨을 붙이고 닫는 태그는
# 라벨 없이 쓰는 경우(<문서 R2_X.pdf>...</R2_X.pdf>)가 있는데, backreference 방식은
# 이때 매칭 자체에 실패해 normalize_answer_tags()가 그 태그를 조용히 건너뛴다 — 정규화가
# 전혀 안 된 원본 "문서 ..." 라벨이 그대로 L2 검증에 들어가 근거 있는 인용도 실패 처리된다.
# 인용 정체성은 여는 태그(source_file_of로 라벨을 걷어낸 뒤)만으로 이미 충분히 결정되므로,
# 닫는 태그는 이름 일치를 요구하지 않고 "어떤 </...>든 하나"로만 처리한다.
TAG_RE = re.compile(r"<([^<>/]+)>(.*?)</[^<>]+>", re.DOTALL)
# 청크 접미사가 실제 문장 앞에 새어나온 흔적 (예: "c1>실제 문장")
LEAKED_SUFFIX_RE = re.compile(r"^c\d+>\s*")
# 접미사만 있고 실제 문장이 아예 없는 경우 (예: 태그 내용이 "c3" 그 자체, 사용자 보고 사례)
BARE_SUFFIX_RE = re.compile(r"^c\d+$")


def safe_doc_id(chunk_id: str) -> str:
    """RAG Reasoning에 넘길 때 쓰는 id. "#"을 모델이 안정적으로 다루지 못하므로 치환."""
    return chunk_id.replace("#", "__")


def source_file_of(doc_id: str) -> str:
    """chunk_id("doc41.docx#c1")/safe_id("doc41.docx__c1")/원본 파일명 어느 형태가
    와도 원본 데이터문서 이름만 남긴다.

    실측(라이브 E2E, 2026-08-25): 모델이 이따금 태그를 <문서 R2_X.pdf>처럼 "문서 "
    라벨을 붙여 쓴다. 원본 파일명(doc*.docx/pdf, R2_*.pdf)은 공백을 포함하지 않으므로,
    공백이 있으면 마지막 토큰만 취해 라벨을 떼어낸다 — "문서"/"자료"/"출처" 등 특정
    라벨 어휘를 나열하는 대신 "파일명에는 공백이 없다"는 불변식으로 일반화해 처리한다."""
    s = doc_id.split("#", 1)[0].split("__", 1)[0]
    parts = s.split()
    return parts[-1] if parts else s


def normalize_answer_tags(answer: str) -> str:
    """최종 답변의 <doc-id> 태그명을 원본 파일명으로 통일한다.

    - 태그 내용 앞에 새어나온 청크 접미사("c1>" 등)는 제거한다.
    - 접미사만 있고 실제 문장이 없는 빈 근거는 태그를 통째로 지운다
      (근거 없이 태그만 남아 L2 검증을 오염시키는 것을 막기 위함).
    """
    def _replace(m: re.Match) -> str:
        name, content = m.group(1), m.group(2)
        content = content.strip()
        if BARE_SUFFIX_RE.match(content):
            content = ""
        else:
            content = LEAKED_SUFFIX_RE.sub("", content).strip()
        if not content:
            return ""
        file = source_file_of(name)
        return f"<{file}>{content}</{file}>"

    return TAG_RE.sub(_replace, answer)


def cited_source_files(cited_documents: list[dict]) -> set[str]:
    """citedDocuments([{"id": chunk_id, ...}])를 정규화된 답변 태그와 같은
    granularity(원본 파일명)로 변환한다. L2 검증에서 tagged_ids와 대조할 때 쓴다."""
    return {source_file_of(d["id"]) for d in cited_documents}


# 여는 태그만 매칭(닫는 태그는 "/"로 시작해 [^<>/]+ 조건에서 제외됨).
_OPEN_TAG_RE = re.compile(r"<([^<>/]+)>")


def looks_truncated(answer: str) -> bool:
    """RAG Reasoning 응답이 도중에 끊겼을 가능성이 높은지 판정하는 프록시 신호.

    공식 문서(2026-08-25 playwright로 재확인, api.ncloud-docs.com/docs/clovastudio-ragreasoning)
    기준 응답 스키마에는 finish_reason/stopReason류 필드가 없다 — result.usage(promptTokens/
    completionTokens/totalTokens)와 result.message.content/thinkingContent/toolCalls뿐이다.
    실측(라이브 API, 2026-08-25, "솔로몬 국공채 단기형 펀드의 총보수는 얼마인가요?" 3회 반복)
    결과 status는 매번 20000(정상 완료)이고 completionTokens(66~166)가 maxTokens(2048)에
    한참 못 미치는데도, 여는 태그(<문서 R2_...pdf>)가 정상적으로 닫히지 않고
    "...</문assistant"로 끊긴 응답이 3/3 재현됐다 — 즉 예산 소진이 아니라 모델이 닫는 태그를
    끝까지 쓰지 못하는 별도의 생성 결함이다. 이 함수는 그 신호(태그 자체의 완성 여부)만
    판정한다. 진짜 예산 소진 신호(completionTokens >= maxTokens)는 max_tokens 값이 필요해
    호출부(generate/rag_reasoning.py)가 별도로 판정한다."""
    if re.search(r"<[^>]*$", answer):  # 닫는 ">" 없이 태그 도중에 문자열이 끝남
        return True
    opens = len(_OPEN_TAG_RE.findall(answer))
    pairs = len(TAG_RE.findall(answer))
    return opens > pairs


# --- malformed 태그 복구 (docs/decisions.md #29~#30) ---
# 관측된 3종을 지원한다: XML 속성형, ">" 누락형, literal_placeholder.
# 새 malformation 형태를 발견해도 관측 없이 여기 추가하지 말고 SAFE_FALLBACK으로
# 남긴 뒤 별도로 판단한다(범용 "깨진 XML 복구기" 금지).
_XML_ATTR_RE = re.compile(r'<([^<>\s]+)\s+id="([^"]*)">(.*?)</\1>', re.DOTALL)
_MISSING_GT_RE = re.compile(r"<doc>([^<>]+?)>(.*?)</doc>", re.DOTALL)

# literal_placeholder — <doc>{id}</doc>{근거 문장}</doc>. 모델이 "{id}"를 태그명에
# 치환하지 않고 태그 *내용* 자리에 써버린 형태다. #29/#30에서는 "다중 인용 시 어느
# </doc>가 진짜 경계인지 모호"하다는 이유로 복구 대상에서 뺐지만, 2026-09-01 실측
# (T-020 3개 실행 재현 / T-022 1개 실행)으로 실제 구조가 확인되면서 경계 규칙이
# 결정론적으로 정해진다: **근거 문장은 다음 "</doc>" 또는 다음 "<doc>" 중 먼저
# 나오는 쪽에서 끝난다.** 즉 각 마커는 다음 마커 전까지만 소유하므로 인용이 여러 개
# 있어도 서로 겹치지 않는다 — #30이 우려한 모호성이 이 규칙으로 해소된다.
# 세탁 방지는 기존 2종과 동일하게 _recover_one()의 allowlist 검사가 담당한다
# (id가 citedDocuments에 없으면 원문 그대로 두고 L2가 SAFE_FALLBACK 판정).
_PLACEHOLDER_RE = re.compile(r"<doc>([^<>]+?)</doc>((?:(?!</?doc>).)*)(?:</doc>)?", re.DOTALL)


@dataclass
class TagRecovery:
    pattern: str
    recovered: bool
    raw: str  # 원본 매치 텍스트. 실패해도 남겨 새 malformation 패턴 발견의 단서로 쓴다.


def _recover_one(
    regex: re.Pattern,
    id_group: int,
    content_group: int,
    pattern_name: str,
    answer: str,
    cited_ids: set[str],
    log: list[TagRecovery],
) -> str:
    def _replace(m: re.Match) -> str:
        file = source_file_of(m.group(id_group))
        if file in cited_ids:
            log.append(TagRecovery(pattern_name, True, m.group(0)))
            return f"<{file}>{m.group(content_group)}</{file}>"
        log.append(TagRecovery(pattern_name, False, m.group(0)))
        return m.group(0)

    return regex.sub(_replace, answer)


def recover_malformed_tags(answer: str, cited_ids: set[str]) -> tuple[str, list[TagRecovery]]:
    """L2 이전의 보수적 태그 복구 — L2를 우회하지 않고, 복구 후 기존 L2를 그대로 다시 태운다.

    복구 조건(3개 전부 충족해야 변환):
    ① candidate ID가 매치에 완전한 형태로 포함 (regex 자체가 이를 전제)
    ② 그 ID가 이번 라운드 citedDocuments allowlist(cited_ids)에 정확히 존재
    ③ 아래 두 구조 패턴과 정확히 일치
    하나라도 불충족이면 원문을 그대로 두고, SAFE_FALLBACK 여부는 이후 L2(verify_answer)가
    그대로 판정한다. normalize_answer_tags()보다 먼저 호출해야 한다 — 이 두 malformed
    구조는 기존 TAG_RE에도 우연히 매칭돼(태그명 자리에 "doc"나 'id="..."'가 그대로
    들어가) normalize_answer_tags()가 원본 ID를 복원하지 못한 채로 지나쳐 버린다.
    """
    log: list[TagRecovery] = []
    answer = _recover_one(_XML_ATTR_RE, 2, 3, "XML속성형", answer, cited_ids, log)
    answer = _recover_one(_MISSING_GT_RE, 1, 2, ">누락형", answer, cited_ids, log)
    answer = _recover_one(_PLACEHOLDER_RE, 1, 2, "literal_placeholder", answer, cited_ids, log)
    answer = _recover_missing_extension(answer, cited_ids, log)
    return answer, log


# 확장자 누락형 — 모델이 <doc14.pdf> 대신 <doc14>로 쓴다. 2026-09-01 실측 2회
# (targeted 실행, full gate 실행 모두 T-002에서 `L2 실패(['doc10','doc14'])`).
# 위 3종과 달리 구조가 아니라 **이름**이 깨진 형태라 정규식으로 잡을 수 없고,
# allowlist의 파일명에서 확장자를 뗀 stem과 정확히 일치하는지로 판정한다.
_EXT_RE = re.compile(r"\.(pdf|docx|xlsx|pptx)$", re.IGNORECASE)


def _recover_missing_extension(
    answer: str, cited_ids: set[str], log: list[TagRecovery],
) -> str:
    """태그명이 allowlist 파일명의 stem과 정확히 일치하고 그런 파일이 **하나뿐**일 때만
    확장자를 되살린다. 같은 stem을 가진 파일이 2개 이상이면(doc10.pdf/doc10.docx 동시
    인용) 어느 쪽인지 결정할 수 없으므로 손대지 않고 L2 판정에 맡긴다 — 다른 3종과
    동일하게 allowlist가 세탁 방지선이다."""
    stems: dict[str, list[str]] = {}
    for cid in cited_ids:
        stems.setdefault(_EXT_RE.sub("", cid), []).append(cid)

    def _replace(m: re.Match) -> str:
        name, content = m.group(1), m.group(2)
        file = source_file_of(name)
        if file in cited_ids:
            return m.group(0)
        candidates = stems.get(file)
        if candidates and len(candidates) == 1:
            log.append(TagRecovery("확장자누락형", True, m.group(0)))
            return f"<{candidates[0]}>{content}</{candidates[0]}>"
        return m.group(0)

    return TAG_RE.sub(_replace, answer)




def _demo() -> None:
    # 정상 케이스: 그대로 유지
    assert normalize_answer_tags("<doc41.docx>실제 문장</doc41.docx>") == "<doc41.docx>실제 문장</doc41.docx>"
    # 접미사 유출 케이스 (RUN 1/3에서 실측)
    assert normalize_answer_tags("<doc41.docx>c1>실제 문장</doc41.docx>") == "<doc41.docx>실제 문장</doc41.docx>"
    # 접미사만 있고 본문 없는 케이스 (사용자 보고 사례)
    assert normalize_answer_tags("<doc20.docx>c3</doc20.docx>") == ""
    assert source_file_of("doc41.docx#c1") == "doc41.docx"
    assert source_file_of("doc41.docx__c2") == "doc41.docx"
    assert source_file_of("doc41.docx") == "doc41.docx"
    # 실측(2026-08-25): 모델이 "문서 " 라벨을 태그명 안에 붙이는 경우
    assert source_file_of("문서 R2_KR5125450023.pdf") == "R2_KR5125450023.pdf"
    assert normalize_answer_tags("<문서 R2_X.pdf>내용</문서 R2_X.pdf>") == "<R2_X.pdf>내용</R2_X.pdf>"
    # 실측(2026-08-25): 여는 태그에만 라벨이 붙고 닫는 태그는 라벨 없이 오는 불일치 케이스
    # (구 TAG_RE의 backreference라면 매칭 자체가 실패해 정규화가 조용히 스킵됐다)
    assert normalize_answer_tags("<문서 R2_X.pdf>내용</R2_X.pdf>") == "<R2_X.pdf>내용</R2_X.pdf>"
    assert safe_doc_id("doc41.docx#c1") == "doc41.docx__c1"
    assert cited_source_files([{"id": "doc41.docx#c1"}, {"id": "doc41.docx#c2"}]) == {"doc41.docx"}

    # looks_truncated: 실측 사례(2026-08-25, 3/3 재현) — 닫는 ">" 없이 끝난 깨진 태그
    assert looks_truncated("<문서 R2_X.pdf>총보수는 0.65%입니다.</문assistant\n") is True
    # 정상 케이스: 여는 태그 수 == 정상 매칭 쌍 수
    assert looks_truncated("<doc41.docx>실제 문장</doc41.docx>") is False
    # 태그가 아예 없는 일반 문장도 정상(잘림 아님)
    assert looks_truncated("근거 문서가 없어 답변할 수 없습니다.") is False
    # 태그가 열렸지만 닫히지 않고 문자열이 그냥 끝난 경우(전형적 길이 초과 절단)
    assert looks_truncated("<doc41.docx>연금저축은 세액공제") is True

    # --- recover_malformed_tags: 정상 회귀 ---
    # 정상 태그는 두 패턴 모두 매칭하지 않으므로 원문 그대로 통과한다.
    recovered, log = recover_malformed_tags(
        "<doc41.docx>실제 문장</doc41.docx>", {"doc41.docx"},
    )
    assert recovered == "<doc41.docx>실제 문장</doc41.docx>" and log == []

    # --- 패턴 1: XML 속성형 — allowlist에 있으면 복구 ---
    recovered, log = recover_malformed_tags(
        '<문서 id="R2_X.pdf">총보수는 0.95%입니다</문서>', {"R2_X.pdf"},
    )
    assert recovered == "<R2_X.pdf>총보수는 0.95%입니다</R2_X.pdf>"
    assert len(log) == 1 and log[0].recovered and log[0].pattern == "XML속성형"

    # --- 패턴 2: ">" 누락형 — allowlist에 있으면 복구 ---
    recovered, log = recover_malformed_tags(
        "<doc>R2_X.pdf>총보수는 0.95%입니다</doc>", {"R2_X.pdf"},
    )
    assert recovered == "<R2_X.pdf>총보수는 0.95%입니다</R2_X.pdf>"
    assert len(log) == 1 and log[0].recovered and log[0].pattern == ">누락형"

    # 다중 인용 — 각자 자기 완결적으로 복구된다(서로 얽히지 않음)
    recovered, log = recover_malformed_tags(
        "<doc>A.pdf>내용1</doc> 그리고 <doc>B.pdf>내용2</doc>", {"A.pdf", "B.pdf"},
    )
    assert recovered == "<A.pdf>내용1</A.pdf> 그리고 <B.pdf>내용2</B.pdf>"
    assert sum(r.recovered for r in log) == 2

    # --- 세탁 방지 케이스 1: 존재하지 않는 ID → 복구되지 않고 원문 유지 ---
    recovered, log = recover_malformed_tags(
        '<문서 id="없는파일.pdf">내용</문서>', {"R2_X.pdf"},
    )
    assert recovered == '<문서 id="없는파일.pdf">내용</문서>'
    assert len(log) == 1 and log[0].recovered is False

    # --- 세탁 방지 케이스 2: citedDocuments에 없는 "다른" 문서 ID(구조는 유효한
    # 실존 파일명이라도) → allowlist에 없으면 복구되지 않는다 ---
    recovered, log = recover_malformed_tags(
        "<doc>다른문서.pdf>내용</doc>", {"R2_X.pdf"},
    )
    assert recovered == "<doc>다른문서.pdf>내용</doc>"
    assert len(log) == 1 and log[0].recovered is False

    # --- 패턴 3: literal_placeholder — 2026-09-01 실측(T-020) 원문 형태 ---
    # 마커가 2개이고 첫 마커는 </doc>로 닫히지 않은 채 다음 <doc>로 이어진다.
    raw = (
        "<doc>R2_X.pdf__exact</doc>이 펀드의 위험등급은 "
        "<doc>R2_X.pdf__exact</doc>3등급</doc>이며, 총보수는 1.54%입니다."
    )
    recovered, log = recover_malformed_tags(raw, {"R2_X.pdf"})
    assert recovered == (
        "<R2_X.pdf>이 펀드의 위험등급은 </R2_X.pdf>"
        "<R2_X.pdf>3등급</R2_X.pdf>이며, 총보수는 1.54%입니다."
    ), recovered
    assert len(log) == 2 and all(r.recovered for r in log)
    assert {r.pattern for r in log} == {"literal_placeholder"}
    # 복구 후에는 미해결 태그가 남지 않아야 한다(L2 통과 조건).
    assert set(_OPEN_TAG_RE.findall(normalize_answer_tags(recovered))) == {"R2_X.pdf"}

    # 다중 문서 인용 — 마커 경계 규칙 덕에 서로 섞이지 않는다(#30 우려 지점).
    recovered, log = recover_malformed_tags(
        "<doc>A.pdf</doc>내용1</doc> 그리고 <doc>B.pdf</doc>내용2</doc>", {"A.pdf", "B.pdf"},
    )
    assert recovered == "<A.pdf>내용1</A.pdf> 그리고 <B.pdf>내용2</B.pdf>", recovered

    # 세탁 방지: allowlist에 없는 id는 복구하지 않고 원문 유지 → L2가 판정한다.
    recovered, log = recover_malformed_tags("<doc>없는파일.pdf</doc>내용</doc>", {"A.pdf"})
    assert recovered == "<doc>없는파일.pdf</doc>내용</doc>"
    assert len(log) == 1 and log[0].recovered is False

    # 정상 태그·">"누락형과 겹치지 않는다(패턴 상호 배타 회귀).
    recovered, _ = recover_malformed_tags("<doc41.docx>실제 문장</doc41.docx>", {"doc41.docx"})
    assert recovered == "<doc41.docx>실제 문장</doc41.docx>"
    recovered, log = recover_malformed_tags("<doc>A.pdf>내용</doc>", {"A.pdf"})
    assert recovered == "<A.pdf>내용</A.pdf>" and log[0].pattern == ">누락형"

    # --- 패턴 4: 확장자 누락형 — 2026-09-01 실측(T-002) ---
    recovered, log = recover_malformed_tags(
        "<doc14>가입 대상입니다</doc14> 그리고 <doc10>설명</doc10>", {"doc10.pdf", "doc14.pdf"},
    )
    assert recovered == "<doc14.pdf>가입 대상입니다</doc14.pdf> 그리고 <doc10.pdf>설명</doc10.pdf>", recovered
    assert len(log) == 2 and {r.pattern for r in log} == {"확장자누락형"}

    # stem이 겹치면(doc10.pdf/doc10.docx 동시 인용) 결정 불가 → 손대지 않는다
    recovered, log = recover_malformed_tags("<doc10>내용</doc10>", {"doc10.pdf", "doc10.docx"})
    assert recovered == "<doc10>내용</doc10>" and log == []

    # allowlist에 없는 stem은 복구하지 않는다(세탁 방지)
    recovered, log = recover_malformed_tags("<doc99>내용</doc99>", {"doc10.pdf"})
    assert recovered == "<doc99>내용</doc99>" and log == []

    # 이미 유효한 태그는 건드리지 않는다
    recovered, log = recover_malformed_tags("<doc14.pdf>내용</doc14.pdf>", {"doc14.pdf"})
    assert recovered == "<doc14.pdf>내용</doc14.pdf>" and log == []
    # 투자설명서 파일명(R2_*.pdf)에도 동일 적용
    recovered, log = recover_malformed_tags("<R2_KR5125450023>2등급</R2_KR5125450023>",
                                            {"R2_KR5125450023.pdf"})
    assert recovered == "<R2_KR5125450023.pdf>2등급</R2_KR5125450023.pdf>", recovered


if __name__ == "__main__":
    _demo()
    print("ok")
