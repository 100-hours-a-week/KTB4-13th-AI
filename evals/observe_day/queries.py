"""#755 켜는 날: 운영 AI 로그에 질문 0–10의 Logs Insights 질의를 돌리고 결과와 훑은 양을 남긴다. 브랜치에만 둔다(PR 없음).

질의는 docs/호출-기록.md 6절의 text 블록을 그대로 읽는다. 질의를 그 문서 한 곳에만 둔다.

판정(최종안 6절 R1, 측정 전 고정): 필수 질문 1–5가 질의 하나씩으로 추정 없이 답해지면 로그로 운영 숫자를 모으기로
확정한다. 답이 됐는지는 사람이 결과를 보고 정한다. 이 스크립트는 질의 수와 훑은 양을 함께 남긴다(11/19에는 질의
93번·2.3GB를 훑었다).

읽기 전용이다. AWS CLI 의 logs start-query·get-query-results 만 쓴다. 자격은 CLI 프로필(기본 ktb-ai)을 쓴다.
질문 0(칸이 잡히는가)이 틀리면 나머지를 돌리지 않는다.

    uv run python -m evals.observe_day.queries --print
    uv run python -m evals.observe_day.queries --start "2026-12-10 10:00" --end "2026-12-10 18:00" --out 결과.json
"""

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

DOC = Path(__file__).resolve().parents[2] / "docs" / "호출-기록.md"
GROUP = "/ecs/prod-ai-task"
PROFILE = "ktb-ai"
REGION = "ap-northeast-2"
KST = timezone(timedelta(hours=9))
DONE = {"Complete", "Failed", "Cancelled", "Timeout", "Unknown"}

_HEADING = re.compile(r"^### 질문 (\d+)( \(필수\))?\. (.+)$")
_BLOCK = re.compile(r"```text\n(.*?)\n```", re.DOTALL)
_TICKED = re.compile(r"`([^`]+)`")
# 역따옴표 없이 쓰는 칸. 질의 안의 이 낱말은 칸 이름으로 본다
BARE_FIELDS = ("request_id", "message", "logger", "@timestamp")


@dataclass(frozen=True)
class Question:
    number: int
    required: bool
    title: str
    query: str


def load(doc: Path = DOC) -> list[Question]:
    """문서의 「### 질문 N. 제목」 바로 아래 첫 text 블록을 그 질문의 질의로 읽는다."""
    text = doc.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    questions = []
    for i, line in enumerate(lines):
        m = _HEADING.match(line.rstrip("\n"))
        if not m:
            continue
        rest = "".join(lines[i + 1 :])
        nxt = re.search(r"^#{1,3} ", rest, re.MULTILINE)
        section = rest[: nxt.start()] if nxt else rest
        block = _BLOCK.search(section)
        if block is None:
            raise ValueError(f"질문 {m.group(1)}에 질의 블록이 없다")
        questions.append(
            Question(int(m.group(1)), bool(m.group(2)), m.group(3), block.group(1))
        )
    numbers = [q.number for q in questions]
    if numbers != list(range(len(numbers))):
        raise ValueError(f"질문 번호가 0부터 차례가 아니다: {numbers}")
    return questions


def fields_used(query: str) -> set[str]:
    """질의가 읽는 로그 칸 이름. 역따옴표로 감싼 이름과 BARE_FIELDS 가운데 나온 것."""
    used = set(_TICKED.findall(query))
    for name in BARE_FIELDS:
        if re.search(rf"(?<![\w.`@]){re.escape(name)}(?![\w.`])", query):
            used.add(name)
    return used


def kst(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=KST)


def _aws(args: list[str], profile: str, region: str) -> dict:
    cmd = ["aws", *args, "--profile", profile, "--region", region, "--output", "json"]
    out = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:500])
    return json.loads(out.stdout) if out.stdout.strip() else {}


def run_query(
    query: str,
    start: datetime,
    end: datetime,
    *,
    group: str = GROUP,
    profile: str = PROFILE,
    region: str = REGION,
    aws=_aws,
) -> dict:
    """질의 하나를 돌려 상태·결과 줄·통계(훑은 양 등)를 돌려준다. 구간은 [start, end)."""
    started = aws(
        [
            "logs",
            "start-query",
            "--log-group-name",
            group,
            "--start-time",
            str(int(start.timestamp())),
            "--end-time",
            str(int(end.timestamp()) - 1),
            "--query-string",
            query,
        ],
        profile,
        region,
    )
    query_id = started["queryId"]
    while True:
        result = aws(
            ["logs", "get-query-results", "--query-id", query_id], profile, region
        )
        if result.get("status") in DONE:
            break
        time.sleep(1.5)
    rows = [
        {cell["field"]: cell["value"] for cell in row if cell["field"] != "@ptr"}
        for row in result.get("results", [])
    ]
    return {
        "status": result.get("status"),
        "rows": rows,
        "statistics": result.get("statistics", {}),
    }


