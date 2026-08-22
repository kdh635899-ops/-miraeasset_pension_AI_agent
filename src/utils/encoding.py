"""Windows 콘솔의 비-UTF-8 코드페이지(cp949 등)로 한글이 깨지는 문제 대응.

scripts/ 하위 스크립트 최상단에서 `import utils.encoding` 한 줄이면 자동 적용된다.
"""
import sys


def ensure_utf8_stdio() -> None:
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        if not hasattr(stream, "reconfigure"):
            continue
        if (stream.encoding or "").lower().replace("-", "") == "utf8":
            continue
        stream.reconfigure(encoding="utf-8")


ensure_utf8_stdio()  # import 시 자동 적용
