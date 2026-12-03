"""app/gateway/ledger.py 시험 — LLM 호출마다 원장 한 줄(#755).

실제 LLM 은 부르지 않는다. 공급자처럼 토큰·비용을 실어 답하는 가짜 채팅 모델을 recording() 안에서 부른다.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import openai
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from app.core import request_log
from app.gateway import ledger

MARKERS = ("표식가나다 사용자 원문", "MARKER-7f3a", "secret_answer_9b2c")


class _FakeModel(BaseChatModel):
    """fail 을 주면 그 예외를 던지고, delay 초만큼 기다렸다 답한다. 흘려 받으면 조각마다 기다린다."""

    answer: str = '{"ok": true}'
    fail: Any = None
    delay: float = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model": "openai/gpt-4o-mini"}

    def _generate(self, messages: list[BaseMessage], **kwargs: Any) -> ChatResult:
        raise NotImplementedError

    async def _agenerate(
        self, messages: list[BaseMessage], **kwargs: Any
    ) -> ChatResult:
        await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        message = AIMessage(
            content=self.answer,
            usage_metadata={
                "input_tokens": 1520,
                "output_tokens": 41,
                "total_tokens": 1561,
                "input_token_details": {"cache_read": 1408},
            },
            response_metadata={"finish_reason": "stop"},
        )
        return ChatResult(
            generations=[ChatGeneration(message=message)],
            llm_output={
                "model_name": "openai/gpt-4o-mini-2024-07-18",
                "id": "gen-1764-abc",
                "token_usage": {"prompt_tokens": 1520, "cost": 0.0000534},
            },
        )

    async def _astream(
        self, messages: list[BaseMessage], **kwargs: Any
    ) -> AsyncIterator[ChatGenerationChunk]:
        for start in range(0, len(self.answer), 8):
            await asyncio.sleep(self.delay)
            piece = self.answer[start : start + 8]
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
            if self.fail is not None:
                raise self.fail
        # OpenRouter 처럼 끝난 이유를 두 조각에 싣고, 사용량은 마지막 조각에 OpenAI 꼴로 싣는다
        for _ in range(2):
            yield ChatGenerationChunk(
                message=AIMessageChunk(content=""),
                generation_info={"finish_reason": "stop"},
            )
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=""),
            generation_info={
                "model_name": "openai/gpt-4o-mini",
                "id": "gen-1764-stream",
                "token_usage": {
                    "prompt_tokens": 210,
                    "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 128},
                    "cost": 0.0000291,
                },
            },
        )


def _model(*, self_hosted: bool = False, **kwargs: Any) -> _FakeModel:
    return _FakeModel(metadata={ledger.SELF_HOSTED_KEY: self_hosted}, **kwargs)


async def _call(model: BaseChatModel) -> Any:
    with ledger.recording("routers.chat._judge_gate"):
        return await model.ainvoke(MARKERS[0])


def _lines(caplog: pytest.LogCaptureFixture) -> list[dict]:
    formatter = request_log._JsonFormatter()
    return [
        json.loads(formatter.format(r))
        for r in caplog.records
        if r.name == "app.gateway.ledger"
    ]


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.gateway.ledger")


def _timeout() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=httpx.Request("POST", "http://llm/v1"))


def _rate_limited(message: str = "rate limited") -> openai.RateLimitError:
    request = httpx.Request("POST", "http://llm/v1")
    return openai.RateLimitError(
        message, response=httpx.Response(429, request=request), body=None
    )


def test_한_번_부르면_모델_토큰_비용을_담은_한_줄을_남긴다(caplog) -> None:
    asyncio.run(_call(_model()))

    [line] = _lines(caplog)
    assert line["message"] == "LLM 호출"
    assert line["event.name"] == "llm.call"
    assert line["gen_ai.operation.name"] == "chat"
    assert line["bookjeok.llm.feature"] == "routers.chat._judge_gate"
    assert line["gen_ai.request.model"] == "openai/gpt-4o-mini"
    assert line["gen_ai.response.model"] == "openai/gpt-4o-mini-2024-07-18"
    assert line["gen_ai.response.id"] == "gen-1764-abc"
    assert line["gen_ai.response.finish_reasons"] == ["stop"]
    assert line["gen_ai.usage.input_tokens"] == 1520
    assert line["gen_ai.usage.output_tokens"] == 41
    assert line["gen_ai.usage.cache_read.input_tokens"] == 1408
    assert line["bookjeok.llm.cost"] == 0.0000534
    assert line["bookjeok.llm.outcome"] == "ok"
    assert line["bookjeok.llm.self_hosted"] is False
    assert line["bookjeok.duration_ms"] >= 0
    assert "error.type" not in line
    assert "bookjeok.dropped_fields" not in line


def test_recording_안에서_부른_모델마다_한_줄이고_밖에서_부른_것은_없다(caplog) -> None:
    async def calls() -> None:
        with ledger.recording("agent.graph._call_model"):
            await _model().ainvoke("a")
            await _model().ainvoke("b")
        await _model().ainvoke("밖")

    asyncio.run(calls())

    assert len(_lines(caplog)) == 2


def test_모델을_부르기_전에_끝나면_줄이_없다(caplog) -> None:
    with pytest.raises(ValueError), ledger.recording("routers.chat._answer"):
        raise ValueError("프롬프트를 채우다 실패")

    assert _lines(caplog) == []


@pytest.mark.parametrize(
    ("fail", "outcome", "error_type"),
    [
        (_timeout(), "timeout", "APITimeoutError"),
        (_rate_limited(), "error", "RateLimitError"),
    ],
)
def test_공급자가_실패하면_결과와_예외_종류를_남긴다(
    caplog, fail, outcome, error_type
) -> None:
    with pytest.raises(type(fail)):
        asyncio.run(_call(_model(fail=fail)))

    [line] = _lines(caplog)
    assert line["bookjeok.llm.outcome"] == outcome
    assert line["error.type"] == error_type
    assert "gen_ai.usage.input_tokens" not in line


def test_밖에서_끊긴_호출도_한_줄_남긴다(caplog) -> None:
    # 기능이 건 시간 제한(asyncio.wait_for)에 걸리면 LangChain 은 끝을 알려 주지 않는다
    async def cut() -> None:
        await asyncio.wait_for(_call(_model(delay=5)), timeout=0.05)

    with pytest.raises(TimeoutError):
        asyncio.run(cut())

    [line] = _lines(caplog)
    assert line["bookjeok.llm.outcome"] == "cancelled"
    assert line["error.type"] == "CancelledError"
    assert 40 <= line["bookjeok.duration_ms"] < 5000


def test_흘려_받으면_첫_조각까지의_시간과_공급자_id를_남긴다(caplog) -> None:
    async def stream() -> None:
        with ledger.recording("routers.chat._stream_cards", stream=True):
            async for _ in _model().astream("a"):
                pass

    asyncio.run(stream())

    [line] = _lines(caplog)
    assert line["bookjeok.llm.stream"] is True
    assert 0 <= line["bookjeok.first_byte_ms"] <= line["bookjeok.duration_ms"]
    assert line["gen_ai.response.id"] == "gen-1764-stream"


def test_흘려_받으면_공급자가_마지막_조각에_실은_사용량과_처음_끝난_이유를_쓴다(
    caplog,
) -> None:
    async def stream() -> None:
        with ledger.recording("routers.chat._stream_cards", stream=True):
            async for _ in _model().astream("a"):
                pass

    asyncio.run(stream())

    [line] = _lines(caplog)
    assert line["gen_ai.usage.input_tokens"] == 210
    assert line["gen_ai.usage.output_tokens"] == 30
    assert line["gen_ai.usage.cache_read.input_tokens"] == 128
    assert line["bookjeok.llm.cost"] == 0.0000291
    assert line["gen_ai.response.finish_reasons"] == ["stop"]


def test_흘려_받다_게이트웨이가_건_시간_제한에_걸리면_취소가_아니라_시간_초과다(
    caplog,
) -> None:
    # stream_json 은 recording 안에서 시간을 걸고, 넘으면 원래 예외를 cause 로 달아 바꿔 던진다
    class _GatewayTimeout(Exception):
        pass

    async def cut() -> None:
        with ledger.recording("routers.chat._stream_cards", stream=True):
            try:
                async with asyncio.timeout(0.05):
                    async for _ in _model(delay=1).astream("a"):
                        pass
            except TimeoutError as e:
                raise _GatewayTimeout from e

    with pytest.raises(_GatewayTimeout):
        asyncio.run(cut())

    [line] = _lines(caplog)
    assert line["bookjeok.llm.outcome"] == "timeout"
    assert line["error.type"] == "_GatewayTimeout"


def test_자체_서빙_모델은_그렇다고_남긴다(caplog) -> None:
    asyncio.run(_call(_model(self_hosted=True)))

    [line] = _lines(caplog)
    assert line["bookjeok.llm.self_hosted"] is True
    assert line["gen_ai.provider.name"] == "self_hosted"


@pytest.mark.parametrize(
    "fail", [None, _rate_limited(MARKERS[1]), ValueError(MARKERS[2])], ids=str
)
def test_프롬프트_답_예외_메시지는_줄에_남지_않는다(caplog, fail) -> None:
    model = _model(answer=" ".join(MARKERS), fail=fail)

    with contextlib.suppress(type(fail) if fail is not None else ()):
        asyncio.run(_call(model))

    [line] = [json.dumps(line, ensure_ascii=False) for line in _lines(caplog)]
    for marker in MARKERS:
        assert marker.split()[0] not in line


def test_기록이_실패해도_호출_결과는_그대로_돌려준다(caplog, monkeypatch) -> None:
    def broken(values: object) -> dict:
        raise RuntimeError(MARKERS[0])

    monkeypatch.setattr(request_log, "fields", broken)

    result = asyncio.run(_call(_model()))

    assert result.content == '{"ok": true}'
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning.getMessage() == "LLM 호출 기록 실패(RuntimeError)"
