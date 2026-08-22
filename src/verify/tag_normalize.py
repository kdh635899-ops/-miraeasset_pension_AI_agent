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

TAG_RE = re.compile(r"<([^<>/]+)>(.*?)</\1>", re.DOTALL)
# 청크 접미사가 실제 문장 앞에 새어나온 흔적 (예: "c1>실제 문장")
LEAKED_SUFFIX_RE = re.compile(r"^c\d+>\s*")
# 접미사만 있고 실제 문장이 아예 없는 경우 (예: 태그 내용이 "c3" 그 자체, 사용자 보고 사례)
BARE_SUFFIX_RE = re.compile(r"^c\d+$")


def safe_doc_id(chunk_id: str) -> str:
    """RAG Reasoning에 넘길 때 쓰는 id. "#"을 모델이 안정적으로 다루지 못하므로 치환."""
    return chunk_id.replace("#", "__")


def source_file_of(doc_id: str) -> str:
    """chunk_id("doc41.docx#c1")/safe_id("doc41.docx__c1")/원본 파일명 어느 형태가
    와도 원본 데이터문서 이름만 남긴다."""
    return doc_id.split("#", 1)[0].split("__", 1)[0]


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
    assert safe_doc_id("doc41.docx#c1") == "doc41.docx__c1"
    assert cited_source_files([{"id": "doc41.docx#c1"}, {"id": "doc41.docx#c2"}]) == {"doc41.docx"}


if __name__ == "__main__":
    _demo()
    print("ok")
