import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.chat import popular, reading_graph
from app.core import cursor, db, request_log, responses
from app.core.auth import Unauthorized, verify_service_token, warn_if_disabled
from app.core.config import get_settings
from app.feed import build_queue
from app.gateway import decision, embedding, llm, reranker
from app.profile import kafka_consumer, labels
from app.routers import (
    agent,
    chat,
    embeddings,
    extractions,
    feed,
    profile,
    search,
    shelf,
)

logger = logging.getLogger(__name__)

# 전엔 이걸 아무도 안 불러서 LOG_LEVEL 설정값이 무시되고(파이썬 로깅 기본
# 레벨은 WARNING) INFO 로그가 하나도 안 나갔다(#202). 요청 처리 전에 한 번만
# 걸면 된다 — 각 모듈의 logging.getLogger(__name__)는 핸들러를 안 갖고 루트로
# 전파만 하므로, import 순서와 무관하게 여기 건 핸들러를 그대로 물려받는다.
request_log.configure(get_settings().log_level, get_settings().release_sha)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 앱이 뜰 때
    cursor.check_key()
    warn_if_disabled()
    # 기능마다 어느 모델로 도는지 배포 로그에 남긴다. DB 에 못 붙어도 보이게 그 앞에서 부른다(#525).
    llm.report_models()
    await db.connect()
    # 색인이 빠지면 에러 없이 검색·피드만 느려진다. 배포 로그에서 바로 보이게 한다.
    async with db.get_pool().acquire() as conn:
        await db.report_missing_indexes(conn)
    # 임베딩 모델을 미리 읽어 둔다. 첫 요청에서 읽으면 그 요청만 수 초 걸리고,
    # 모델 파일이 없거나 차원이 어긋난 것도 첫 호출에서야 드러난다.
    try:
        await asyncio.to_thread(embedding.load_model)
    except Exception:
        # 모델이 없어도 DB 작업과 ⑧ /health 는 계속 돌아야 한다.
        # 상태는 /health 의 embedding 칸이 unavailable 로 알린다.
        logger.exception("임베딩 모델 예열 실패")
    else:
        # ⑥ 요청 중에는 모델을 부르지 않으므로 라벨 벡터를 여기서 미리 만든다.
        await labels.load()
    # ③ 책 추천 에이전트의 함께 대출·마니아 그래프. 켰을 때만 읽는다(약 45MB). 파일이 없으면 그래프 갈래 없이 돈다
    if get_settings().chat_agent:
        reading_graph.install(
            await asyncio.to_thread(
                reading_graph.load, get_settings().reading_graph_path
            )
        )
    # ③ 분야만 말한 요청의 많이 읽힌 책(#514, 약 9천 권·파일 53KB). 파일이 없으면 그런 요청도 검색으로 찾는다
    if path := get_settings().popular_books_path:
        popular.install(await asyncio.to_thread(popular.load, path))
    # 프로필 계산 뒤 홈 목록을 뒤에서 만드는 일꾼(#580)
    build_queue.start()
    # 카프카로 오는 프로필 계산 요청(#666). 켰을 때만 뒤에서 띄운다. 계산이 DB 와 위 일꾼을 쓰므로 그 뒤에 띄운다.
    # 브로커에 못 붙어도 서버는 뜨고 소비자만 다시 붙는다
    kafka_consumer.start(get_settings())
    yield
    # 앱이 내려갈 때. 소비자가 일꾼과 연결 풀을 쓰므로 소비자부터, 그다음 일꾼을 멈춘다
    await kafka_consumer.stop()
    await build_queue.stop()
    await decision.aclose()
    await reranker.aclose()
    await db.disconnect()


app = FastAPI(lifespan=lifespan)


@app.exception_handler(Unauthorized)
async def _unauthorized_handler(request: Request, exc: Unauthorized) -> JSONResponse:
    return responses.error(401, "unauthorized")


@app.exception_handler(Exception)
async def _unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """마지막 방어선 — `_request_id_middleware`보다 바깥(Starlette ServerErrorMiddleware)에서 돈다.

    안 걸면 FastAPI 기본 500(text/plain `Internal Server Error`)이 나가 계약이
    깨진다(#201). `_request_id_middleware`가 대부분의 예외를 이미 잡아 처리하므로
    보통은 여기까지 안 온다 — 미들웨어 자체가 실패하는 극히 드문 경우를 위한
    안전망이다.
    """
    logger.exception("처리하지 못한 예외")
    return responses.error(500, "internal_server_error")


