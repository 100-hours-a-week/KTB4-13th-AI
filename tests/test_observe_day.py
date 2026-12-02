"""#755 켜는 날 스크립트(evals/observe_day)의 시험. 실제 AWS·BE 에는 보내지 않는다."""

import io
import json
import urllib.error
from email.message import Message

import pytest

from app.core import request_log
from evals.observe_day import queries, requests

# 모든 줄에 붙는 칸과 Logs Insights 가 붙이는 칸
BASE = {
    "time",
    "level",
    "logger",
    "message",
    "request_id",
    "service.name",
    "service.version",
    "@timestamp",
}


def test_문서에서_질문_0부터_10까지_읽고_1부터_5가_필수다():
    qs = queries.load()
    assert [q.number for q in qs] == list(range(11))
    assert {q.number for q in qs if q.required} == {1, 2, 3, 4, 5}
    assert all(q.query.strip() for q in qs)


def test_질의가_읽는_칸은_모두_로그에_실제로_나가는_칸이다():
    allowed = set(request_log.FIELDS) | BASE | {"bookjeok.dropped_fields"}
    for q in queries.load():
        unknown = queries.fields_used(q.query) - allowed
        assert not unknown, f"질문 {q.number}: {unknown}"


def test_질의가_읽는_칸에서_별칭은_빼고_따옴표_칸은_넣는다():
    used = queries.fields_used(
        'filter `event.name` = "llm.call" | fields request_id, `bookjeok.llm.cost` as cost | stats sum(cost) by request_id'
    )
    assert used == {"event.name", "bookjeok.llm.cost", "request_id"}


def test_질문_0은_칸이_다_잡혀야_통과다():
    ok = [
        {
            "message": "LLM 호출",
            "lines": "3",
            "with_event_name": "3",
            "with_duration": "3",
        }
    ]
    bad = [
        {"message": "요청", "lines": "5", "with_event_name": "0", "with_duration": "5"}
    ]
    assert queries.field_check(ok) == []
    assert queries.field_check(bad) == ["요청: with_event_name 0 / 5"]
    assert queries.field_check([]) != []


def test_질의는_구간_끝_초를_빼고_다_돌_때까지_묻고_ptr_칸은_버린다():
    calls = []
    answers = iter(
        [
            {"queryId": "q1"},
            {"status": "Running"},
            {
                "status": "Complete",
                "results": [
                    [{"field": "calls", "value": "2"}, {"field": "@ptr", "value": "x"}]
                ],
                "statistics": {"bytesScanned": 10.0},
            },
        ]
    )

    def aws(args, profile, region):
        calls.append(args)
        return next(answers)

    start, end = queries.kst("2026-12-10 10:00"), queries.kst("2026-12-10 11:00")
    r = queries.run_query("filter x", start, end, aws=aws)
    assert r == {
        "status": "Complete",
        "rows": [{"calls": "2"}],
        "statistics": {"bytesScanned": 10.0},
    }
    started = calls[0]
    assert started[started.index("--start-time") + 1] == str(int(start.timestamp()))
    assert started[started.index("--end-time") + 1] == str(int(end.timestamp()) - 1)
    assert len(calls) == 3


def test_검색어는_평가_묶음에서_종류별로_30개를_고른다():
    picked = requests.search_queries()
    assert len(picked) == 30
    assert len(set(picked)) == 30


# --- 요청 스크립트: 가짜 BE ---


class _Resp(io.BytesIO):
    def __init__(self, status: int, body: bytes, headers: dict[str, str]):
        super().__init__(body)
        self.status = status
        self.headers = Message()
        for k, v in headers.items():
            self.headers[k] = v


