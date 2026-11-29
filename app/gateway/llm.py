import asyncio
import contextlib
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Literal

import openai
from langchain_core.language_models import BaseChatModel, FakeListChatModel
from langchain_core.messages import BaseMessage
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import OpenAIRefusalError

from app.core.config import get_settings
from app.gateway import ledger, reranker

logger = logging.getLogger(__name__)


class LLMUnavailableError(Exception):
    """LLM 호출이 실패했을 때. 호출자(예: chat.py)가 degraded 처리 여부를 결정한다.

    provider 전용 예외(openai.APIError 등)를 여기서 이 타입으로 바꿔 던져서,
    호출하는 쪽은 어떤 provider를 쓰는지 몰라도 되게 한다(게이트웨이 원칙).
    """


class LLMTimeoutError(LLMUnavailableError):
    """LLM 이 제한 시간(LLM_TIMEOUT_SECONDS) 안에 답하지 못했다.

    명세는 시간 초과(504)와 그 밖의 장애(503)를 나눠 답하게 한다(⑤, #371). LLMUnavailableError
    의 하위 타입이라, 둘을 가르지 않는 호출부(③)는 지금처럼 LLMUnavailableError 하나만 잡으면 된다.
    """


# ⑧ /health 의 llm 칸이 읽는 값. health가 호출될 때마다 LLM에 핑을 보내면
# 비용·지연이 붙으므로, ③ 등 실제 요청이 invoke_chain을 지날 때 관측한 최근
# 성공/실패를 대신 재사용한다. 기동 직후(첫 채팅 요청 전)엔 아직 관측된 실패가
# 없으니 낙관적으로 ok로 시작한다.
_llm_ok = True


def last_known_status() -> Literal["ok", "unavailable"]:
    """⑧ /health 의 llm 칸에 쓰는 값. 실시간 점검이 아니라 최근 관측값이다."""
    return "ok" if _llm_ok else "unavailable"


