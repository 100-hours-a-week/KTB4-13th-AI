"""#755 켜는 날: 운영에 실제 사용과 같은 요청을 BE 공개 API 로 보낸다. 브랜치에만 둔다(PR 없음).

AI 에 바로 보내지 않고 BE 를 거친다. 그래야 AI 로그가 평소 사용과 같은 모양으로 남는다.
사람이 자기 터미널에서 자기 로그인 토큰으로 돌린다. 토큰은 BE_ACCESS_TOKEN 환경 변수나 입력 창으로 받고,
화면과 파일에 쓰지 않는다. 토큰은 1시간 산다. 401 이 오면 멈춘다.

보내는 것(기본):
- 검색 30번: GET /api/v1/search. 검색어는 검색 평가 묶음(evals/search/cases.json)에서 종류별로 앞에서부터 고른다
- 홈 추천 10번: GET /api/v1/recommend/feed
- 챗봇: 새 대화 하나를 열고(POST /api/v1/recommend/chat/sessions) 추천을 묻는 말 6개(SSE 4, JSON 2)
- 쇼핑: 같은 대화에 장바구니·쿠폰을 묻는 말 2개. 담기·주문은 하지 않는다
- 사진: --photo 를 주면 한 번(올릴 주소 받기 → 올리기 → 읽기)

LLM 비용은 챗봇·쇼핑 8턴과 사진 1번이다. 한 턴에 LLM 을 몇 번 불러 합쳐 수십 원 안쪽이다(최종안 9절).
계정에 대화 하나, 추천 카드, 사진 하나가 남는다(평소 쓰는 것과 같다).

--out 에 요청마다 종류·경로·상태·걸린 ms·X-Degraded·SSE 첫 이벤트까지 ms 를 쓴다. 본문과 토큰은 쓰지 않는다.
이 수를 로그 질의 결과(질문 5의 요청 수, 질문 4의 키워드만 수)와 맞춰 본다.

    uv run python -m evals.observe_day.requests --base-url https://<서비스 주소> --dry-run
    uv run python -m evals.observe_day.requests --base-url https://<서비스 주소> --photo ~/책장.jpg --out 요청.json
"""

import argparse
import getpass
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
CASES = Path(__file__).resolve().parents[1] / "search" / "cases.json"
# 검색어를 고르는 종류와 수. 합 30
SEARCH_MIX = (
    ("title", 10),
    ("title-variant", 5),
    ("author", 5),
    ("descriptive", 6),
    ("no-keyword", 4),
)
FEEDS = 10
# (말, SSE 로 받나). 앞의 둘은 이어지는 대화다
CHAT = (
    ("요즘 읽기 좋은 에세이 추천해 줘", True),
    ("그중에 좀 더 짧은 책은?", True),
    ("추리 소설 중에 반전이 좋은 책 알려 줘", True),
    ("김영하 소설 추천해 줘", True),
    ("위로가 되는 시집 있어?", False),
    ("데미안", False),
)
SHOP = (
    ("장바구니에 뭐 담겨 있어?", False),
    ("내가 가진 쿠폰 알려 줘", False),
)
TIMEOUT = 30
# BE 가 챗봇 SSE 를 60초 연다
CHAT_TIMEOUT = 70


class Unauthorized(Exception):
    pass


@dataclass
class Result:
    kind: str
    method: str
    route: str
    status: int | None = None
    ms: float | None = None
    degraded: str | None = None
    request_id: str | None = None
    first_event_ms: float | None = None
    events: dict[str, int] = field(default_factory=dict)
    error: str | None = None


def search_queries(cases: Path = CASES) -> list[str]:
    """검색 평가 묶음에서 종류별로 앞에서부터 고른다(SEARCH_MIX)."""
    data = json.loads(cases.read_text(encoding="utf-8"))
    by_kind: dict[str, list[str]] = {}
    for case in data["cases"]:
        by_kind.setdefault(case["kind"], []).append(case["query"])
    picked = []
    for kind, count in SEARCH_MIX:
        queries = by_kind.get(kind, [])
        if len(queries) < count:
            raise ValueError(f"검색 평가 묶음에 {kind} 가 {count}개보다 적다")
        picked += queries[:count]
    return picked