class FakeBE:
    """BE 공개 API 흉내. 받은 요청(방법, 주소, 인증 머리)을 모은다."""

    def __init__(self, unauthorized_after: int | None = None):
        self.seen = []
        self.unauthorized_after = unauthorized_after

    def __call__(self, req, timeout):
        url = req.full_url
        self.seen.append((req.get_method(), url, req.get_header("Authorization")))
        if (
            self.unauthorized_after is not None
            and len(self.seen) > self.unauthorized_after
        ):
            raise urllib.error.HTTPError(
                url, 401, "Unauthorized", Message(), io.BytesIO(b"{}")
            )
        ok = lambda data, **h: _Resp(
            200, json.dumps({"success": True, "data": data}).encode(), h
        )
        if "/api/v1/search" in url:
            return ok(
                {"items": []},
                **({"X-Degraded": "keyword-only"} if "degraded" in url else {}),
            )
        if "/api/v1/recommend/feed" in url:
            return ok({"items": []})
        if url.endswith("/chat/sessions"):
            return _Resp(
                201,
                json.dumps({"success": True, "data": {"sessionId": 7}}).encode(),
                {},
            )
        if url.endswith("/chat/sessions/7/messages"):
            if req.get_header("Accept") == "text/event-stream":
                body = (
                    'event:delta\ndata:{"text":"안"}\n\n'
                    'event:delta\ndata:{"text":"녕"}\n\n'
                    'event:done\ndata:{"success":true,"data":{}}\n\n'
                ).encode()
                return _Resp(200, body, {"Content-Type": "text/event-stream"})
            return ok({"reply": "…"})
        if url.endswith("/photos/upload-url"):
            return ok(
                {
                    "photoKey": "k1",
                    "uploadUrl": "https://s3.example/up",
                    "headers": {"x-amz-meta": "1"},
                }
            )
        if url == "https://s3.example/up":
            assert req.get_method() == "PUT"
            return _Resp(200, b"", {})
        if url.endswith("/photos/scans"):
            return ok({"books": []})
        raise AssertionError(url)


def test_요청_스크립트가_검색_홈_챗봇_쇼핑_사진을_차례로_보내고_기록에는_본문과_토큰이_없다(
    tmp_path,
):
    be = FakeBE()
    photo = tmp_path / "책장.jpg"
    photo.write_bytes(b"\xff\xd8jpeg")
    results = requests.run(
        requests.Client("https://be.example", "secret-token", opener=be),
        queries=["데미안", "degraded"],
        feeds=2,
        photo=photo,
        pause=0,
        log=lambda _m: None,
    )
    kinds = [r.kind for r in results]
    assert (
        kinds
        == ["검색"] * 2
        + ["홈"] * 2
        + ["대화"]
        + ["챗봇"] * 6
        + ["쇼핑"] * 2
        + ["사진"] * 3
    )
    assert [r.degraded for r in results[:2]] == [None, "keyword-only"]
    sse = [r for r in results if r.kind == "챗봇" and r.events]
    assert len(sse) == 4
    assert all(
        r.events == {"delta": 2, "done": 1} and r.first_event_ms is not None
        for r in sse
    )
    assert all(r.status in (200, 201) for r in results)
    # BE 에는 토큰을 붙이고, 사진을 올리는 주소(S3)에는 붙이지 않는다
    assert all(
        auth == "Bearer secret-token"
        for _m, url, auth in be.seen
        if "be.example" in url
    )
    assert [auth for _m, url, auth in be.seen if "s3.example" in url] == [None]
    dumped = json.dumps([vars(r) for r in results], ensure_ascii=False)
    assert "secret-token" not in dumped
    assert "데미안" not in dumped


def test_401이_오면_멈춘다():
    results = requests.run(
        requests.Client("https://be.example", "t", opener=FakeBE(unauthorized_after=1)),
        queries=["a", "b", "c"],
        feeds=1,
        pause=0,
        log=lambda _m: None,
    )
    assert [r.status for r in results] == [200, 401]


def test_요약은_종류와_상태별로_세고_축소_응답을_따로_센다():
    rs = [
        requests.Result("검색", "GET", "/s", status=200, degraded="keyword-only"),
        requests.Result("검색", "GET", "/s", status=200),
        requests.Result("홈", "GET", "/f", error="TimeoutError"),
    ]
    assert requests.summary(rs) == {
        "by_status": {"검색": {"200": 2}, "홈": {"TimeoutError": 1}},
        "degraded": {"검색": 1},
    }


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(requests.time, "sleep", lambda _s: None)
    monkeypatch.setattr(queries.time, "sleep", lambda _s: None)
