"""The review gallery script (.kodex/scripts/review_gallery.py), with a stubbed review.

It reads the list of pull requests, keeps what a review prints before the part for engineers, and
writes the page with the reviews that name a change first and the all clears after them. The
committed page shows every pull request the committed list names, in its order.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / '.kodex' / 'scripts' / 'review_gallery.py'


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location('review_gallery', SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gallery = _load()

CHANGED = """Konstruct: Current value: is now [now cost] divided by 10.0, not [now cost]; 1 more number computed in the SQL may change meaning (check each)

2 numbers computed in the SQL may change meaning (proposed by Konstruct, check each):

- current value (dim_players): is now [now cost] divided by 10.0, not [now cost].
- minutes played (fct_ml_player_features): is computed over other rows.

For engineers: column-level changes, dbt build command, notes:

Column-level changes: 1 column changed.

Konstruct compared abc with def; for the data effect, run konstruct verify --effect --base abc.
"""

CLEAR = 'Konstruct: no business number changes meaning (1 column added: logs_daily.avg_response_time).\n'

LIST = """# A comment
reviewed: 40
https://github.com/acme/shop/pull/3 Divides `now_cost` by 10.
https://github.com/acme/logs/pull/16 Adds an average response time.

https://github.com/acme/shop/pull/7 Changes the price ```in backticks```.
"""


def test_parse_reads_pull_requests_and_the_count() -> None:
    pulls, reviewed = gallery.parse(LIST)
    assert reviewed == 40
    assert [p.url for p in pulls] == [
        'https://github.com/acme/shop/pull/3',
        'https://github.com/acme/logs/pull/16',
        'https://github.com/acme/shop/pull/7',
    ]
    assert pulls[0].change == 'Divides `now_cost` by 10.'
    assert pulls[1].name == 'acme/logs#16'


@pytest.mark.parametrize(
    ('text', 'message'),
    [
        ('reviewed: 1\nhttps://github.com/acme/shop/pull/3\n', 'expected a pull request URL'),
        ('reviewed: 1\nhttps://gitlab.com/acme/shop/-/merge_requests/3 A change.\n', 'expected'),
        (
            'reviewed: 2\nhttps://github.com/a/b/pull/1 One.\nhttps://github.com/a/b/pull/1 Again.\n',
            'listed twice',
        ),
        ('reviewed: 1\n', 'names no pull request'),
        ('https://github.com/a/b/pull/1 One.\n', 'reviewed: must be at least'),
    ],
)
def test_parse_refuses_a_malformed_list(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        gallery.parse(text)


def test_shown_keeps_the_first_line_and_the_list_under_it() -> None:
    kept = gallery.shown(CHANGED)
    assert kept.splitlines()[0].startswith('Konstruct: Current value: is now [now cost] divided by 10.0')
    assert kept.endswith('- minutes played (fct_ml_player_features): is computed over other rows.')
    assert 'For engineers' not in kept
    assert 'Konstruct compared' not in kept
    assert gallery.shown(CLEAR) == CLEAR.strip()


def test_main_writes_the_page_with_the_all_clears_last(tmp_path: Path) -> None:
    pulls = tmp_path / 'pulls.txt'
    pulls.write_text(LIST, encoding='utf-8')
    out = tmp_path / 'page.md'
    reviews = {
        'https://github.com/acme/shop/pull/3': CHANGED,
        'https://github.com/acme/logs/pull/16': CLEAR,
        'https://github.com/acme/shop/pull/7': 'Konstruct: Price: has a new formula ```x```\n',
    }
    asked: list[str] = []

    def review(url: str) -> str:
        asked.append(url)
        return reviews[url]

    assert gallery.main(['--pulls', str(pulls), '--out', str(out)], run=review) == 0
    assert asked == list(reviews)
    page = out.read_text(encoding='utf-8')
    assert page.startswith('% Written by .kodex/scripts/review_gallery.py')
    assert 'These 3 merged pull requests were chosen from 40 reviewed' in page
    changed, clear = page.split('## All Clears')
    assert '## Changes to Business Numbers' in changed
    assert changed.index('### acme/shop#3') < changed.index('### acme/shop#7')
    assert '### acme/logs#16' in clear and '### acme/logs#16' not in changed
    assert '[acme/shop#3](https://github.com/acme/shop/pull/3): Divides `now_cost` by 10.' in page
    assert f'```text\n$ konstruct review https://github.com/acme/logs/pull/16\n{CLEAR.strip()}\n```' in clear
    assert 'For engineers' not in page
    # A review that holds a fence is put in a longer one, so the block stays whole.
    assert '````text\n$ konstruct review https://github.com/acme/shop/pull/7\n' in page


def test_main_refuses_an_empty_review(tmp_path: Path) -> None:
    pulls = tmp_path / 'pulls.txt'
    pulls.write_text('reviewed: 1\nhttps://github.com/a/b/pull/1 One.\n', encoding='utf-8')
    with pytest.raises(SystemExit, match='printed nothing'):
        gallery.main(['--pulls', str(pulls), '--out', str(tmp_path / 'page.md')], run=lambda url: '\n')
    assert not (tmp_path / 'page.md').exists()


def test_the_committed_page_shows_the_committed_list() -> None:
    pulls, reviewed = gallery.parse(gallery.PULLS.read_text(encoding='utf-8'))
    page = gallery.PAGE.read_text(encoding='utf-8')
    assert re.findall(r'^\$ konstruct review (\S+)$', page, re.MULTILINE) == sorted(
        (p.url for p in pulls), key=lambda url: url in page.split('## All Clears')[-1]
    )
    assert f'chosen from {reviewed} reviewed' in page
    for pull in pulls:
        assert f'[{pull.name}]({pull.url}): {pull.change}' in page