class Client:
    def __init__(
        self, base_url: str, token: str, opener=urllib.request.urlopen
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.open = opener

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> urllib.request.Request:
        h = dict(headers or {})
        if auth:
            h["Authorization"] = f"Bearer {self.token}"
        return urllib.request.Request(url, data=body, headers=h, method=method)

    def call(
        self,
        result: Result,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        payload: dict | None = None,
        stream: bool = False,
    ) -> dict | None:
        """BE 에 한 번 보내고 result 를 채운다. JSON 응답이면 data 를 돌려준다."""
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "text/event-stream" if stream else "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = self._request(method, url, body=body, headers=headers)
        started = time.monotonic()
        try:
            with self.open(req, timeout=CHAT_TIMEOUT if stream else TIMEOUT) as resp:
                result.status = resp.status
                result.degraded = resp.headers.get("X-Degraded")
                result.request_id = resp.headers.get("X-Request-Id")
                if stream:
                    data = self._read_events(resp, result, started)
                else:
                    data = json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            result.status = e.code
            result.degraded = e.headers.get("X-Degraded") if e.headers else None
            data = None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            result.error = type(e).__name__
            data = None
        result.ms = round((time.monotonic() - started) * 1000, 1)
        if result.status == 401:
            raise Unauthorized
        if isinstance(data, dict):
            return data.get("data")
        return None

    @staticmethod
    def _read_events(resp, result: Result, started: float) -> dict | None:
        """SSE 를 끝(done·error)까지 읽는다. 이벤트 종류별 수와 첫 이벤트까지의 시간만 남긴다."""
        event, last = None, None
        for raw in resp:
            line = raw.decode("utf-8").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[len("event:") :].strip()
                if result.first_event_ms is None:
                    result.first_event_ms = round(
                        (time.monotonic() - started) * 1000, 1
                    )
                result.events[event] = result.events.get(event, 0) + 1
            elif line.startswith("data:") and event in ("done", "error"):
                last = json.loads(line[len("data:") :].strip() or "null")
            elif line == "" and event in ("done", "error"):
                break
        return last

    def upload(
        self, result: Result, url: str, headers: dict[str, str], data: bytes
    ) -> None:
        """미리 받은 올릴 주소(S3)에 사진을 올린다. 우리 토큰은 붙이지 않는다."""
        req = self._request("PUT", url, body=data, headers=headers, auth=False)
        started = time.monotonic()
        try:
            with self.open(req, timeout=TIMEOUT) as resp:
                result.status = resp.status
        except urllib.error.HTTPError as e:
            result.status = e.code
        except (urllib.error.URLError, TimeoutError) as e:
            result.error = type(e).__name__
        result.ms = round((time.monotonic() - started) * 1000, 1)


def run(
    client: Client,
    *,
    queries: list[str],
    feeds: int = FEEDS,
    consented: bool = False,
    photo: Path | None = None,
    pause: float = 1.0,
    log=print,
) -> list[Result]:
    results: list[Result] = []

    def step(kind: str, method: str, route: str, path: str, **kw) -> dict | None:
        r = Result(kind, method, route)
        results.append(r)
        data = client.call(r, method, path, **kw)
        log(
            f"{kind:5} {method:4} {route} → {r.status}{' ' + r.degraded if r.degraded else ''} {r.ms}ms"
        )
        time.sleep(pause)
        return data

    try:
        for q in queries:
            step("검색", "GET", "/api/v1/search", "/api/v1/search", params={"query": q})
        for _ in range(feeds):
            step(
                "홈",
                "GET",
                "/api/v1/recommend/feed",
                "/api/v1/recommend/feed",
                params={"surface": "home"},
            )
        created = step(
            "대화",
            "POST",
            "/api/v1/recommend/chat/sessions",
            "/api/v1/recommend/chat/sessions",
        )
        session = (created or {}).get("sessionId")
        if session is None:
            log("대화를 열지 못해 챗봇·쇼핑을 건너뛴다")
        else:
            route = "/api/v1/recommend/chat/sessions/{sessionId}/messages"
            path = f"/api/v1/recommend/chat/sessions/{session}/messages"
            for kind, turns in (("챗봇", CHAT), ("쇼핑", SHOP)):
                for message, stream in turns:
                    payload = {
                        "idempotencyKey": str(uuid.uuid4()),
                        "message": message,
                        "consented": consented,
                        "excludeBookIds": [],
                    }
                    step(kind, "POST", route, path, payload=payload, stream=stream)
        if photo is not None:
            data = photo.read_bytes()
            content_type = mimetypes.guess_type(photo.name)[0] or "image/jpeg"
            target = step(
                "사진",
                "POST",
                "/api/v1/library/photos/upload-url",
                "/api/v1/library/photos/upload-url",
                payload={"contentType": content_type, "contentLength": len(data)},
            )
            if target and target.get("uploadUrl"):
                r = Result("사진", "PUT", "(올릴 주소)")
                results.append(r)
                headers = {
                    "Content-Type": content_type,
                    **(target.get("headers") or {}),
                }
                client.upload(r, target["uploadUrl"], headers, data)
                log(f"사진  PUT  (올릴 주소) → {r.status} {r.ms}ms")
                if r.status is not None and r.status < 300:
                    step(
                        "사진",
                        "POST",
                        "/api/v1/library/photos/scans",
                        "/api/v1/library/photos/scans",
                        payload={"photoKey": target["photoKey"]},
                    )
    except Unauthorized:
        log("401: 토큰이 만료됐거나 틀렸다. 새 토큰으로 다시 돌린다")
    return results


def summary(results: list[Result]) -> dict:
    """종류·상태별 수와 X-Degraded 가 붙은 수."""
    counts: dict[str, dict[str, int]] = {}
    degraded: dict[str, int] = {}
    for r in results:
        key = str(r.status) if r.status is not None else (r.error or "없음")
        counts.setdefault(r.kind, {})
        counts[r.kind][key] = counts[r.kind].get(key, 0) + 1
        if r.degraded:
            degraded[r.kind] = degraded.get(r.kind, 0) + 1
    return {"by_status": counts, "degraded": degraded}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", required=True, help="BE 주소(https://…)")
    parser.add_argument(
        "--photo", type=Path, help="책장 사진. 주면 사진 찾기를 한 번 부른다"
    )
    parser.add_argument(
        "--consented",
        action="store_true",
        help="챗봇에 개인화 동의로 보낸다(계정이 동의했을 때)",
    )
    parser.add_argument("--pause", type=float, default=1.0, help="요청 사이 쉬는 초")
    parser.add_argument("--out", type=Path, help="요청 기록 JSON")
    parser.add_argument("--dry-run", action="store_true", help="보낼 것만 찍는다")
    args = parser.parse_args()

    queries = search_queries()
    if args.dry_run:
        print(f"검색 {len(queries)}번: {', '.join(queries)}")
        print(f"홈 추천 {FEEDS}번")
        print(
            f"챗봇 {len(CHAT)}턴(SSE {sum(s for _, s in CHAT)}), 쇼핑 {len(SHOP)}턴: 새 대화 하나에"
        )
        print(f"사진: {'한 번(' + args.photo.name + ')' if args.photo else '안 함'}")
        return

    token = os.environ.get("BE_ACCESS_TOKEN", "").removeprefix("Bearer ").strip()
    if not token:
        token = (
            getpass.getpass("BE 접근 토큰(화면에 안 보임): ")
            .removeprefix("Bearer ")
            .strip()
        )
    if not token:
        sys.exit("토큰이 없다")

    started = datetime.now(KST)
    results = run(
        Client(args.base_url, token),
        queries=queries,
        consented=args.consented,
        photo=args.photo,
        pause=args.pause,
    )
    report = {
        "base_url": args.base_url,
        "started": started.isoformat(timespec="seconds"),
        "ended": datetime.now(KST).isoformat(timespec="seconds"),
        "summary": summary(results),
        "requests": [vars(r) for r in results],
    }
    if args.out:
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print(
        f"시각(KST): {report['started']} – {report['ended']}. 질의 스크립트의 --start/--end 에 이 구간을 넣는다"
    )


if __name__ == "__main__":
    main()