@app.middleware("http")
async def _request_id_middleware(request: Request, call_next):
    """X-Request-Id를 받거나 만들어 로그에 잇고 응답 헤더로 돌려준다(#202, 명세 공통 규약).

    BE 로그와 AI 로그를 이 값으로 잇는다(인프라 설계 문서). request_log의
    ContextVar에 담아두면, 이 요청을 처리하는 동안 어디서 로그를 찍든(라우터 ·
    게이트웨이 등, logger 인스턴스를 따로 안 넘겨도) 같은 request_id가 찍힌다.

    처리 못 한 예외는 여기서 직접 잡는다 — 위 `@app.exception_handler(Exception)`은
    Starlette `ServerErrorMiddleware`가 이 미들웨어 "바깥"에서 돌려서, 거기로 넘기면
    응답에 X-Request-Id를 못 붙이고 그 오류 로그의 request_id도 이미 reset된 뒤라
    null로 남는다(리뷰 지적 — #201+#202를 합쳐 실측 확인됨). 여기서 잡아야 둘 다 붙는다.
    """
    request_id = request_log.incoming_request_id(request.headers.get("X-Request-Id"))
    token = request_log.set_request_id(request_id)
    started = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("처리하지 못한 예외")
        response = responses.error(500, "internal_server_error")
    finally:
        request_log.reset_request_id(token)
    response.headers["X-Request-Id"] = request_id
    # 요청마다 한 줄(경로 틀·상태·시간)을 남긴다(#755)
    request_log.track(request, response, started, request_id)
    return response


_auth_required = [Depends(verify_service_token)]

# --- 로컬 개발 전용 CORS 시작 — dev/ 테스트 화면이 브라우저에서 직접 이 서버를
# fetch() 하기 위함. DEV_CORS_ORIGINS가 비어있으면(운영 기본값) 아무 효과 없다.
# BE 연동을 시작하면 이 블록과 dev/ 폴더를 함께 삭제한다.
_dev_cors_origins = get_settings().dev_cors_origins
if _dev_cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in _dev_cors_origins.split(",")],
        allow_methods=["POST"],
        allow_headers=["*"],
    )
# --- 로컬 개발 전용 CORS 끝 ---

app.include_router(agent.router, dependencies=_auth_required)
app.include_router(chat.router, dependencies=_auth_required)
app.include_router(extractions.router, dependencies=_auth_required)
app.include_router(search.router, dependencies=_auth_required)
app.include_router(embeddings.router, dependencies=_auth_required)
app.include_router(feed.router, dependencies=_auth_required)
app.include_router(profile.router, dependencies=_auth_required)
app.include_router(shelf.router, dependencies=_auth_required)


@app.get("/health")
async def health():
    settings = get_settings()

    components = {
        "gateway": "ok",
        "database": "ok" if await db.check_database() else "unavailable",
        "vector_index": "ok" if await db.check_vector_index() else "unavailable",
        # 모델이 메모리에 올라와 있는지만 본다. 점검마다 실제로 임베딩을 돌리면
        # 헬스체크가 CPU 를 잡아먹어 정작 요청 처리가 느려진다.
        "embedding": "ok" if embedding.is_loaded() else "unavailable",
        # health 호출마다 LLM에 핑을 보내면 비용·지연이 붙으므로, ③이 실제
        # 요청에서 관측한 최근 성공/실패를 재사용한다(app/gateway/llm.py).
        "llm": llm.last_known_status(),
    }

    # database 가 죽으면 조회 경로가 통째로 불가능해 트래픽에서 빼야 한다.
    # embedding 이 없으면 ① 은 키워드 전용(X-Degraded: keyword-only)으로 계속 응답하므로
    # down 이 아니라 degraded 다. ④ 는 임베딩 모델을 쓰지 않는다 — 책 벡터 조회가 안 될 때
    # 규칙 점수만으로(X-Degraded: rule-only) 답한다.
    # llm 이 죽어도 ③이 degraded 200으로 흡수해 응답은 계속되므로 마찬가지로
    # down 이 아니라 degraded 다.
    if components["database"] != "ok":
        status = "down"
    elif all(v == "ok" for v in components.values()):
        status = "ok"
    else:
        status = "degraded"

    body = {
        "status": status,
        "version": settings.release_sha,
        # 복제기가 아직 없어 측정 불가. status 를 바꾸지 않는다
        "replication_lag_seconds": None,
        "components": components,
    }

    # down 은 503. 배포 게이트와 로드밸런서가 이 코드로 인스턴스를 뺀다.
    # 명세는 본문 {"status": "down"} 만 요구하지만, 무엇이 죽었는지 알 수 있게 전체를 싣는다.
    if status == "down":
        return JSONResponse(body, status_code=503)
    return body
