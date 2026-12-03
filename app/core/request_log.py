"""공통 로그 설정 — JSON 한 줄, X-Request-Id로 BE 로그와 잇는다(#202).

인프라 설계(docs/wiki/ai/7-infra-monitoring/design.md): "로그는 JSON 한 줄로
남긴다... X-Request-Id는 BE가 붙여 보내고, 없으면 AI가 만들어 응답 헤더로
돌려준다. BE 로그와 AI 로그를 이 키로 잇는다."

대화 원문·검색어·이미지를 로그 메시지에 안 담는 건 각 호출부(app/gateway/llm.py 등)의
책임이다 — 이 파일은 형식(JSON, request_id)만 맞춘다. 메시지 밖에 따로 싣는 칸은 이 파일이 정한 이름과
꼴(FIELDS)만 나간다(#755).

예외가 하나 있다. 접속 로그는 서버(uvicorn)가 직접 남겨서 호출부가 막을 수 없다. 주소의 ? 뒤를
여기서 지운다(#333).
"""

import contextvars
import json
import logging
import math
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)

# 받은 X-Request-Id를 길이 제한 없이 그대로 로그·응답 헤더에 쓰면, 아주 긴 값을
# 보내는 호출자 하나가 로그를 부풀릴 수 있다(리뷰 지적, #202). 다른 필드들의
# 상한(MAX_QUERY_CHARS 등)과 맞춰 200자로 둔다 — 이 값을 넘기면 BE가 보낸 값이
# 아니라고 보고 새로 만든다.
MAX_REQUEST_ID_LEN = 200


def new_request_id() -> str:
    return uuid.uuid4().hex


def incoming_request_id(header_value: str | None) -> str:
    """요청 헤더의 X-Request-Id를 쓸지, 새로 만들지 정한다."""
    if header_value and len(header_value) <= MAX_REQUEST_ID_LEN:
        return header_value
    return new_request_id()


def set_request_id(request_id: str) -> contextvars.Token:
    """미들웨어가 요청 시작 때 부른다. 반환값은 reset_request_id에 그대로 넘긴다."""
    return _request_id.set(request_id)


def reset_request_id(token: contextvars.Token) -> None:
    """미들웨어가 요청이 끝난 뒤(성공이든 예외든) 부른다 — 다음 요청에 값이 안 새게 한다."""
    _request_id.reset(token)


def current_request_id() -> str | None:
    """요청 처리 중이 아니면(예: 기동 로그, 배치 작업) None."""
    return _request_id.get()


# 모든 줄에 싣는 서비스 이름(#755). 같은 로그 그룹에 다른 서비스 줄이 섞여도 이 서버 줄만 고를 수 있게 한다.
SERVICE_NAME = "bookjeok-ai"


