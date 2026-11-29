"""게이트웨이(app/gateway/llm.py)를 지난 LLM 호출이 원장에 남는지(#755).

호출부는 아무것도 넘기지 않는다. 게이트웨이가 부른 함수 이름을 읽고, 그 안에서 부른 모델마다 한 줄을 남긴다.
"""

import asyncio
import contextlib
import json
import logging
from types import SimpleNamespace

import pytest
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda

from app.gateway import ledger, llm
from tests.test_llm_ledger import MARKERS, _lines, _model, _rate_limited, _timeout

PROMPT = ChatPromptTemplate.from_messages([("user", "{message}")])
ANSWER = json.dumps({"reply": " ".join(MARKERS)}, ensure_ascii=False)


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.gateway.ledger")


def _parsed(model):
    return PROMPT | model | llm.message_text | llm.parse_json_response


async def _recommend(model) -> dict:
    return await llm.invoke_chain(_parsed(model), {"message": MARKERS[0]})


async def _judge(model) -> dict:
    return await asyncio.wait_for(
        llm.invoke_chain(_parsed(model), {"message": MARKERS[0]}), timeout=0.05
    )


async def _stream(model) -> dict:
    async def on_text(text: str) -> None:
        pass

    return await llm.stream_json(PROMPT | model, {"message": MARKERS[0]}, on_text)


async def _extract(first, second) -> dict:
    return await llm.invoke_chain_with_fallback(
        _parsed(first), _parsed(second), {"message": MARKERS[0]}
    )


def test_부른_함수_이름과_모델_토큰을_한_줄로_남긴다(caplog) -> None:
    asyncio.run(_recommend(_model(answer=ANSWER)))

    [line] = _lines(caplog)
    assert line["bookjeok.llm.feature"].endswith("test_llm_gateway_ledger._recommend")
    assert line["bookjeok.llm.outcome"] == "ok"
    assert line["bookjeok.llm.stream"] is False
    assert line["gen_ai.usage.input_tokens"] == 1520


def test_시간_제한을_걸어_부르거나_따로_띄워도_부른_함수_이름이다(caplog) -> None:
    async def both() -> None:
        await _judge(_model(answer=ANSWER))
        await asyncio.create_task(_recommend(_model(answer=ANSWER)))

    asyncio.run(both())

    features = [
        line["bookjeok.llm.feature"].rsplit(".", 1)[1] for line in _lines(caplog)
    ]
    assert features == ["_judge", "_recommend"]


def test_흘려_받으면_첫_조각까지의_시간을_남긴다(caplog) -> None:
    assert asyncio.run(_stream(_model(answer=ANSWER)))["reply"]

    [line] = _lines(caplog)
    assert line["bookjeok.llm.stream"] is True
    assert line["bookjeok.llm.outcome"] == "ok"
    assert 0 <= line["bookjeok.first_byte_ms"] <= line["bookjeok.duration_ms"]
    assert line["gen_ai.response.id"] == "gen-1764-stream"


def test_흘려_받다_제한_시간을_넘기면_취소가_아니라_시간_초과다(
    caplog, monkeypatch
) -> None:
    monkeypatch.setattr(
        llm, "get_settings", lambda: SimpleNamespace(llm_timeout_seconds=0.05)
    )

    with pytest.raises(llm.LLMTimeoutError):
        asyncio.run(_stream(_model(answer=ANSWER, delay=0.03)))

    [line] = _lines(caplog)
    assert line["bookjeok.llm.outcome"] == "timeout"
    assert line["error.type"] == "LLMTimeoutError"


def test_받쳐_둔_LLM으로_다시_부르면_두_줄이고_자체_서빙을_가른다(caplog) -> None:
    first = _model(answer=ANSWER, fail=_timeout(), self_hosted=True)

    asyncio.run(_extract(first, _model(answer=ANSWER)))

    lines = _lines(caplog)
    assert [line["bookjeok.llm.self_hosted"] for line in lines] == [True, False]
    assert [line["bookjeok.llm.outcome"] for line in lines] == ["timeout", "ok"]
    assert {line["bookjeok.llm.feature"].rsplit(".", 1)[1] for line in lines} == {
        "_extract"
    }


def test_모델이_없는_체인은_남기지_않는다(caplog) -> None:
    asyncio.run(llm.invoke_chain(RunnableLambda(lambda x: x + 1), 1))

    assert _lines(caplog) == []


@pytest.mark.parametrize(
    ("base_url", "expected"), [(None, False), ("http://gpu.local:8000/v1", True)]
)
def test_get_chat_model은_자체_서빙인지_표시해_둔다(base_url, expected) -> None:
    model = llm.get_chat_model(base_url=base_url)

    assert model.metadata[ledger.SELF_HOSTED_KEY] is expected


# 시나리오 10가지 × 표식 3종: 사용자 말(입력), 모델 답, 예외 메시지에 표식을 넣는다
SCENARIOS = {
    "한_번에_받음": (_recommend, {}, 1),
    "공급자_오류": (_recommend, {"fail": _rate_limited(MARKERS[1])}, 1),
    "공급자_시간_초과": (_recommend, {"fail": _timeout()}, 1),
    "JSON이_아닌_답": (_recommend, {"answer": " ".join(MARKERS)}, 1),
    "흘려_받음": (_stream, {}, 1),
    "흘려_받다_끊김": (_stream, {"fail": _rate_limited(MARKERS[2])}, 1),
    "흘려_받은_답이_JSON이_아님": (_stream, {"answer": " ".join(MARKERS)}, 1),
    "기능이_건_시간_제한": (_judge, {"delay": 1}, 1),
    "모르는_예외": (_recommend, {"fail": ValueError(MARKERS[1])}, 1),
    "받쳐_둔_LLM": (None, {}, 2),
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_원문은_어느_줄에도_남지_않고_부른_모델마다_한_줄이다(caplog, name) -> None:
    call, kwargs, runs = SCENARIOS[name]
    kwargs = {"answer": ANSWER} | kwargs
    if call is None:
        failing = _model(fail=_rate_limited(MARKERS[2]), self_hosted=True, **kwargs)
        coro = _extract(failing, _model(**kwargs))
    else:
        coro = call(_model(**kwargs))

    with contextlib.suppress(Exception):
        asyncio.run(coro)

    lines = _lines(caplog)
    assert len(lines) == runs
    for line in lines:
        text = json.dumps(line, ensure_ascii=False)
        assert "bookjeok.dropped_fields" not in line
        for marker in MARKERS:
            assert marker.split()[0] not in text
