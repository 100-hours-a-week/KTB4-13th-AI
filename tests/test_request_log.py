"""app/core/request_log.py 단위 테스트 — request_id 전파와 JSON 로그 포맷(#202)."""

import io
import json
import logging

import pytest

from app.core import request_log


def test_new_request_id는_매번_다르다() -> None:
    assert request_log.new_request_id() != request_log.new_request_id()


def test_요청_컨텍스트가_없으면_None이다() -> None:
    assert request_log.current_request_id() is None


def test_set_하면_current가_그_값을_돌려주고_reset하면_원래대로다() -> None:
    assert request_log.current_request_id() is None
    token = request_log.set_request_id("req-abc")
    try:
        assert request_log.current_request_id() == "req-abc"
    finally:
        request_log.reset_request_id(token)
    assert request_log.current_request_id() is None


def test_JsonFormatter는_유효한_JSON_한_줄을_낸다() -> None:
    formatter = request_log._JsonFormatter()
    record = logging.LogRecord(
        name="app.routers.chat",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="카드 생성 실패",
        args=(),
        exc_info=None,
    )

    line = formatter.format(record)
    payload = json.loads(line)  # 유효한 JSON이 아니면 여기서 예외

    assert payload["level"] == "ERROR"
    assert payload["logger"] == "app.routers.chat"
    assert payload["message"] == "카드 생성 실패"
    assert "time" in payload


def test_JsonFormatter는_현재_request_id를_같이_싣는다() -> None:
    formatter = request_log._JsonFormatter()
    record = logging.LogRecord(
        name="app.routers.chat",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="처리 완료",
        args=(),
        exc_info=None,
    )

    token = request_log.set_request_id("req-xyz")
    try:
        payload = json.loads(formatter.format(record))
    finally:
        request_log.reset_request_id(token)

    assert payload["request_id"] == "req-xyz"


def _record(msg: str = "처리 완료", **attrs: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="app.gateway.llm",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=(),
        exc_info=None,
    )
    record.__dict__.update(attrs)
    return record


def test_모든_줄에_서비스_이름과_배포_커밋을_싣는다() -> None:
    payload = json.loads(request_log._JsonFormatter("a1b2c3d").format(_record()))

    assert payload["service.name"] == "bookjeok-ai"
    assert payload["service.version"] == "a1b2c3d"


# ---------------------------------------------------------------------------
# 따로 싣는 칸은 정해 둔 이름과 꼴만 나간다(#755)
# ---------------------------------------------------------------------------


def _format(values: dict[str, object]) -> dict:
    record = _record(**request_log.fields(values))
    return json.loads(request_log._JsonFormatter().format(record))


def test_칸을_안_주면_줄_모양은_전과_같다() -> None:
    payload = json.loads(request_log._JsonFormatter().format(_record()))

    assert set(payload) == {
        "time",
        "level",
        "logger",
        "message",
        "request_id",
        "service.name",
        "service.version",
    }


def test_정해_둔_칸은_그대로_싣는다() -> None:
    payload = _format(
        {
            "event.name": "llm.call",
            "gen_ai.request.model": "openai/gpt-4o-mini",
            "gen_ai.usage.input_tokens": 1520,
            "gen_ai.usage.cache_read.input_tokens": 1408,
            "bookjeok.llm.self_hosted": False,
            "bookjeok.llm.cost": 0.000243,
            "gen_ai.response.finish_reasons": ("stop",),
            "http.route": "/books/{isbn}",
        }
    )

    assert payload["event.name"] == "llm.call"
    assert payload["gen_ai.request.model"] == "openai/gpt-4o-mini"
    assert payload["gen_ai.usage.input_tokens"] == 1520
    assert payload["gen_ai.usage.cache_read.input_tokens"] == 1408
    assert payload["bookjeok.llm.self_hosted"] is False
    assert payload["bookjeok.llm.cost"] == 0.000243
    assert payload["gen_ai.response.finish_reasons"] == ["stop"]
    assert payload["http.route"] == "/books/{isbn}"
    assert "bookjeok.dropped_fields" not in payload