def get_chat_model(
    *,
    json_mode: bool = True,
    model_id: str | None = None,
    temperature: float | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout_seconds: float | None = None,
) -> BaseChatModel:
    """체인(`프롬프트 | 모델 | 파서`)에 끼울 채팅 모델을 만든다.

    타임아웃·재시도·JSON 모드 같은 설정을 이 함수 한 곳에만 둬서, 체인을 쓰는
    호출부(③⑤⑦)가 몇 개가 되든 이 설정이 갈라지지 않게 한다.

    json_mode: 답을 JSON 객체로 고정한다(기본). 도구 호출(bind_tools)을 쓰는
        호출부는 False로 끈다 — response_format이 실리면 langchain-openai가
        chat.completions.parse 경로로 보내는데, 이 경로는 strict가 아닌 도구를
        네트워크 호출 전에 ValueError로 거부한다(#345, langchain-openai 1.6.2).
    model_id: 이 호출부만 다른 모델을 쓴다. 없으면 LLM_MODEL_ID. 환경변수를 바꾸면
        ③ 평가의 기준 모델까지 같이 움직이므로 호출부 단위로 고르게 한다.
    temperature: 이 호출부만 온도를 정한다. 없으면 보내지 않아 모델의 기본값이다(⑤만
        낮춘다, #433).
    base_url: 이 호출부만 다른 OpenAI 호환 서버(GPU 서버의 vLLM 등 자체 서빙)로 보낸다. 없으면
        LLM_BASE_URL. 주면 외부 API 키 대신 api_key 를 보내고 OpenRouter 전용 설정(ZDR)은 싣지
        않는다 — 외부 API 키를 다른 서버로 보내지 않으려는 것이다(#569).
    timeout_seconds: 이 호출부만 시간 제한을 정한다. 없으면 LLM_TIMEOUT_SECONDS.
    """
    settings = get_settings()
    self_hosted = bool(base_url)

    if settings.llm_mock:
        return FakeListChatModel(responses=['{"mock": true}'])  # 개발 중 가짜 응답

    # OpenRouter 전용: 이 요청을 ZDR(Zero Data Retention) 정책을 가진 엔드포인트로만
    # 라우팅한다(개인정보 국외이전 동의서에 "미저장"이라고 쓰려면 실제로 켜져 있어야
    # 함). OpenRouter가 읽는 자리는 요청 바디 최상위의 "provider" 키라서 model_kwargs가
    # 아니라 extra_body로 보내야 한다 — model_kwargs는 OpenAI 표준 파라미터 전용이고,
    # 여기에 비표준 파라미터를 넣으면 API 에러가 난다(langchain_openai 자체 경고).
    # 게이트웨이가 provider를 안 가리는 원칙(위 주석 참고)과 어긋나 보이지만, ZDR은
    # OpenRouter에만 있는 개념이라 provider 분기가 불가피하다.
    # 주의: ZDR과 도구 호출을 같이 지원하는 엔드포인트는 모델마다 다르다. 2026-10-12
    # 실측으로 openai/gpt-4o-mini는 ZDR+도구가 404(데이터 정책 단계에서 0개), gpt-4o·
    # gpt-5.4-mini·gpt-5.4-nano는 됐다(#345). 도구를 쓰는 호출부는 model_id로 고른다.
    extra_body = (
        {"provider": {"zdr": True}}
        if settings.llm_provider == "openrouter" and not self_hosted
        else None
    )

    if self_hosted:
        # vLLM 은 키 검사를 켠 서버에서만 키를 본다. SDK 가 빈 값을 거부해 "EMPTY" 로 채운다
        key = api_key or "EMPTY"
    else:
        # EXTERNAL_AI_API_KEY가 비어 있으면(Ollama처럼 검사 안 하는 provider)
        # SDK가 그래도 값을 요구하므로 "ollama"로 채운다. Gemini 등 실제로
        # 키를 검사하는 provider는 .env에 EXTERNAL_AI_API_KEY만 채우면 된다 —
        # base_url·model_id와 함께 이 셋만 바뀌면 되도록 게이트웨이가 provider를
        # 안 가리게 짜여 있다(파일 상단 주석 참고).
        key = settings.external_ai_api_key or "ollama"

    return ChatOpenAI(
        model=model_id or settings.llm_model_id,
        base_url=base_url or settings.llm_base_url,
        api_key=key,
        timeout=timeout_seconds or settings.llm_timeout_seconds,
        # 명세: 생성 경로 상한 30초, 넘으면 504. max_retries 기본값은 None이라
        # OpenAI SDK 기본 재시도(2회)가 살아나고, 재시도 사이 대기시간까지 더해져
        # timeout 값만으로는 상한을 보장 못 한다. 재시도는 끄고 timeout 하나로
        # 상한을 정확히 맞춘다.
        max_retries=0,
        temperature=temperature,
        model_kwargs={"response_format": {"type": "json_object"}} if json_mode else {},
        extra_body=extra_body,
        # LLM 호출 기록(ledger)이 자체 서빙 호출을 가르는 표시. 요청에는 실리지 않는다
        metadata={ledger.SELF_HOSTED_KEY: self_hosted},
    )


