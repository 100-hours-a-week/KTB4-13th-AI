"""LLM 을 한 번 부를 때마다 로그 한 줄(원장)을 남긴다(#755).

줄에는 어느 기능이 어느 모델을 불렀는지, 토큰·비용·걸린 시간, 어떻게 끝났는지만 싣는다. 프롬프트와 답, 예외
메시지는 싣지 않는다(칸은 request_log.FIELDS 의 이름과 꼴만 나간다).

게이트웨이(app/gateway/llm.py)가 체인을 부르는 동안 recording() 안에서 부른다. 그 안에서 시작한 채팅 모델 실행마다
한 줄이다. 재시도를 끄고 있어서(max_retries=0) 한 줄이 HTTP 호출 하나와 맞는다.

LangChain 콜백으로 모델 실행의 시작·첫 조각·끝·오류를 받는다. 다만 밖에서 취소된 호출(시간 제한, 연결 끊김)은
LangChain 이 끝을 알려 주지 않는다. 그래서 줄은 recording() 을 빠져나올 때 쓰고, 끝 소식이 없는 실행은 그때
본 예외로 결과를 정한다.
"""

import contextlib
import logging
import time
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import openai
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tracers.context import register_configure_hook

from app.core import request_log
from app.core.config import get_settings

logger = logging.getLogger(__name__)

EVENT_NAME = "llm.call"

# 모델을 만들 때(get_chat_model) metadata 에 실어 두는 표시. GPU 서버의 자체 서빙인지 가른다
SELF_HOSTED_KEY = "bookjeok_self_hosted"


@dataclass
class _Run:
    started: float
    request_model: str | None
    self_hosted: bool
    first_chunk: float | None = None
    finish: str | None = None
    ended: float | None = None
    error: BaseException | None = None
    message: Any = None


class _Collector(BaseCallbackHandler):
    """recording() 하나 동안 시작한 채팅 모델 실행을 모은다."""

    # 콜백을 스레드로 넘기지 않고 그 자리에서 부른다. 시각을 정확히 재고 순서가 뒤바뀌지 않게 한다
    run_inline = True

    def __init__(self, feature: str, stream: bool) -> None:
        self.feature = feature
        self.stream = stream
        self.runs: dict[UUID, _Run] = {}

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list,
        *,
        run_id: UUID,
        metadata: dict[str, Any] | None = None,
        invocation_params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        metadata = metadata or {}
        params = invocation_params or {}
        self.runs[run_id] = _Run(
            started=time.monotonic(),
            request_model=params.get("model") or metadata.get("ls_model_name"),
            self_hosted=bool(metadata.get(SELF_HOSTED_KEY)),
        )

    def on_llm_new_token(
        self, token: str, *, run_id: UUID, chunk: Any = None, **kwargs: Any
    ) -> None:
        run = self.runs.get(run_id)
        if run is None:
            return
        if run.first_chunk is None:
            run.first_chunk = time.monotonic()
        finish = (getattr(chunk, "generation_info", None) or {}).get("finish_reason")
        if finish and run.finish is None:
            # 공급자가 끝난 이유를 조각 여럿에 실으면 LangChain 이 합치며 글자를 이어 붙인다(stopstop). 처음 것을 쓴다
            run.finish = finish

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        run = self.runs.get(run_id)
        if run is None:
            return
        run.ended = time.monotonic()
        generations = response.generations[0] if response.generations else []
        if generations and isinstance(generations[0], ChatGeneration):
            run.message = generations[0].message

    def on_llm_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        run = self.runs.get(run_id)
        if run is not None:
            run.ended = time.monotonic()
            run.error = error

    def flush(self, seen: BaseException | None) -> None:
        """모은 실행마다 한 줄씩 쓴다. seen 은 recording() 을 빠져나오며 본 예외다."""
        now = time.monotonic()
        for run in self.runs.values():
            logger.info(
                "LLM 호출",
                extra=request_log.fields(self._fields(run, seen, now)),
            )
        self.runs.clear()

    def _fields(
        self, run: _Run, seen: BaseException | None, now: float
    ) -> dict[str, object]:
        outcome, error = _result(run, seen)
        ended = run.ended if run.ended is not None else now
        values: dict[str, object] = {
            "event.name": EVENT_NAME,
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": (
                "self_hosted"
                if run.self_hosted
                else get_settings().llm_provider or "openai"
            ),
            "gen_ai.request.model": run.request_model,
            "bookjeok.llm.feature": self.feature,
            "bookjeok.llm.self_hosted": run.self_hosted,
            "bookjeok.llm.stream": self.stream,
            "bookjeok.llm.outcome": outcome,
            "error.type": type(error).__name__ if error is not None else None,
            "bookjeok.duration_ms": round((ended - run.started) * 1000, 1),
            "bookjeok.first_byte_ms": (
                round((run.first_chunk - run.started) * 1000, 1)
                if run.first_chunk is not None
                else None
            ),
        }
        values.update(_response_fields(run.message, run.finish))
        return values