# 칸에 넣을 수 있는 글자: 영문·숫자와 _ . : / { } - 만, 120자까지. 모델 이름(openai/gpt-4o-mini), 경로 틀
# (/books/{isbn}), 예외 이름 같은 값은 들어가고, 띄어쓰기나 한글이 든 문장은 못 들어간다.
_WORD = re.compile(r"[A-Za-z0-9_.:/{}\-]{1,120}")


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _number(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _flag(value: object) -> bool:
    return isinstance(value, bool)


def _word(value: object) -> bool:
    return isinstance(value, str) and _WORD.fullmatch(value) is not None


def _words(value: object) -> bool:
    return (
        isinstance(value, list | tuple) and len(value) <= 8 and all(map(_word, value))
    )


# 로그 줄에 따로 실을 수 있는 칸(#755). 여기 없는 이름이나, 꼴이 다른 값은 내보내지 않는다. 사용자 말·프롬프트·
# 답 같은 원문이 칸에 섞여 나가지 않게 하려는 것이다. 이름은 OpenTelemetry 규약(gen_ai.*·http.*·error.type)을
# 따르고, 규약에 없는 것은 bookjeok. 을 붙인다. gen_ai.* 규약은 아직 개발 단계라 이름이 바뀔 수 있다.
FIELDS: dict[str, Callable[[object], bool]] = {
    # 무슨 줄인지(LLM 호출 한 줄, 요청 한 줄)
    "event.name": _word,
    # LLM 호출
    "gen_ai.operation.name": _word,
    "gen_ai.provider.name": _word,
    "gen_ai.request.model": _word,
    "gen_ai.response.model": _word,
    "gen_ai.response.id": _word,
    "gen_ai.response.finish_reasons": _words,
    "gen_ai.usage.input_tokens": _count,
    "gen_ai.usage.output_tokens": _count,
    "gen_ai.usage.cache_read.input_tokens": _count,
    "gen_ai.usage.reasoning.output_tokens": _count,
    "bookjeok.llm.feature": _word,  # 게이트웨이를 부른 함수
    "bookjeok.llm.self_hosted": _flag,  # GPU 서버의 자체 서빙인가
    "bookjeok.llm.stream": _flag,
    "bookjeok.llm.outcome": _word,  # ok·error·timeout·cancelled
    "bookjeok.llm.cost": _number,  # 공급자가 준 비용. 규약에 비용 칸이 없다
    # 요청
    "http.route": _word,
    "http.request.method": _word,
    "http.response.status_code": _count,
    "bookjeok.degraded": _word,  # X-Degraded 값
    # 둘 다
    "error.type": _word,
    "bookjeok.duration_ms": _number,
    "bookjeok.first_byte_ms": _number,
}

_FIELDS_ATTR = "bookjeok_fields"


def fields(values: Mapping[str, object]) -> dict[str, object]:
    """logger 의 extra 로 넘길 칸을 만든다. 예: logger.info("LLM 호출", extra=request_log.fields({...})).

    값이 None 인 칸은 없는 칸으로 본다(공급자가 토큰 수를 안 준 때 등).
    """
    return {_FIELDS_ATTR: dict(values)}


def _allowed(values: Mapping[str, object]) -> tuple[dict[str, object], int]:
    """FIELDS 에 맞는 칸만 고르고, 버린 칸 수를 함께 돌려준다."""
    kept: dict[str, object] = {}
    dropped = 0
    for name, value in values.items():
        if value is None:
            continue
        check = FIELDS.get(name)
        if check is not None and check(value):
            kept[name] = list(value) if isinstance(value, tuple) else value
        else:
            dropped += 1
    return kept, dropped


_request_logger = logging.getLogger("app.request")

# 요청 한 줄을 남기지 않는 경로. 로드밸런서가 몇 초마다 부른다
QUIET_ROUTES = frozenset({"/health"})


def track(request: Any, response: Any, started: float, request_id: str) -> None:
    """응답을 다 보낸 뒤 요청 한 줄(경로 틀·상태·첫 바이트·전체 시간·축소 응답)을 남긴다(#755).

    미들웨어가 call_next 뒤에 부른다. 그때가 첫 바이트(헤더)가 나갈 수 있는 때고, 흘려 보내는 응답(챗봇)은 본문을
    다 보내야 끝이라 본문을 감싸 끝에서 쓴다. 주소는 남기지 않고 경로 틀(/books/{isbn})만 남긴다. 맞는 경로가
    없으면(404 등) 경로 칸을 비운다.
    """
    route = getattr(request.scope.get("route"), "path", None)
    if route in QUIET_ROUTES:
        return
    first_byte = time.monotonic()
    values = {
        "event.name": "http.request",
        "http.request.method": request.method,
        "http.route": route,
        "http.response.status_code": response.status_code,
        "bookjeok.degraded": response.headers.get("X-Degraded"),
        "bookjeok.first_byte_ms": round((first_byte - started) * 1000, 1),
    }

    def write(error: BaseException | None) -> None:
        values["bookjeok.duration_ms"] = round((time.monotonic() - started) * 1000, 1)
        values["error.type"] = type(error).__name__ if error is not None else None
        # 본문을 보내는 때는 미들웨어가 요청 id 를 이미 되돌린 뒤라 다시 건다
        token = set_request_id(request_id)
        try:
            _request_logger.info("요청", extra=fields(values))
        finally:
            reset_request_id(token)

    body = getattr(response, "body_iterator", None)
    if body is None:
        write(None)
        return

    async def wrapped() -> AsyncIterator[Any]:
        error: BaseException | None = None
        try:
            async for chunk in body:
                yield chunk
        except BaseException as e:
            # 받는 쪽이 끊으면 여기로 온다
            error = e
            raise
        finally:
            write(error)

    response.body_iterator = wrapped()


class _JsonFormatter(logging.Formatter):
    """로그 한 줄을 JSON 객체로 낸다.

    version 은 배포된 커밋(RELEASE_SHA)이다. 모든 줄에 실어서, 배포 전후를 시각이 아니라 이 값으로 가른다(#755).
    """

    def __init__(self, version: str = "dev") -> None:
        super().__init__()
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": current_request_id(),
            "service.name": SERVICE_NAME,
            "service.version": self.version,
        }
        if extra := getattr(record, _FIELDS_ATTR, None):
            kept, dropped = _allowed(extra)
            payload.update(kept)
            if dropped:
                # 버린 칸의 이름·값은 싣지 않는다. 수만 남겨 코드가 잘못 넘긴 것을 알아차리게 한다
                payload["bookjeok.dropped_fields"] = dropped
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


# uvicorn 이 요청마다 접속 로그를 남기는 로거.
_ACCESS_LOGGER = "uvicorn.access"


def drop_query_string(record: logging.LogRecord) -> bool:
    """접속 로그에서 주소의 ? 뒤를 지운다(#333). 로그 필터로 건다.

    uvicorn 은 주소 전체를 적는다. ④ 홈 추천은 GET 이라 사용자 번호와 그 사용자가 산 책의 ISBN 이
    주소에 실려서, 그대로 두면 누가 무엇을 샀는지가 요청마다 로그에 쌓인다. 로그는 탈퇴하거나
    동의를 철회해도 지워지지 않는다.

    항상 True 를 돌려준다(기록은 남긴다). uvicorn 이 남기는 모양(주소가 셋째 값인 다섯 값)이
    아니면 건드리지 않는다. 형식이 바뀌어도 로그를 남기다 요청이 죽지 않게 한다.
    """
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
    return True


def configure(level: str, version: str = "dev") -> None:
    """서버가 뜰 때 한 번 부른다. version 은 배포된 커밋(RELEASE_SHA)이다.

    전에는 아무것도 안 불러서 LOG_LEVEL 설정값이 그냥 무시되고(파이썬 로깅 기본
    레벨은 WARNING이라) INFO 로그가 하나도 안 나갔다.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(_JsonFormatter(version))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    # 같은 필터를 두 번 걸어도 한 번만 걸린다(logging.Logger.addFilter).
    logging.getLogger(_ACCESS_LOGGER).addFilter(drop_query_string)
