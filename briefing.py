"""
발송 논문 브리핑 생성 (로드맵 7-3).

브리핑(문제, 방법, 기여, 한계)은 "AI와 함께 읽기"에서 논문 분석 에이전트가 항상 답변 자료로 넣는
논문 단위 요약이다. 카카오 메시지용 150자 요약(summarizer.py)을 대체하지 않고 별도로 공존한다.

논문 1편당 Gemini 호출 1회 (evaluator.py / keyword_chat.py와 같은 function calling 패턴).
입력은 제목 + 초록 + 전문 청크 일부 (섹션마다 앞부분부터, 전체 INPUT_CHARS자 이내).
"""

import os

from google import genai
from google.genai import types

MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-lite-latest")
INPUT_CHARS = 30_000        # 모델에 넘길 본문 최대 길이 (Flash-Lite 무료 티어 분당 토큰 한도 안쪽)
PER_SECTION_CHARS = 4_000   # 한 섹션이 입력을 독식하지 않게 섹션마다 앞부분만

SYSTEM_PROMPT = (
    "너는 AI/ML 논문을 분석해 브리핑을 작성하는 연구 보조자다. 주어진 논문 내용만 근거로, "
    "write_briefing 함수를 반드시 호출해서 답해라. 각 항목은 한국어 2~4문장으로 구체적으로 쓰고, "
    "방법·모델·데이터셋 이름과 핵심 수치는 원문 표기 그대로 남겨라. 논문에 없는 내용을 지어내지 마라. "
    "한계는 논문이 직접 밝힌 것을 우선하고, 없으면 실험 범위에서 드러나는 한계를 쓰되 "
    "'논문에 명시되지 않음'이라고 표시해라."
)

BRIEFING_FIELDS = ("problem", "method", "contribution", "limitations")

WRITE_BRIEFING_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="write_briefing",
            description="논문 하나의 브리핑을 작성한다.",
            parameters={
                "type": "object",
                "properties": {
                    "problem": {"type": "string", "description": "이 논문이 풀려는 문제와 그 문제가 중요한 이유"},
                    "method": {"type": "string", "description": "제안 방법의 핵심 아이디어와 작동 방식"},
                    "contribution": {"type": "string", "description": "주요 기여와 실험 결과 (핵심 수치 포함)"},
                    "limitations": {"type": "string", "description": "한계와 향후 과제"},
                },
                "required": list(BRIEFING_FIELDS),
            },
        )
    ]
)


def build_input(title: str, abstract: str, chunks: list[tuple[str | None, str]]) -> str:
    """chunks: [(section, content)] 문서 순서. 섹션마다 앞부분 PER_SECTION_CHARS자만 넣는다."""
    parts = [f"제목: {title}", f"초록: {abstract}"]
    used = sum(len(p) for p in parts)
    per_section: dict[str | None, int] = {}
    for section, content in chunks:
        if section == "Abstract":
            continue
        taken = per_section.get(section, 0)
        room = min(PER_SECTION_CHARS - taken, INPUT_CHARS - used)
        if room <= 0:
            if used >= INPUT_CHARS:
                break
            continue
        piece = content[:room]
        parts.append(f"[{section}]\n{piece}" if section and taken == 0 else piece)
        per_section[section] = taken + len(piece)
        used += len(piece)
    return "\n\n".join(parts)


def generate_briefing(title: str, abstract: str, chunks: list[tuple[str | None, str]]) -> dict:
    """반환: {"problem", "method", "contribution", "limitations"}. 모델이 함수를 안 부르면 RuntimeError."""
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=5, initial_delay=2.0, max_delay=30.0, http_status_codes=[500, 502, 503, 504],
            )
        ),
    )
    response = client.models.generate_content(
        model=MODEL,
        contents=build_input(title, abstract, chunks),
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[WRITE_BRIEFING_TOOL],
            max_output_tokens=4000,
        ),
    )
    for part in response.candidates[0].content.parts or []:
        if part.function_call and part.function_call.name == "write_briefing":
            args = dict(part.function_call.args)
            return {k: str(args.get(k, "")).strip() for k in BRIEFING_FIELDS}
    raise RuntimeError("브리핑 생성 실패: 모델이 write_briefing을 호출하지 않음")
