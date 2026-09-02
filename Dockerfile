# 연금 AI Agent — FastAPI 서버 이미지.
# 네이티브 확장(faiss-cpu, kiwipiepy, pymupdf, numpy) 전부 Python 3.14에서 호환 가능한
# manylinux wheel이 존재해(PyPI 확인, 2026-08-30 — faiss-cpu/kiwipiepy/pymupdf는 cp39·cp310
# abi3 wheel, numpy는 cp314 전용 wheel) 컴파일이 필요 없다 → 멀티스테이지 불필요, 단일 스테이지.
FROM python:3.14.7-slim-bookworm

WORKDIR /app

# pip install만 네트워크가 필요한 단계. 이후 COPY는 오프라인으로 캐시 재사용 가능하도록
# requirements.txt를 소스 코드보다 먼저 복사한다.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ src/
# data/ 는 .dockerignore가 원본 PDF/DOCX·임베딩 빌드 캐시를 걸러내, 런타임에 실제로
# 쓰이는 부분만 이미지에 들어간다(guide+product 인덱스, parsed_product 5축 요약).
COPY data/ data/

ENV PYTHONUNBUFFERED=1
EXPOSE 8000

# --app-dir src: src/ 하위 모듈들이 서로를 최상위 이름으로 import하므로(예:
# `from pipeline import ...`), src를 sys.path에 넣어야 main.py의 import 체인이 그대로 동작한다.
# --workers 1: uvicorn 기본값과 같은 값이지만 **명시적으로 고정**한다. clova/client.py의
# rate limit limiter는 프로세스 로컬이라(docs/decisions.md #71) 워커를 늘리면 각 워커가
# 서로의 토큰 사용량을 모른 채 같은 CLOVA 쿼터를 나눠 써 429가 다시 난다.
# 평가는 "순차 1건씩, 동시 요청 없음"이라 워커를 늘릴 이유도 없다.
CMD ["python", "-m", "uvicorn", "main:app", "--app-dir", "src", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
