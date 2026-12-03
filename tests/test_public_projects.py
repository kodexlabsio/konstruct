"""The public projects script (.kodex/scripts/public_projects.py), with the measurements stubbed.

It reads the list of projects with the sentences written about them, and writes the page with each
project's numbers, first finding, conflicts line, brief and reviews as Konstruct printed them. The
committed page shows every project and pull request the committed list names, in its order.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / '.kodex' / 'scripts' / 'public_projects.py'


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location('public_projects', SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


projects = _load()

SHA = 'a' * 40
LIST = f"""# A comment
project https://github.com/acme/shop {SHA} . Acme Shop
about A shop's dbt project.
finding The column is the key every mart joins on.
conflicts Both count orders, one per day and one per customer.
https://github.com/acme/shop/pull/3 Divides `now_cost` by 10.

project https://github.com/acme/warehouse {'b' * 40} warehouse The Acme Warehouse
about A warehouse.
finding Real.
conflicts None listed.
"""

BRIEF = """## Business definitions

Introduction.

### Revenue
- declared in dbt semantic layer
- formula: `SUM(amount)`

### Orders
- formula: `SUM(1)`

### Customers
- formula: `COUNT(DISTINCT id)`
"""


def _measured(terms: int, brief: str) -> object:
    return projects.Measured(
        summary={
            'nodes': {'model': 1200, 'column': 34567, 'term': terms},
            'edges': {'contains': 10, 'derived_from': 5},
            'lineage': {'covered': 3, 'columns': 4},
            'findings': [{'kind': 'reach', 'text': 'a change to orders.id reaches 9 columns in 2 relations'}],
        },
        seconds=12.345,
        brief=brief,
        conflicts='No likely conflicting definitions among 9 computed columns.',
        reviews={
            'https://github.com/acme/shop/pull/3': 'Konstruct: Current value: is now ```x``` divided by 10'
        },
    )


def test_parse_reads_projects_sentences_and_pull_requests() -> None:
    shop, warehouse = projects.parse(LIST)
    assert (shop.url, shop.commit, shop.directory, shop.title) == (
        'https://github.com/acme/shop',
        SHA,
        '.',
        'Acme Shop',
    )
    assert shop.repository == 'acme/shop'
    assert shop.pulls == [('https://github.com/acme/shop/pull/3', 'Divides `now_cost` by 10.')]
    assert warehouse.directory == 'warehouse' and warehouse.title == 'The Acme Warehouse'
    assert warehouse.pulls == []


@pytest.mark.parametrize(
    ('text', 'message'),
    [
        ('project https://github.com/a/b abc . Name\n', 'a full commit'),
        ('about Text.\n', 'before any project'),
        (f'project https://github.com/a/b {SHA} . N\nabout\n', 'has no sentence'),
        (
            f'project https://github.com/a/b {SHA} . N\nabout A.\nfinding B.\nconflicts C.\n'
            'https://github.com/other/repo/pull/1 Elsewhere.\n',
            'a pull request of https://github.com/a/b',
        ),
        (f'project https://github.com/a/b {SHA} . N\nabout A.\n', 'no finding, conflicts line'),
        ('# nothing\n', 'names no project'),
    ],
)
def test_parse_refuses_a_malformed_list(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        projects.parse(text)


def test_brief_excerpt_keeps_the_first_entries() -> None:
    assert projects.brief_terms(BRIEF) == 3
    assert projects.brief_excerpt(BRIEF) == (
        '### Revenue\n- declared in dbt semantic layer\n- formula: `SUM(amount)`\n\n### Orders\n- formula: `SUM(1)`'
    )


def test_main_writes_the_page(tmp_path: Path) -> None:
    listing = tmp_path / 'projects.txt'
    listing.write_text(LIST, encoding='utf-8')
    out = tmp_path / 'page.md'
    asked: list[str] = []

    def run(project: object, work: Path) -> object:
        asked.append(project.title)  # type: ignore[attr-defined]
        assert work == tmp_path / 'work'
        return _measured(3, BRIEF) if len(asked) == 1 else _measured(0, '## Business definitions\n')

    assert (
        projects.main(['--work', str(tmp_path / 'work'), '--projects', str(listing), '--out', str(out)], run)
        == 0
    )
    assert asked == ['Acme Shop', 'The Acme Warehouse']
    page = out.read_text(encoding='utf-8')
    assert page.startswith('% Written by .kodex/scripts/public_projects.py')
    assert '| [Acme Shop](#acme-shop) | 1,200 | 34,567 | 3 | 75% | 12.3 s |' in page
    assert '| 1,200 | 34,567 | 15 | 3 | 3 of 4 (75%) | 12.3 s |' in page
    assert f'[acme/shop](https://github.com/acme/shop) at [`{SHA[:12]}`]' in page
    assert ', in `warehouse`. A warehouse.' in page
    assert 'reach  a change to orders.id reaches 9 columns in 2 relations' in page
    assert 'BRIEF.md holds 3 terms' in page and '### Orders' in page and '### Customers' not in page
    assert 'declares no business terms of its own' in page.split('## The Acme Warehouse')[1]
    # A review that holds a fence is put in a longer one, so the block stays whole.
    assert '````text\n$ konstruct review https://github.com/acme/shop/pull/3\n' in page


def test_the_committed_page_shows_the_committed_list() -> None:
    listed = projects.parse(projects.PROJECTS.read_text(encoding='utf-8'))
    page = projects.PAGE.read_text(encoding='utf-8')
    assert re.findall(r'^## (.+)$', page, re.MULTILINE) == [p.title for p in listed]
    assert re.findall(r'^\$ konstruct review (\S+)$', page, re.MULTILINE) == [
        url for p in listed for url, _ in p.pulls
    ]
    # Every sentence is written by hand before the page is committed.
    assert 'TODO' not in page
