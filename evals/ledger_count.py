"""#755 대조: 실제 LLM 호출 수와 LLM 호출 기록(원장) 줄 수가 같은지 본다. 브랜치에만 둔다(PR 없음).

판정(최종안 6절, 측정 전 고정)
- R2: 원장 줄 수 = HTTP 호출 수. HTTP 는 HTTP 라이브러리 줄 가운데 /chat/completions 만 센다. 한 건이라도 다르면
  게이트웨이 연결 PR(#768)을 머지하지 않는다.
- R4: 흘려 받은 호출 3건에서 토큰이 잡히는지. 안 잡히면 스트림 사용량 켜기를 팀원 확인으로 넘긴다.

취향 뽑기 평가 묶음 179건을 서버와 같은 길(같은 프로세스의 API)로 한 번씩 부르고, 흘려 받는 호출을 3번 더 부른다.
평가 실행기(evals/extraction/run.py)의 main 은 도는 동안 INFO 로그를 꺼서, 대화 고르기·부르기만 가져다 쓴다.

설정은 실행한 폴더의 .env 를 앱이 읽는다. 키가 든 저장소 폴더에서 이 작업 폴더의 코드로 돌린다.

    cd <키가 든 저장소> && PYTHONPATH=<작업 폴더> uv run --project <작업 폴더> \\
        python <작업 폴더>/evals/ledger_count.py --out <결과.json>          # 몇 번 부르는지만
    ... --yes                                                              # 실제로 부른다(돈이 든다)
"""

import argparse
import asyncio
import json
import logging
import statistics
import sys
from collections import Counter
from pathlib import Path

STREAMS = 3


class _Keep(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def _streams(count: int) -> None:
    """챗봇처럼 흘려 받는 호출. 답은 쓰지 않는다."""
    from langchain_core.prompts import ChatPromptTemplate

    from app.gateway import llm

    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", '{{"answer": 문자열}} 꼴의 JSON 객체 하나로만 답한다.'),
            ("user", "{message}"),
        ]
    )
    chain = prompt | llm.get_chat_model()

    async def on_text(text: str) -> None:
        pass

    for i in range(count):
        await llm.stream_json(
            chain, {"message": f"책 한 권을 한 문장으로 추천해 줘({i + 1})"}, on_text
        )


async def _all(extraction, cases: list, target) -> None:
    if cases:
        await extraction.run(cases, target, 1)
    await _streams(STREAMS)


def _summary(records: list[logging.LogRecord]) -> dict:
    from app.core import request_log

    checked = [
        request_log._allowed(getattr(r, request_log._FIELDS_ATTR, {}))
        for r in records
        if r.name == "app.gateway.ledger" and r.getMessage() == "LLM 호출"
    ]
    ledger = [kept for kept, _ in checked]
    http = [
        r.getMessage()
        for r in records
        if r.name.startswith("httpx") and "/chat/completions" in r.getMessage()
    ]

    def has(lines: list[dict], name: str) -> int:
        return sum(1 for line in lines if name in line)

    streamed = [line for line in ledger if line.get("bookjeok.llm.stream")]
    once = [line for line in ledger if not line.get("bookjeok.llm.stream")]
    durations = [line["bookjeok.duration_ms"] for line in once]
    return {
        "R2": {
            "ledger_lines": len(ledger),
            "http_calls": len(http),
            "same": len(ledger) == len(http),
            "http_status": dict(
                Counter(m.rsplit('"', 2)[-2] for m in http if '"' in m)
            ),
        },
        "R4": {
            "stream_lines": len(streamed),
            "with_input_tokens": has(streamed, "gen_ai.usage.input_tokens"),
            "with_first_byte": has(streamed, "bookjeok.first_byte_ms"),
        },
        "once": {
            "lines": len(once),
            "with_input_tokens": has(once, "gen_ai.usage.input_tokens"),
            "with_cache_read": has(once, "gen_ai.usage.cache_read.input_tokens"),
            "with_cost": has(once, "bookjeok.llm.cost"),
            "with_response_model": has(once, "gen_ai.response.model"),
            "duration_ms_median": statistics.median(durations) if durations else None,
            "input_tokens_sum": sum(
                l.get("gen_ai.usage.input_tokens", 0) for l in once
            ),
            "cache_read_sum": sum(
                l.get("gen_ai.usage.cache_read.input_tokens", 0) for l in once
            ),
            "cost_sum": round(sum(l.get("bookjeok.llm.cost", 0) for l in once), 6),
        },
        "by_feature": dict(
            Counter(line.get("bookjeok.llm.feature") for line in ledger)
        ),
        "by_outcome": dict(
            Counter(line.get("bookjeok.llm.outcome") for line in ledger)
        ),
        "request_models": dict(Counter(l.get("gen_ai.request.model") for l in ledger)),
        "response_models": dict(
            Counter(l.get("gen_ai.response.model") for l in ledger)
        ),
        "dropped_fields": sum(dropped for _, dropped in checked),
        "ledger_warnings": sum(
            1 for r in records if r.getMessage().startswith("LLM 호출 기록 실패")
        ),
        "lines": ledger,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM 호출 수와 원장 줄 수 대조(#755)")
    parser.add_argument("--yes", action="store_true", help="실제로 LLM 을 부른다")
    parser.add_argument(
        "--streams-only", action="store_true", help="흘려 받는 호출만 부른다"
    )
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    from evals.extraction import run as extraction

    cases = [] if args.streams_only else extraction.load_cases()
    print(
        f"취향 뽑기 {len(cases)}번 + 흘려 받기 {STREAMS}번 = LLM 호출 {len(cases) + STREAMS}번. "
        f"{extraction._model_line()}"
    )
    if not args.yes:
        print("실제로 돌리려면 --yes 를 붙인다. 돈이 드는 호출이다.")
        return 0

    target = extraction.api_target()  # 여기서 서버 앱을 읽어 로그 설정이 깔린다
    keep = _Keep()
    root = logging.getLogger()
    root.addHandler(keep)
    root.setLevel(logging.INFO)
    # 한 이벤트 루프에서 다 부른다. 루프를 둘로 나누면 앞 루프가 닫은 HTTP 연결을 뒤에서 다시 쓰다 실패한다
    asyncio.run(_all(extraction, cases, target))
    root.removeHandler(keep)

    summary = _summary(keep.records)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
    shown = {k: v for k, v in summary.items() if k != "lines"}
    print(json.dumps(shown, ensure_ascii=False, indent=2))
    return 0 if summary["R2"]["same"] else 1


if __name__ == "__main__":
    sys.exit(main())