def field_check(rows: list[dict]) -> list[str]:
    """질문 0의 결과에서 칸이 안 잡힌 줄 종류를 찾는다. 빈 목록이면 통과다."""
    problems = []
    for row in rows:
        lines = int(float(row.get("lines", 0)))
        for name in ("with_event_name", "with_duration"):
            if int(float(row.get(name, 0))) != lines:
                problems.append(
                    f"{row.get('message')}: {name} {row.get(name)} / {lines}"
                )
    if not rows:
        problems.append("기록 줄이 하나도 없다(구간이나 로그 그룹을 확인)")
    return problems


def _table(results: list[dict]) -> str:
    out = [
        "| 질문 | 필수 | 상태 | 결과 줄 | 훑은 줄 | 훑은 양(MB) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        s = r["statistics"]
        out.append(
            f"| {r['number']}. {r['title']} | {'필수' if r['required'] else ''} | {r['status']} | "
            f"{len(r['rows'])} | {int(s.get('recordsScanned', 0)):,} | {s.get('bytesScanned', 0) / 1e6:.1f} |"
        )
    total = sum(r["statistics"].get("bytesScanned", 0) for r in results)
    out.append(f"\n질의 {len(results)}번, 훑은 양 합 {total / 1e6:.1f}MB")
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start", help='KST "YYYY-MM-DD HH:MM"')
    parser.add_argument("--end", help='KST "YYYY-MM-DD HH:MM"(이 시각은 빼고)')
    parser.add_argument("--group", default=GROUP)
    parser.add_argument("--profile", default=PROFILE)
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--doc", type=Path, default=DOC)
    parser.add_argument("--only", help="돌릴 질문 번호(쉼표). 질문 0은 늘 먼저 돈다")
    parser.add_argument("--out", type=Path, help="결과 JSON")
    parser.add_argument(
        "--print", action="store_true", help="질의만 찍고 돌리지 않는다"
    )
    parser.add_argument(
        "--skip-field-check",
        action="store_true",
        help="질문 0이 틀려도 나머지를 돌린다(문법 확인용)",
    )
    args = parser.parse_args()

    questions = load(args.doc)
    if args.only:
        wanted = {0, *(int(x) for x in args.only.split(","))}
        questions = [q for q in questions if q.number in wanted]
    if args.print:
        for q in questions:
            print(
                f"-- 질문 {q.number}{' (필수)' if q.required else ''}. {q.title}\n{q.query}\n"
            )
        return
    if not (args.start and args.end):
        parser.error("--start 와 --end 가 필요하다")
    start, end = kst(args.start), kst(args.end)

    results = []
    for q in questions:
        print(f"질문 {q.number} 돌리는 중", file=sys.stderr)
        try:
            r = run_query(
                q.query,
                start,
                end,
                group=args.group,
                profile=args.profile,
                region=args.region,
            )
        except RuntimeError as e:
            # 문법 오류 등. 그 질문은 답을 못 낸 것으로 남기고 다음 질문으로 간다
            r = {"status": "Error", "error": str(e), "rows": [], "statistics": {}}
        results.append(
            {
                "number": q.number,
                "required": q.required,
                "title": q.title,
                "query": q.query,
                **r,
            }
        )
        if q.number == 0:
            problems = field_check(r["rows"])
            if problems and not args.skip_field_check:
                print(
                    "질문 0: 칸이 잡히지 않았다. 나머지를 돌리지 않는다",
                    *problems,
                    sep="\n  ",
                    file=sys.stderr,
                )
                break

    report = {
        "group": args.group,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "ran_at": datetime.now(KST).isoformat(timespec="seconds"),
        "questions": results,
        "queries": len(results),
        "bytes_scanned": sum(r["statistics"].get("bytesScanned", 0) for r in results),
    }
    if args.out:
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(_table(results))
    for r in results:
        print(f"\n## 질문 {r['number']}. {r['title']} ({r['status']})")
        if r.get("error"):
            print("  ", r["error"])
        for row in r["rows"][:50]:
            print("  ", json.dumps(row, ensure_ascii=False))
        if len(r["rows"]) > 50:
            print(f"   … {len(r['rows']) - 50}줄 더(결과 JSON 에 있다)")


if __name__ == "__main__":
    main()