def report_models() -> None:
    """서버가 뜰 때 기능마다 실제로 쓰는 모델을 한 줄로 남기고, 기능별 설정이 빈 곳은 경고한다.

    기능별 설정(⑤·③ 새 요청 판정·⑦)은 비어 있으면 아무 말 없이 공용 LLM_MODEL_ID 로 돈다. dev·운영
    설정에 빠져 있어서 ⑦ 이 평가한 모델 대신 공용 gpt-4o 로 돌고 있었는데 아무도 몰랐다(#525). 배포
    로그에서 바로 보이게 한다. 모델 이름을 코드 기본값으로 두지 않는 것은 모델 ID 형식이 공급자마다
    달라서다(로컬 Ollama 등, 위 get_chat_model 의 게이트웨이 원칙).
    """
    # decision 이 이 모듈의 예외를 쓰므로 위에서 가져오면 서로를 부른다
    from app.gateway import decision

    settings = get_settings()
    if settings.llm_mock:
        # 가짜 응답만 쓰므로 어느 모델도 부르지 않는다
        return
    shared = settings.llm_model_id or "(비어 있음)"
    jev = decision.enabled()
    own_models = [
        ("EXTRACTION_LLM_MODEL_ID", "⑤ 취향 뽑기", settings.extraction_llm_model_id),
        ("RELATION_LLM_MODEL_ID", "③ 새 요청 판정", settings.relation_llm_model_id),
        ("AGENT_LLM_MODEL_ID", "⑦ 쇼핑 에이전트", settings.agent_llm_model_id),
    ]
    if jev:
        # Jev 로 물으면 새 요청 판정은 이 모델을 안 쓴다
        own_models = [m for m in own_models if m[0] != "RELATION_LLM_MODEL_ID"]
    parts = [f"공용 {shared}"]
    if jev:
        parts.append(f"③ 문지기·새 요청 판정 {settings.jev_model_id}")
    elif reason := decision.skip_reason(settings):
        logger.warning(
            "CHAT_JUDGE 가 jev 지만 %s — ③ 판정 두 개는 LLM 으로 묻습니다", reason
        )
    if reranker.enabled():
        parts.append(f"③ 후보 리랭커 {settings.reranker_model_id}")
    elif reason := reranker.skip_reason(settings):
        logger.warning(
            "CHAT_RERANKER 를 켰지만 %s — ③ 후보는 검색 순서로 자릅니다", reason
        )
    for name, feature, model_id in own_models:
        parts.append(f"{feature} {model_id or '공용'}")
        if not model_id:
            logger.warning(
                "%s 가 비어 있어 %s도 공용 LLM_MODEL_ID(%s)로 돕니다",
                name,
                feature,
                shared,
            )
    if settings.extraction_self_hosted_mode == "on":
        # 서버 안쪽 주소는 로그에 남기지 않고 모델 이름만 남긴다
        missing = [
            name
            for name, value in (
                (
                    "EXTRACTION_SELF_HOSTED_BASE_URL",
                    settings.extraction_self_hosted_base_url,
                ),
                (
                    "EXTRACTION_SELF_HOSTED_MODEL_ID",
                    settings.extraction_self_hosted_model_id,
                ),
            )
            if not value
        ]
        if missing:
            logger.warning(
                "EXTRACTION_SELF_HOSTED_MODE 가 on 인데 %s 가 비어 있어 ⑤ 취향 뽑기는 API 만 씁니다",
                "·".join(missing),
            )
        else:
            parts.append(
                f"⑤ 취향 뽑기 자체 서빙 {settings.extraction_self_hosted_model_id}"
                "(실패하면 API)"
            )
    logger.info("LLM 모델: %s", ", ".join(parts))


def message_text(message: BaseMessage) -> str:
    """모델이 돌려준 메시지에서 글자만 꺼낸다. 체인에서 모델 다음 칸에 끼운다."""
    if not isinstance(message.content, str):
        # AIMessage.content 타입은 str | list. JSON 모드에선 str이 정상이고,
        # 그 밖의 형태는 쓸 수 없는 응답이라 LLMUnavailableError로 통일해
        # degraded 처리 경로를 하나로 유지한다.
        raise LLMUnavailableError("LLM 응답에 문자열 content가 없음")
    return message.content


async def invoke_chain(chain: Runnable, inputs: Any) -> Any:
    """체인을 실행하고, provider 예외를 LLMUnavailableError로 바꿔 던진다.

    체인을 직접 ainvoke 하면 호출부가 openai 예외를 알아야 한다. 체인은 반드시
    이 함수로 실행해서 게이트웨이 원칙(호출부는 provider를 모른다)을 지킨다.

    성공·실패를 last_known_status()가 읽는 _llm_ok에도 남긴다 — ⑧ /health가
    이 값을 재사용하므로, 이 함수를 거치지 않고 체인을 부르면 health가 최근
    상태를 놓친다.
    """
    with _llm_call():
        return await chain.ainvoke(inputs)