def _result(run: _Run, seen: BaseException | None) -> tuple[str, BaseException | None]:
    """한 실행이 어떻게 끝났는지(ok·error·timeout·cancelled)와 그 예외."""
    if run.ended is not None and run.error is None:
        return "ok", None
    error = run.error if run.error is not None else seen
    if error is None:
        # 끝 소식도 예외도 없이 멈췄다
        return "cancelled", None
    outcome = _outcome(error)
    if outcome == "cancelled" and seen is not None and _outcome(seen) == "timeout":
        # 흘려 받다 게이트웨이가 건 시간 제한(stream_json)에 걸리면 모델 실행 안에서는 취소로 보인다
        return "timeout", seen
    return outcome, error


def _outcome(error: BaseException) -> str:
    """예외 하나의 모양. 기능 쪽이 건 시간 제한이나 연결 끊김처럼 밖에서 끊은 것은 cancelled 다."""
    cause = error
    while cause is not None:
        # 게이트웨이가 바꿔 던진 시간 초과(LLMTimeoutError)는 원래 예외를 cause 로 단다
        if isinstance(cause, openai.APITimeoutError | TimeoutError):
            return "timeout"
        cause = cause.__cause__
    if not isinstance(error, Exception):
        # asyncio.CancelledError 등
        return "cancelled"
    return "error"


def _response_fields(message: Any, finish: str | None = None) -> dict[str, object]:
    """모델이 돌려준 메시지에서 모델·토큰·비용을 꺼낸다. 글(content)은 보지 않는다.

    LangChain 이 공급자 응답의 model·id·usage 를 메시지의 response_metadata 에 합쳐 둔다.
    """
    if message is None:
        return {}
    metadata = getattr(message, "response_metadata", None) or {}
    usage = getattr(message, "usage_metadata", None) or {}
    token_usage = metadata.get("token_usage")
    if not usage and isinstance(token_usage, dict):
        usage = _from_token_usage(token_usage)
    finish = finish or metadata.get("finish_reason")
    response_id = metadata.get("id")
    message_id = getattr(message, "id", None)
    if response_id is None and message_id and not message_id.startswith("lc_"):
        # 흘려 받은 답은 공급자가 준 id 가 메시지 id 로 온다. lc_ 로 시작하면 LangChain 이 붙인 것이다
        response_id = message_id
    return {
        "gen_ai.response.model": metadata.get("model_name"),
        "gen_ai.response.id": response_id,
        "gen_ai.response.finish_reasons": [finish] if finish else None,
        "gen_ai.usage.input_tokens": usage.get("input_tokens"),
        "gen_ai.usage.output_tokens": usage.get("output_tokens"),
        "gen_ai.usage.cache_read.input_tokens": (
            usage.get("input_token_details") or {}
        ).get("cache_read"),
        "gen_ai.usage.reasoning.output_tokens": (
            usage.get("output_token_details") or {}
        ).get("reasoning"),
        # OpenRouter 는 사용량에 비용(cost)을 싣는다. 다른 공급자는 없으면 비운다
        "bookjeok.llm.cost": (
            token_usage.get("cost") if isinstance(token_usage, dict) else None
        ),
    }


def _from_token_usage(token_usage: dict) -> dict:
    """공급자가 준 사용량(OpenAI 꼴)을 LangChain 의 usage_metadata 꼴로 옮긴다.

    흘려 받을 때 LangChain 은 기본 OpenAI 주소가 아니면 사용량을 읽지 않는다(stream_usage 가 꺼짐). OpenRouter 는
    그래도 마지막 조각에 사용량을 실어 보내서, 그 값을 그대로 읽는다.
    """
    prompt = token_usage.get("prompt_tokens_details") or {}
    completion = token_usage.get("completion_tokens_details") or {}
    return {
        "input_tokens": token_usage.get("prompt_tokens"),
        "output_tokens": token_usage.get("completion_tokens"),
        "input_token_details": {"cache_read": prompt.get("cached_tokens")},
        "output_token_details": {"reasoning": completion.get("reasoning_tokens")},
    }


_current: ContextVar[_Collector | None] = ContextVar("llm_ledger", default=None)
# 이 값이 차 있는 동안 LangChain 이 모든 실행에 이 처리기를 붙인다. 체인을 부르는 코드에 콜백을 넘기지 않아도 된다
register_configure_hook(_current, inheritable=True)


@contextlib.contextmanager
def recording(feature: str, *, stream: bool = False) -> Iterator[None]:
    """이 안에서 시작한 채팅 모델 실행마다 원장 한 줄을 남긴다.

    feature 는 게이트웨이를 부른 함수 이름, stream 은 흘려 받는 호출(stream_json)인지다.
    """
    collector = _Collector(feature, stream)
    token = _current.set(collector)
    seen: BaseException | None = None
    try:
        yield
    except BaseException as e:
        seen = e
        raise
    finally:
        _current.reset(token)
        try:
            collector.flush(seen)
        except Exception as e:  # noqa: BLE001 - 기록이 실패해도 호출 결과는 돌려준다
            # 예외 메시지에 값이 실릴 수 있어 종류만 남긴다
            logger.warning("LLM 호출 기록 실패(%s)", type(e).__name__)