def test_목록에_없는_이름은_싣지_않고_버린_수만_남긴다() -> None:
    payload = _format({"prompt": "안녕", "user_id": 123, "event.name": "llm.call"})

    assert "prompt" not in payload
    assert "user_id" not in payload
    assert payload["event.name"] == "llm.call"
    assert payload["bookjeok.dropped_fields"] == 2


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("gen_ai.request.model", "이 책 말고 다른 거"),  # 한글
        ("gen_ai.request.model", "find me a book"),  # 띄어쓰기
        ("gen_ai.request.model", "a" * 121),  # 너무 김
        ("gen_ai.request.model", ""),
        ("gen_ai.request.model", 3),
        ("gen_ai.usage.input_tokens", True),  # 참거짓은 수가 아니다
        ("gen_ai.usage.input_tokens", -1),
        ("gen_ai.usage.input_tokens", "10"),
        ("gen_ai.usage.input_tokens", 1.5),
        ("bookjeok.llm.cost", float("nan")),
        ("bookjeok.llm.cost", float("inf")),
        ("bookjeok.llm.self_hosted", 1),
        ("gen_ai.response.finish_reasons", "stop"),  # 목록이어야 한다
        ("gen_ai.response.finish_reasons", ["stop", "그만해"]),
        ("gen_ai.response.finish_reasons", ["stop"] * 9),
    ],
)
def test_꼴이_다른_값은_싣지_않는다(name: str, value: object) -> None:
    payload = _format({name: value})

    assert name not in payload
    assert payload["bookjeok.dropped_fields"] == 1


def test_원문이_칸에_섞여도_줄_어디에도_남지_않는다() -> None:
    marker = "표식7f3a 사용자가 한 말"
    record = _record(
        **request_log.fields(
            {name: marker for name in request_log.FIELDS} | {"원문": marker}
        )
    )

    line = request_log._JsonFormatter().format(record)

    assert "표식7f3a" not in line
    assert json.loads(line)["bookjeok.dropped_fields"] == len(request_log.FIELDS) + 1


def test_값이_None_인_칸은_없는_칸으로_본다() -> None:
    payload = _format({"bookjeok.llm.cost": None, "event.name": "llm.call"})

    assert "bookjeok.llm.cost" not in payload
    assert "bookjeok.dropped_fields" not in payload


def test_logger_의_extra_로_넘긴_칸이_줄에_실린다() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(request_log._JsonFormatter())
    logger = logging.getLogger("tests.request_log.fields")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.warning(
            "LLM 호출",
            extra=request_log.fields({"gen_ai.usage.output_tokens": 42}),
        )
    finally:
        logger.removeHandler(handler)

    payload = json.loads(stream.getvalue())
    assert payload["message"] == "LLM 호출"
    assert payload["gen_ai.usage.output_tokens"] == 42


def test_configure는_루트_로거_레벨을_LOG_LEVEL로_맞춘다() -> None:
    root = logging.getLogger()
    original_level, original_handlers = root.level, root.handlers
    try:
        request_log.configure("WARNING", "a1b2c3d")
        assert root.level == logging.WARNING
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, request_log._JsonFormatter)
        assert root.handlers[0].formatter.version == "a1b2c3d"
    finally:
        root.setLevel(original_level)
        root.handlers = original_handlers


# ---------------------------------------------------------------------------
# 접속 로그에서 주소의 ? 뒤를 지운다(#333)
# ---------------------------------------------------------------------------


def _access_record(path: str) -> logging.LogRecord:
    """uvicorn 이 접속 로그를 남길 때 만드는 기록과 같은 모양."""
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("10.0.0.1:51234", "GET", path, "1.1", 200),
        exc_info=None,
    )


def _logged(path: str) -> str:
    record = _access_record(path)
    assert request_log.drop_query_string(record) is True  # 기록 자체는 남긴다
    return record.getMessage()


def test_접속_로그에_주소의_물음표_뒤를_남기지_않는다() -> None:
    # 홈 추천은 GET 이라 사용자 번호와 산 책의 ISBN 이 주소에 실린다.
    line = _logged(
        "/recommendations/feed?user_id=123&surface=home"
        "&purchased_isbns=9788936434120,9788954651135"
    )

    assert line == '10.0.0.1:51234 - "GET /recommendations/feed HTTP/1.1" 200'
    assert "123" not in line.split('"')[1]
    assert "9788936434120" not in line


def test_물음표가_없는_주소는_그대로_남긴다() -> None:
    assert _logged("/health") == '10.0.0.1:51234 - "GET /health HTTP/1.1" 200'


def test_모양이_다른_기록은_건드리지_않는다() -> None:
    # uvicorn 이 형식을 바꿔도 로그를 남기다 죽으면 안 된다. 모르는 모양이면 그대로 둔다.
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="다른 형식 %s",
        args=("값?뒤",),
        exc_info=None,
    )

    assert request_log.drop_query_string(record) is True
    assert record.getMessage() == "다른 형식 값?뒤"


def test_configure가_접속_로그에_이_처리를_건다() -> None:
    access = logging.getLogger("uvicorn.access")
    root = logging.getLogger()
    before = (list(access.filters), list(root.handlers), root.level)
    try:
        request_log.configure("INFO")
        request_log.configure("INFO")  # 두 번 불러도 한 번만 걸린다

        assert access.filters.count(request_log.drop_query_string) == 1
    finally:
        access.filters, root.handlers = before[0], before[1]
        root.setLevel(before[2])