async def invoke_chain_with_fallback(
    chain: Runnable, fallback: Runnable, inputs: Any
) -> Any:
    """chain 을 부르고, LLM 장애(시간 초과 포함)로 끝나면 fallback 으로 한 번 더 부른다.

    자체 서빙 LLM(GPU 서버) 뒤에 지금 API 를 받쳐 두는 데 쓴다(#569). 스팟 GPU 는 회수될 수 있어서다.
    LLM 장애가 아닌 예외(코드 결함)는 다시 부르지 않고 그대로 던진다.

    둘을 합친 시간도 LLM_TIMEOUT_SECONDS 안에 들게 한다. 명세는 생성 30초를 넘기면 504 로 답하게
    하는데, chain 이 실패하기까지 기다린 시간에 fallback 시간을 다 더하면 그 상한을 넘는다. 그래서
    chain 쪽 모델의 시간 제한은 짧게 둔다.
    """
    try:
        async with asyncio.timeout(get_settings().llm_timeout_seconds):
            try:
                return await invoke_chain(chain, inputs)
            except LLMUnavailableError as e:
                # 예외 메시지에는 모델이 쓴 글이 실릴 수 있어(#202) 종류만 남긴다
                logger.warning(
                    "먼저 부른 LLM 이 답하지 못해(%s) 받쳐 둔 LLM 으로 다시 부른다",
                    type(e).__name__,
                )
                return await invoke_chain(fallback, inputs)
    except TimeoutError as e:
        raise LLMTimeoutError(
            "LLM 이 제한 시간 안에 답하지 못했다(다시 부른 것 포함)"
        ) from e


async def stream_json(
    chain: Runnable, inputs: Any, on_text: Callable[[str], Awaitable[None]]
) -> dict:
    """체인(`프롬프트 | 모델`)을 흘려 받으며, 지금까지 온 글 전체를 조각마다 on_text 에 넘긴다.

    다 받은 글은 parse_json_response 로 읽어 돌려준다. 결과와 예외는 `프롬프트 | 모델 |
    message_text | parse_json_response` 를 invoke_chain 으로 부른 것과 같다(SSE, AI #236).

    흘려 받으면 SDK 의 timeout 이 "조각 사이 대기"에만 걸려 한 호출 전체가 상한(명세: 생성 30초)을
    넘을 수 있다. 그래서 호출 전체에 같은 시간을 따로 건다.
    """
    text = ""
    with _llm_call():
        try:
            async with asyncio.timeout(get_settings().llm_timeout_seconds):
                async for chunk in chain.astream(inputs):
                    # 끝 알림 조각처럼 글 없이 오는 조각도 있다
                    if piece := message_text(chunk):
                        text += piece
                        await on_text(text)
        except TimeoutError as e:
            raise LLMTimeoutError("LLM 이 제한 시간 안에 다 쓰지 못했다") from e
        return parse_json_response(text)


@contextlib.contextmanager
def _llm_call() -> Iterator[None]:
    """체인을 부르는 동안 그 안에서 부른 모델마다 호출 기록 한 줄을 남기고(#755), provider 예외를 바꾼다."""
    feature, stream = _caller()
    with ledger.recording(feature, stream=stream), _provider_errors():
        yield


_SKIPPED = {__name__, "contextlib"}


