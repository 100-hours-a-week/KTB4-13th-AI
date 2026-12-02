"""요청마다 한 줄 — 경로 틀·상태·첫 바이트·전체 시간·축소 응답(#755)."""

import asyncio
import io
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from app import main
from app.core import request_log


def _app() -> FastAPI:
    """서버와 같은 미들웨어를 건 작은 앱."""
    app = FastAPI()
    app.middleware("http")(main._request_id_middleware)

    @app.get("/books/{isbn}")
    async def book(isbn: str) -> dict:
        return {"isbn": isbn}

    @app.get("/degraded")
    async def degraded() -> JSONResponse:
        return JSONResponse({}, headers={"X-Degraded": "keyword-only"})

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def body():
            for piece in ("가", "나", "다"):
                await asyncio.sleep(0.03)
                yield piece

        return StreamingResponse(body())

    @app.get("/boom")
    async def boom() -> dict:
        raise RuntimeError("표식7f3a 사용자 말")

    @app.get("/health")
    async def health() -> dict:
        return {}

    return app


CLIENT = TestClient(_app(), raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.request")


def _lines(caplog: pytest.LogCaptureFixture) -> list[dict]:
    formatter = request_log._JsonFormatter()
    return [
        json.loads(formatter.format(r))
        for r in caplog.records
        if r.name == "app.request"
    ]


def test_주소_대신_경로_틀과_상태_시간을_한_줄로_남긴다(caplog) -> None:
    CLIENT.get("/books/9788936434120?user_id=123")

    [line] = _lines(caplog)
    assert line["message"] == "요청"
    assert line["event.name"] == "http.request"
    assert line["http.request.method"] == "GET"
    assert line["http.route"] == "/books/{isbn}"
    assert line["http.response.status_code"] == 200
    assert 0 <= line["bookjeok.first_byte_ms"] <= line["bookjeok.duration_ms"]
    assert "bookjeok.degraded" not in line
    text = json.dumps(line)
    assert "9788936434120" not in text
    assert "user_id" not in text


def test_본문을_다_보낸_뒤에_써도_그_요청의_id_가_실린다() -> None:
    # 미들웨어가 요청 id 를 되돌린 뒤에 쓰므로 다시 건다. 줄은 쓰는 그 자리에서 만들어진다
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(request_log._JsonFormatter())
    logger = logging.getLogger("app.request")
    logger.addHandler(handler)
    try:
        res = CLIENT.get("/stream")
    finally:
        logger.removeHandler(handler)

    [line] = [json.loads(text) for text in stream.getvalue().splitlines()]
    assert line["request_id"] == res.headers["X-Request-Id"]


def test_축소_응답이면_그_값을_남긴다(caplog) -> None:
    CLIENT.get("/degraded")

    [line] = _lines(caplog)
    assert line["bookjeok.degraded"] == "keyword-only"


def test_흘려_보내는_응답은_본문을_다_보낸_뒤에_쓴다(caplog) -> None:
    assert CLIENT.get("/stream").text == "가나다"

    [line] = _lines(caplog)
    assert line["bookjeok.duration_ms"] - line["bookjeok.first_byte_ms"] >= 50


def test_맞는_경로가_없으면_경로_칸을_비운다(caplog) -> None:
    CLIENT.get("/없는/9788936434120")

    [line] = _lines(caplog)
    assert line["http.response.status_code"] == 404
    assert "http.route" not in line
    assert "9788936434120" not in json.dumps(line)


def test_처리하지_못한_예외도_500으로_한_줄_남기고_메시지는_싣지_않는다(caplog) -> None:
    assert CLIENT.get("/boom").status_code == 500

    [line] = _lines(caplog)
    assert line["http.response.status_code"] == 500
    assert line["http.route"] == "/boom"
    assert "표식7f3a" not in json.dumps(line, ensure_ascii=False)


def test_상태_점검은_남기지_않는다(caplog) -> None:
    CLIENT.get("/health")
    TestClient(main.app).get("/health")

    assert _lines(caplog) == []


def test_서버_앱에도_걸려_있다(caplog) -> None:
    TestClient(main.app).get("/없는-경로")

    [line] = _lines(caplog)
    assert line["http.response.status_code"] == 404
