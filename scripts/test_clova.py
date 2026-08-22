"""CLOVA Studio Chat Completions(HCX-005) 스모크 테스트.

실행: python scripts/test_clova.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import utils.encoding  # noqa: E402,F401  (Windows 콘솔 UTF-8 강제)
from clova.client import chat_completion  # noqa: E402

QUESTIONS = [
    "DC형과 DB형 퇴직연금의 차이를 설명해줘",
    "'솔로몬 국공채 중장기 펀드'의 총보수와 위험등급을 알려줘",
    '아래 JSON 형식으로만 답하세요. 다른 말은 쓰지 마세요.\n'
    '{"intent": "...", "entities": [...]}\n'
    "질문: 연금저축이랑 IRP 합쳐서 세액공제 얼마까지 되나요?",
]

INPUT_WON_PER_1K = 1.25
OUTPUT_WON_PER_1K = 5.0


def main() -> None:
    total_input = 0
    total_output = 0

    for i, question in enumerate(QUESTIONS, start=1):
        print(f"\n=== [{i}] {question!r}")
        result = chat_completion(
            messages=[{"role": "user", "content": question}],
            temperature=0.1,
        )
        print(f"답변: {result.text}")
        print(
            f"토큰: input={result.input_tokens} output={result.output_tokens} "
            f"total={result.total_tokens}"
        )
        total_input += result.input_tokens
        total_output += result.output_tokens

    cost = total_input / 1000 * INPUT_WON_PER_1K + total_output / 1000 * OUTPUT_WON_PER_1K
    print(f"\n=== 합산 ===")
    print(f"input={total_input} output={total_output} total={total_input + total_output}")
    print(f"예상 비용: {cost:.2f}원")


if __name__ == "__main__":
    main()