def _caller() -> tuple[str, bool]:
    """게이트웨이를 부른 함수 이름(app. 을 뗀 모듈.함수)과, 그 길에 stream_json 이 있었는지.

    호출부마다 이름을 넘기게 하지 않으려고 부른 쪽 프레임을 거슬러 읽는다. 이 모듈·contextlib·asyncio(wait_for 등)는
    건너뛴다.
    """
    frame = sys._getframe(1)
    stream = False
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module not in _SKIPPED and module.split(".")[0] != "asyncio":
            return f"{module.removeprefix('app.')}.{frame.f_code.co_name}", stream
        stream = stream or frame.f_code.co_name == "stream_json"
        frame = frame.f_back
    return "unknown", stream


@contextlib.contextmanager
def _provider_errors() -> Iterator[None]:
    """provider 예외를 LLMUnavailableError 로 바꾸고, 결과를 ⑧ /health 가 읽는 _llm_ok 에 남긴다."""
    global _llm_ok
    try:
        yield
    except (openai.APIError, OpenAIRefusalError) as e:
        # 연결 끊김·타임아웃·rate limit·5xx 전부 APIError 하위. langchain-openai는
        # 이걸 OpenAIConnectionError·OpenAITimeoutError 등으로 감싸 던지는데,
        # 그중 OpenAIRefusalError만 Exception을 직접 상속해서 APIError로는 안
        # 잡히므로 따로 적는다. 이건 with_structured_output 경로에서 던져진다
        # (지금 json_object 경로에선 거부가 빈 content로 와서 parse 단계에서 걸림).
        _llm_ok = False
        # openai 의 시간 초과 예외는 연결 실패 예외의 하위 타입이라 먼저 가려낸다.
        if isinstance(e, openai.APITimeoutError):
            raise LLMTimeoutError(str(e)) from e
        raise LLMUnavailableError(str(e)) from e
    except (IndexError, KeyError, TypeError) as e:
        # OpenAI 호환 서버가 choices를 빈 목록·null로 줄 때,
        # langchain-openai는 이걸 감싸지 않고 그대로 던진다.
        _llm_ok = False
        raise LLMUnavailableError(f"LLM 응답 형식이 잘못됨: {e}") from e
    except LLMUnavailableError:
        # message_text·parse_json_response가 체인 안(같은 ainvoke 호출)에서 직접
        # 던진 경우 — 위 두 except에 안 걸리고 여기로 온다.
        _llm_ok = False
        raise
    _llm_ok = True


async def complete(prompt: str) -> str:
    """프롬프트 문자열 하나를 보내 답 문자열을 받는다. 체인이 필요 없는 호출용."""
    return await invoke_chain(get_chat_model() | message_text, prompt)


def parse_json_response(raw: str) -> dict:
    """모델이 준 문자열(complete() 결과, 또는 체인의 message_text 다음 칸)에서 JSON을 꺼내 파싱한다.

    로컬 소형 모델은 종종 ```json ... ``` 코드블록이나 설명 문장으로 JSON을
    감싸서 준다. 첫 `{`부터 마지막 `}`까지만 잘라내면 이런 겉치레를 대부분
    걷어낼 수 있다. 그래도 JSON이 아니면 LLMUnavailableError로 통일한다 —
    호출하는 쪽 입장에선 "연결 실패"든 "이상한 응답"이든 결국 "쓸 수 있는
    답을 못 받았다"는 같은 상황이라 degraded 처리 경로를 하나로 합칠 수 있다.
    """
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end < start:
        # 답 글자를 그대로 예외 메시지에 실으면 logger.exception(chat.py)이 그걸
        # 그대로 ERROR 로그에 남긴다. 모델이 JSON 대신 사용자 발화를 되풀이해
        # 답할 때가 있어(실제 재현), 대화 원문이 로그에 남는 셈이 된다 — 명세는
        # 대화 원문을 로그에서 가리라고 한다(#202). 글자 수만 남긴다.
        raise LLMUnavailableError(f"LLM 응답에서 JSON을 찾을 수 없음(길이 {len(raw)})")

    try:
        return json.loads(raw[start : end + 1])
    except json.JSONDecodeError as e:
        raise LLMUnavailableError(f"LLM 응답이 유효한 JSON이 아님: {e}") from e
