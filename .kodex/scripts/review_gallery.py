"""Write docs/guide/review-gallery.md: what `konstruct review` says on public dbt pull requests.

The pull requests are listed in docs/guide/review-gallery.txt, one to a line: the pull request's
URL, then one sentence, written by hand, on what the change does. A line ``reviewed: N`` gives how
many pull requests were reviewed to choose them, and a line starting with ``#`` is a comment.

For each pull request it runs ``konstruct review URL``, which fetches the pull request into a
temporary partial clone and reads its dbt project without running anything from the repository,
and writes the review's first line and the list printed under it, up to the part for engineers,
exactly as printed. Pull requests whose review is an all clear are listed after the others, each
group in the order of the list. Regenerating the page needs network access; building the
documentation does not.

Usage:
    uv run .kodex/scripts/review_gallery.py
    uv run .kodex/scripts/review_gallery.py --pulls LIST --out PAGE
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PULLS = ROOT / 'docs' / 'guide' / 'review-gallery.txt'
PAGE = ROOT / 'docs' / 'guide' / 'review-gallery.md'

URL = re.compile(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)')
ALL_CLEAR = 'Konstruct: no business number changes meaning'
# The plain-text review prints the part for engineers, then the commits compared, after what a
# pull request comment shows open; the page stops at whichever comes first.
STOPS = ('For engineers:', 'Konstruct compared ')


@dataclass(frozen=True)
class Pull:
    """A pull request to review, with the sentence written about its change."""

    url: str
    change: str

    @property
    def name(self) -> str:
        match = URL.fullmatch(self.url)
        assert match
        return f'{match.group(1)}#{match.group(2)}'


def parse(text: str) -> tuple[list[Pull], int]:
    """The pull requests a list file names, and how many were reviewed to choose them."""
    pulls: list[Pull] = []
    reviewed = 0
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('reviewed:'):
            reviewed = int(line.removeprefix('reviewed:').strip())
            continue
        url, _, change = line.partition(' ')
        if not URL.fullmatch(url) or not change.strip():
            raise ValueError(f'line {number}: expected a pull request URL and a sentence, got {line!r}')
        if any(p.url == url for p in pulls):
            raise ValueError(f'line {number}: {url} is listed twice')
        pulls.append(Pull(url, change.strip()))
    if not pulls:
        raise ValueError('the list names no pull request')
    if reviewed < len(pulls):
        raise ValueError(f'reviewed: must be at least the {len(pulls)} pull requests listed')
    return pulls, reviewed


def shown(review: str) -> str:
    """The review's first line and the list printed under it, up to the part for engineers."""
    lines: list[str] = []
    for line in review.strip().splitlines():
        if line.startswith(STOPS):
            break
        lines.append(line.rstrip())
    return '\n'.join(lines).strip()


def _block(pull: Pull, review: str) -> list[str]:
    body = f'$ konstruct review {pull.url}\n{review}'
    longest = max((len(m) for m in re.findall(r'`+', body)), default=0)
    fence = '`' * max(3, longest + 1)
    return [
        f'### {pull.name}',
        '',
        f'[{pull.name}]({pull.url}): {pull.change}',
        '',
        f'{fence}text',
        body,
        fence,
        '',
    ]


def page(pulls: list[Pull], reviews: dict[str, str], reviewed: int) -> str:
    """The page: the pull requests whose review names a change first, then the all clears."""
    clear = [p for p in pulls if reviews[p.url].startswith(ALL_CLEAR)]
    changed = [p for p in pulls if all(p is not c for c in clear)]
    lines = [
        '% Written by .kodex/scripts/review_gallery.py from review-gallery.txt; do not edit by hand.',
        '',
        '# Reviews of Public Pull Requests',
        '',
        '`konstruct review` with the URL of a public GitHub pull request fetches the pull request into '
        'a temporary partial clone, reads its dbt project without running anything from the repository, '
        'and prints the review ([A Pull Request on GitHub](github-action.md#a-pull-request-on-github)). '
        'Each review below starts with the line a pull request '
        'comment opens with, then the list a reviewer sees under it; the part for engineers (the '
        'column-level changes, the dbt build command and each formula composed down to its sources) '
        'is left out.',
        '',
        f'These {len(pulls)} merged pull requests were chosen from {reviewed} reviewed, and each review '
        'is shown as `konstruct review` prints it. `uv run .kodex/scripts/review_gallery.py` reviews '
        'them again and rewrites this page.',
        '',
    ]
    if changed:
        lines += ['## Changes to Business Numbers', '']
        for pull in changed:
            lines += _block(pull, reviews[pull.url])
    if clear:
        lines += [
            '## All Clears',
            '',
            'When a change leaves every number as it was, the review is one line.',
            '',
        ]
        for pull in clear:
            lines += _block(pull, reviews[pull.url])
    return '\n'.join(lines).rstrip() + '\n'


def review(url: str) -> str:
    """What ``konstruct review URL`` prints, run from an empty directory."""
    konstruct = shutil.which('konstruct')
    if konstruct is None:
        raise SystemExit('konstruct is not on PATH; run this with uv run')
    with tempfile.TemporaryDirectory(prefix='konstruct-gallery-') as work:
        done = subprocess.run(
            [konstruct, 'review', url], cwd=work, capture_output=True, text=True, timeout=900, check=False
        )
    if done.returncode != 0:
        raise SystemExit(f'konstruct review {url} exited with {done.returncode}:\n{done.stderr}')
    return done.stdout


def main(argv: list[str] | None = None, run: Callable[[str], str] = review) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--pulls', type=Path, default=PULLS, help='the list of pull requests')
    parser.add_argument('--out', type=Path, default=PAGE, help='the page to write')
    args = parser.parse_args(argv)
    pulls, reviewed = parse(args.pulls.read_text(encoding='utf-8'))
    reviews: dict[str, str] = {}
    for pull in pulls:
        print(f'konstruct: reviewing {pull.url}', file=sys.stderr)
        reviews[pull.url] = shown(run(pull.url))
        if not reviews[pull.url]:
            raise SystemExit(f'konstruct review {pull.url} printed nothing')
    args.out.write_text(page(pulls, reviews, reviewed), encoding='utf-8')
    print(f'konstruct: wrote {args.out}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
