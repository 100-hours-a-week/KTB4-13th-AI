"""#751 같은 사람 시트에 넣을 책을 검색 A 시트에서 고른다. 한 번 쓰는 코드라 이 브랜치에만 둔다.

A 시트 100권 가운데 30권을 같은 사람이 며칠 뒤 다시 매긴다(묶음 "다시"). 처음 매긴 사람 점수(2·1·0)의 비율대로
권수를 나누고(큰 나머지 순), 점수 안에서는 무작위로 고른다. 2점이 65%라 그냥 뽑으면 0·1점이 몇 권 안 남을 수 있어서다.
세션 점수는 보지 않는다(A 열쇠에는 사례·ISBN만 있다). 순서를 섞고 번호를 새로 매겨 A와 짝을 알 수 없게 한다.

    uv run python -m evals.search.pick_751_repeat --sheet A.md --key A-key.json --out picks.json
"""

import argparse
import json
import random
from collections.abc import Sequence
from pathlib import Path

from evals.search import regrade
from evals.search.pick_751 import SEED, allot

TOTAL = 30


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sheet", required=True, type=Path, help="다 매긴 검색 A 시트")
    parser.add_argument("--key", required=True, type=Path, help="검색 A 열쇠")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    marks = regrade.read_marks(args.sheet.read_text(encoding="utf-8"))
    key = json.loads(args.key.read_text(encoding="utf-8"))
    if set(marks) != set(key):
        raise SystemExit("A 시트를 다 매긴 뒤에 고른다")

    by_grade: dict[str, list[str]] = {}
    for number in sorted(marks):
        by_grade.setdefault(str(marks[number]), []).append(number)
    share = allot({grade: len(items) for grade, items in by_grade.items()}, TOTAL)

    rng = random.Random(SEED)
    numbers = []
    for grade in sorted(by_grade):
        numbers += rng.sample(by_grade[grade], share[grade])
    rng.shuffle(numbers)
    picked = [
        {"case": key[n]["case"], "isbn": key[n]["isbn"], "pool": regrade.REPEAT}
        for n in numbers
    ]
    args.out.write_text(
        json.dumps(picked, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"{len(picked)}권: {args.out} (처음 점수별 {dict(sorted(share.items()))})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
