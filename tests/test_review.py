"""The pull request review: which business numbers a change gives a new meaning, what it does on
the data, who reads them, and whether it departs from an approved definition; ranked, short, and
one line when nothing changes meaning."""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, QueryError
from konstruct.analysis.diff import ColumnChange, Diff, DiffError, RelationChange
from konstruct.analysis.effect import ColumnEffect, Effect, compare
from konstruct.analysis.english import Plain
from konstruct.analysis.gate import Gate
from konstruct.analysis.release_notes import Change
from konstruct.analysis.review import (
    COMMENT,
    LIMIT,
    Definition,
    MeaningChange,
    Reader,
    Review,
    _example,
    code,
    fitted,
    prose,
)
from konstruct.analysis.seeds import inside, read_seed, seed_data
from konstruct.inputs.dialect import Rendering
from konstruct.interfaces.cli import main
from konstruct.plugins.api import Finding
from tests.test_golden import check, normalise
from tests.test_history import commit, git
from tests.test_release_notes import make_shop

from .conftest import run_dbt

FILTER = "\n    where orders.status not in ('returned', 'return_pending')\n"
JOIN = '    left join orders on\n         payments.order_id = orders.order_id\n'
EXCEPTIONS = 'exceptions: Refunds are not netted off; returned orders still count.'
LEFT_OUT = 'exceptions: Returned orders, and orders waiting to be returned, are left out.'


def _example_project(jaffle_built_graph: Path, root: Path) -> Path:
    """The example in git on main, with lifetime value leaving returned orders out, as its approved
    definition says."""
    shutil.copytree(
        jaffle_built_graph, root, ignore=shutil.ignore_patterns('konstruct-out', '*.duckdb', '*.wal')
    )
    (root / '.gitignore').write_text('target/\nkonstruct-out/\n*.duckdb\n*.wal\nlogs/\n')
    customers = root / 'models' / 'customers.sql'
    customers.write_text(customers.read_text().replace(JOIN, JOIN + FILTER))
    definitions = root / 'definitions.yml'
    definitions.write_text(definitions.read_text().replace(EXCEPTIONS, LEFT_OUT))
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(root, 'checkout', '-q', '-b', 'change')
    return root


def _built(root: Path) -> Project:
    run_dbt(root, 'parse')  # the manifest as the pull request's checkout would have it
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


@pytest.fixture(scope='module')
def planted(jaffle_built_graph: Path, tmp_path_factory: pytest.TempPathFactory) -> Project:
    """A pull request that removes the filter leaving returned orders out of lifetime value."""
    root = _example_project(jaffle_built_graph, tmp_path_factory.mktemp('planted') / 'jaffle_shop')
    customers = root / 'models' / 'customers.sql'
    customers.write_text(customers.read_text().replace(FILTER, ''))
    commit(root, 'Count every order in lifetime value', 'Sam', '2026-02-01T10:00:00+00:00')
    return _built(root)


@pytest.fixture(scope='module')
def unchanged(jaffle_built_graph: Path, tmp_path_factory: pytest.TempPathFactory) -> Project:
    """A pull request that adds a column and rewords a description: no number changes meaning."""
    root = _example_project(jaffle_built_graph, tmp_path_factory.mktemp('unchanged') / 'jaffle_shop')
    customers = root / 'models' / 'customers.sql'
    customers.write_text(
        customers.read_text().replace(
            'customers.last_name,', 'customers.last_name,\n        customers.last_name as surname,'
        )
    )
    docs = root / 'models' / 'docs.md'
    docs.write_text(docs.read_text() + '\n')
    commit(root, 'Give customers a surname', 'Sam', '2026-02-01T10:00:00+00:00')
    return _built(root)


@pytest.fixture(scope='module')
def moved(jaffle_built_graph: Path, tmp_path_factory: pytest.TempPathFactory) -> Project:
    """A pull request that moves the filter from lifetime value's model to the staging of orders:
    lifetime value keeps its total, and every number read from orders loses the returned ones."""
    root = _example_project(jaffle_built_graph, tmp_path_factory.mktemp('moved') / 'jaffle_shop')
    customers = root / 'models' / 'customers.sql'
    customers.write_text(customers.read_text().replace(FILTER, ''))
    staging = root / 'models' / 'staging' / 'stg_orders.sql'
    staging.write_text(
        staging.read_text().replace(
            '    from source\n', "    from source\n\n    where status not in ('returned', 'return_pending')\n"
        )
    )
    commit(root, 'Leave returned orders out of every order', 'Sam', '2026-02-01T10:00:00+00:00')
    return _built(root)


def _by_hand(root: Path) -> tuple[dict[int, float | None], dict[int, float | None]]:
    """Each customer's lifetime value from the seeds, with returned orders left out and with them."""
    seeds = root / 'seeds'
    con = duckdb.connect()
    found = []
    for where in (f'where o.status not in {("returned", "return_pending")}', ''):
        rows = con.execute(
            f"""
            select c.id, sum(p.amount / 100)
            from read_csv('{seeds / 'raw_customers.csv'}') c
            left join (
                select o.user_id, p.amount
                from read_csv('{seeds / 'raw_payments.csv'}') p
                left join read_csv('{seeds / 'raw_orders.csv'}') o on p.order_id = o.id
                {where}
            ) p on p.user_id = c.id
            group by c.id
            """
        ).fetchall()
        found.append({int(k): (float(v) if v is not None else None) for k, v in rows})
    return found[0], found[1]


@pytest.mark.dbt
def test_a_filter_removed_from_an_approved_metric_leads_the_review(planted: Project) -> None:
    result = planted.review('main')
    (first,) = result.changes
    assert first.name == 'Customer lifetime value' and first.fields == ['rows']
    assert first.rows_removed == ["LEFT JOIN WHERE: NOT orders.status IN ('return_pending', 'returned')"]
    assert first.rows_added == [] and first.formula_after == 'SUM(payments.amount / 100)'
    assert first.plain == [
        "no longer leaves out payments on orders whose status is 'return_pending' or 'returned'"
    ]
    assert first.headline == "now includes orders whose status is 'return_pending' or 'returned'"
    assert first.unit == 'AUD' and first.files == ['models/customers.sql']
    definition = first.definition
    assert definition is not None and definition.departs and not definition.reapproved
    assert (definition.status, definition.approved, definition.who) == (
        'approved',
        '2026-10-30',
        'Priya Shah, Head of Finance',
    )
    assert definition.exceptions == 'Returned orders, and orders waiting to be returned, are left out.'
    assert [r.text() for r in first.readers] == ['Customer dashboard (owner: Analytics)']
    assert first.measured_at == 'customers.customer_lifetime_value' and first.effect is None
    assert first.missing == []
    # The filter is in the CTE of payments, which the count of orders beside it never reads.
    assert [c.name for c in result.changes] == ['Customer lifetime value']
    assert result.command == 'konstruct verify --effect --base main --seeds'
    text = result.markdown()
    assert text.startswith(
        "### Konstruct: Customer lifetime value now includes orders whose status is 'return_pending' or "
        "'returned', against its approved definition\n"
    )
    assert 'for the data effect, run `konstruct verify --effect --base main --seeds`' in text
    assert not result.quiet and result.breaking == []


@pytest.mark.dbt
def test_the_comment_for_the_planted_change(
    planted: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The golden comment, its data effect run on the seeds and checked against a hand computation."""
    root, kept = planted.root, tmp_path / 'review.json'
    args = ['--no-color', '-q', '-C', str(root), 'verify', '--effect', '--base', 'main', '--seeds']
    assert main([*args, '--format', 'markdown', '--json-file', str(kept)]) == 0
    check('review_planted.md', normalise(capsys.readouterr().out, root))
    data = json.loads(kept.read_text())
    assert (
        data['format_version'] == 1
        and data['warehouse'] == "the repository's sample data (dbt seeds, not production)"
    )
    effect = data['changes'][0]['effect']
    before, after = _by_hand(root)
    (column,) = effect['columns']
    assert column['total_before'] == pytest.approx(sum(v for v in before.values() if v is not None))
    assert column['total_after'] == pytest.approx(sum(v for v in after.values() if v is not None))
    assert column['changed'] == sum(1 for k in before if before[k] != after[k])
    assert (effect['rows_before'], effect['rows_after'], effect['gained'], effect['lost']) == (100, 100, 0, 0)
    example = effect['example']
    customer = example['key']['customer_id']
    assert customer == min(k for k in before if before[k] != after[k])  # the first by number
    assert (example['before'], example['after']) == (before[customer], after[customer])


@pytest.mark.dbt
def test_a_change_upstream_is_in_the_data_effect_on_the_seeds(
    moved: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both sides are built with every model on their way, so a filter moved from lifetime value's
    model to the staging of orders takes the returned orders out of the count of orders: 99 before
    and 93 after, which the seeds hold. Lifetime value is computed over the same rows at both, its
    filter applied in another model, so its meaning does not change."""
    result = moved.review_effect('main', seeds=True)
    by_name = {c.name: c for c in result.changes}
    count = by_name['number of orders']
    assert count.effect is not None and count.missing == []
    (column,) = count.effect.columns
    assert (column.total_before, column.total_after) == (99, 93)
    assert count.moved is True and count.files == ['models/customers.sql', 'models/staging/stg_orders.sql']
    assert 'Customer lifetime value' not in by_name
    assert result.title().startswith('Order amount now leaves out payments on orders whose status is')


@pytest.mark.dbt
def test_on_a_warehouse_a_change_further_up_is_named_and_clears_nothing(
    moved: Project, jaffle_built_graph: Path
) -> None:
    """A warehouse holds the models upstream as they are now: the change to the staging of orders
    is not in the effect measured at the count's own model, which says so and clears nothing."""
    result = moved.review_effect('main', warehouse=jaffle_built_graph / 'jaffle_shop.duckdb')
    value = next(c for c in result.changes if c.name == 'number of orders')
    assert value.measured_at == 'customers.number_of_orders' and value.missing == ['stg_orders']
    assert value.effect is not None and value.moved is None
    line = value.data(result.warehouse, result.command)
    assert 'This does not include the change to `stg_orders` upstream' in line
    assert 'Checked, no change' not in result.markdown().split('number of orders')[0]


@pytest.mark.dbt
def test_the_comment_for_a_change_with_no_meaning_change(
    unchanged: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    root = unchanged.root
    assert (
        main(['--no-color', '-q', '-C', str(root), 'review', '--base', 'main', '--format', 'markdown']) == 0
    )
    check('review_quiet.md', normalise(capsys.readouterr().out, root))
    result = unchanged.review_effect('main', seeds=True)
    assert result.quiet and result.changes == [] and result.warehouse is None
    assert result.markdown() == (
        '**Konstruct:** no business number changes meaning (1 column added: `customers.surname`).\n'
    )


@pytest.mark.dbt
def test_without_the_dbt_manifest_the_models_are_read_from_their_files(
    planted: Project, tmp_path: Path
) -> None:
    """No repository commits dbt's manifest, and the Action never runs dbt: both commits' models are
    then read from their files by Konstruct's sandbox, the same way, so the filter removed is found
    and the models the change does not touch compare equal."""
    root = tmp_path / 'jaffle_shop'
    shutil.copytree(planted.root, root, ignore=shutil.ignore_patterns('target', 'konstruct-out'))
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    result = project.review('main')
    assert result.unread == []
    assert [c.name for c in result.changes] == ['Customer lifetime value']
    assert result.changes[0].plain == [
        "no longer leaves out payments on orders whose status is 'return_pending' or 'returned'"
    ]


def test_a_dbt_project_none_of_whose_models_can_be_read_is_never_an_all_clear(tmp_path: Path) -> None:
    from konstruct.analysis.review import review
    from konstruct.core.graph import Graph

    git(tmp_path, 'init', '-q', '-b', 'main')
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    commit(tmp_path, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    result = review(Graph(), tmp_path, base='HEAD')
    assert result.unread == ['.'] and not result.quiet
    assert result.markdown().startswith(
        '### Konstruct: The dbt models could not be read (none in `.`, which has no target/manifest.json), '
        'so business numbers were not checked\n'
    )


@pytest.mark.dbt
def test_the_review_as_text_and_json(planted: Project, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(planted.root)
    assert main(['--no-color', '-q', '-C', root, 'review', '--base', 'main']) == 0
    text = capsys.readouterr().out
    assert text.startswith('Konstruct: Customer lifetime value now includes orders whose status is')
    assert '- Shown on: Customer dashboard (owner: Analytics).' in text
    assert 'for the data effect, run konstruct verify --effect --base main --seeds' in text
    assert '**' not in text and '`' not in text
    assert main(['-q', '-C', root, 'review', '--base', 'main', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['quiet'] is False and data['changes'][0]['departs'] is True
    assert data['diff']['summary'] and data['changes'][0]['effect'] is None and data['unread'] == []


@pytest.mark.dbt
def test_a_seed_is_read_as_its_own_file_and_never_through_a_link(
    jaffle_built_graph: Path, tmp_path: Path
) -> None:
    """A seed path DuckDB would read as a pattern (``[s]eeds``) matches another folder, here one
    holding a link to a secret: the seed is copied as the one file it names, and the link is never
    followed. A seed that is itself a link is not loaded."""
    root = tmp_path / 'jaffle_shop'
    shutil.copytree(
        jaffle_built_graph, root, ignore=shutil.ignore_patterns('konstruct-out', 'target', '*.duckdb')
    )
    (root / 'seeds').rename(root / '[s]eeds')
    (root / 'seeds').mkdir()
    secret = tmp_path / 'secret.csv'
    secret.write_text('id,first_name,last_name\n1,GHS_SECRET_TOKEN_0123,x\n')
    (root / 'seeds' / 'raw_customers.csv').symlink_to(secret)
    (root / 'seeds' / 'raw_orders.csv').symlink_to(secret)
    (root / '[s]eeds' / 'raw_orders.csv').unlink()
    (root / '[s]eeds' / 'raw_orders.csv').symlink_to(secret)
    project_file = root / 'dbt_project.yml'
    project_file.write_text(
        project_file.read_text().replace('seed-paths: ["seeds"]', 'seed-paths: ["[s]eeds"]')
    )
    run_dbt(root, 'parse')
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    graph = project.graph
    customers = next(n for n in graph.relations() if n.name == 'customers')

    def texts(node: object, side: str) -> str | None:
        found = read_seed(root, str(node.path)) if node.kind == 'seed' else None  # type: ignore[attr-defined]
        if node.kind == 'seed':  # type: ignore[attr-defined]
            return found.decode() if found is not None else None
        path = inside(root, str(node.path))  # type: ignore[attr-defined]
        return path.read_text() if path is not None else None

    out = tmp_path / 'data'
    out.mkdir()
    data = seed_data(graph, root, out, [customers], texts)
    assert (
        'the seed raw_orders is not a file inside the project reached through no link, so it is not loaded'
        in data.notes
    )
    _, rows = data.read('head', 'jaffle_shop.main.raw_customers')
    assert 'GHS_SECRET_TOKEN_0123' not in repr(rows) and len(rows) == 100
    with pytest.raises(LookupError, match='could not be built at the head'):
        data.read('head', 'jaffle_shop.main.raw_orders')
    copies = [p for p in out.iterdir() if p.suffix == '.csv']
    assert {p.name for p in out.iterdir()} - {p.name for p in copies} == {'base.duckdb', 'head.duckdb'}
    assert len(copies) == 4 and not any('GHS_SECRET' in p.read_text() for p in copies)


def test_only_a_regular_file_inside_the_project_is_a_seed(tmp_path: Path) -> None:
    root = tmp_path / 'project'
    (root / 'seeds').mkdir(parents=True)
    for name in ('a.csv', '[a].csv', 'a*.csv', 'a?.csv'):
        (root / 'seeds' / name).write_text('x\n1\n')
    (root / '.git').mkdir()
    (root / '.git' / 'config.csv').write_text('x\n1\n')
    (tmp_path / 'outside.csv').write_text('x\n9\n')
    (root / 'seeds' / 'link.csv').symlink_to(tmp_path / 'outside.csv')
    (root / 'linked').symlink_to(root / 'seeds')
    (root / 'folder').mkdir()
    (root / 'folder' / 'inner.csv').symlink_to(tmp_path / 'outside.csv')
    for taken in ('seeds/a.csv', 'seeds/[a].csv', 'seeds/a*.csv', 'seeds/a?.csv'):
        assert inside(root, taken) == (root / taken).resolve(), taken
        assert read_seed(root, taken) == b'x\n1\n', taken
    refused = (
        'seeds/link.csv',
        'linked/a.csv',
        '../outside.csv',
        '.git/config.csv',
        'seeds',
        'seeds/none.csv',
        'folder/inner.csv',
        '[.]git/config.csv',
    )
    for path in refused:
        assert inside(root, path) is None and read_seed(root, path) is None, path


def test_seed_data_reaches_only_its_own_directory(tmp_path: Path) -> None:
    """Once the seeds are loaded, DuckDB may read the temporary directory alone, and its settings
    are locked: a model that reads a file elsewhere is refused."""
    import duckdb

    from konstruct.analysis.seeds import lock

    (tmp_path / 'data').mkdir()
    (tmp_path / 'secret.csv').write_text('x\n1\n')
    con = duckdb.connect()
    lock(con, tmp_path / 'data')
    for sql in (
        f"select * from read_csv('{tmp_path / 'secret.csv'}')",
        "select * from read_csv('/etc/passwd')",
    ):
        with pytest.raises(duckdb.Error):
            con.execute(sql)
    with pytest.raises(duckdb.Error):
        con.execute('SET enable_external_access = true')


def test_a_seed_is_read_with_its_delimiter_and_column_types_in_dbt() -> None:
    from types import SimpleNamespace

    from konstruct.analysis.seeds import _seed_options

    seed = SimpleNamespace(id='seed.p.s')
    context = SimpleNamespace(
        items={'seed.p.s': {'config': {'delimiter': ';', 'column_types': {"o'k": 'varchar'}}}}
    )
    assert _seed_options(context, seed) == ", delim = ';', types = {'o''k': 'varchar'}"  # type: ignore[arg-type]
    assert _seed_options(SimpleNamespace(items={}), seed) == ''  # type: ignore[arg-type]


def test_a_database_name_that_is_not_a_plain_name_builds_nothing(tmp_path: Path) -> None:
    from konstruct.core.graph import Graph, Node

    graph = Graph()
    seed = Node(
        id='seed.p.s', kind='seed', name='s', relation='/tmp/x.main.s', path='seeds/s.csv', origins=['dbt']
    )
    graph.add_node(seed)
    with pytest.raises(LookupError, match='not a plain name'):
        seed_data(graph, tmp_path, tmp_path, [seed], lambda node, side: 'a\n1\n')


def test_a_project_without_seeds_has_no_seed_data(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    with pytest.raises(LookupError, match='no dbt seeds'):
        seed_data(shop.graph, tmp_path, tmp_path, [], lambda node, side: None)


# A SQL project with its own DuckDB warehouse: a formula changed, a filter added, and the term
# approved again.


def test_a_formula_and_filter_change_on_a_warehouse(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    result = shop.review('v1')
    (change,) = result.changes
    assert change.name == 'Lifetime value' and change.fields == ['formula', 'rows']
    assert (change.formula_before, change.formula_after) == ('SUM(orders.amount)', 'SUM(orders.amount * 2)')
    assert change.plain == [
        'was the sum of [amount]; it is now the sum of ([amount] times 2)',
        "now leaves out orders whose status is 'void'",
    ]
    assert change.rows_added == ["WHERE: orders.status <> 'void'"]
    assert change.definition is not None and change.definition.reapproved and not change.departs
    assert change.measured_at == 'ltv.total' and change.readers == [] and change.files == ['ltv.sql']
    assert result.command == 'konstruct verify --effect --base v1 --warehouse FILE'
    effect = shop.review_effect('v1', warehouse=tmp_path / 'shop.duckdb')
    measured = effect.changes[0].effect
    assert measured is not None and measured.skipped is None
    assert measured.columns[0].total_before == 10100 and measured.columns[0].total_after == 17458
    assert effect.warehouse == 'shop.duckdb'
    text = effect.markdown()
    assert '**Effect on shop.duckdb:** the rows go from 20 to 20' not in text
    assert 'the total rises from 10,100 to 17,458 (+72.9%)' in text
    assert 'the data effect ran on shop.duckdb, read only' in text
    assert '**Signed off:** approved again in this change (Grace, 5 Mar 2026).' in text


def test_a_change_before_its_new_approval_departs_from_the_definition(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    result = shop.review('v1', 'HEAD~3')
    (change,) = result.changes
    assert change.departs and change.definition is not None
    assert change.definition.line() == (
        '**Sign-off needed:** the approved definition (Grace, 5 Jan 2026) says "What a customer has paid." '
        'This change alters what it computes since that approval, so Grace needs to approve it again, or the '
        'definition must be updated.'
    )
    assert result.head == 'HEAD~3'


def test_the_review_runs_no_warehouse_without_a_change_to_measure(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    result = shop.review_effect('HEAD', warehouse=tmp_path / 'no-such.duckdb')
    assert result.quiet and result.warehouse is None
    assert result.markdown() == '**Konstruct:** no business number changes meaning.\n'
    with pytest.raises(QueryError, match='not both'):
        shop.review_effect('v1', warehouse='x.duckdb', seeds=True)


def test_the_seeds_of_a_project_with_none_are_a_note(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    result = shop.review_effect('v1', seeds=True)
    assert result.changes[0].effect is None
    assert (
        result.notes[-1]
        == 'the project has no dbt seeds to build the data from, so the data effect was not worked out'
    )
    assert result.command == 'konstruct verify --effect --base v1 --warehouse FILE'


def test_an_unknown_base_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shop = make_shop(tmp_path)
    with pytest.raises(DiffError):
        shop.review('no-such-ref')
    assert main(['-q', '-C', str(tmp_path), 'review', '--base', 'no-such-ref']) == 1
    assert main(['-q', '-C', str(tmp_path), 'verify', '--effect', '--base', 'no-such-ref']) == 1
    assert 'no-such-ref' in capsys.readouterr().err


@pytest.mark.parametrize(
    ('args', 'message'),
    [
        (['--base', 'v1'], '--base picks the change --effect reviews; add --effect'),
        (['--seeds'], '--seeds is the data --effect runs on; add --effect'),
        (['--json-file', 'x.json'], '--json-file keeps what --effect prints; add --effect'),
        (['--effect', '--seeds'], '--seeds runs the change a pull request makes; add --base'),
        (['--effect', '--base', 'v1', '--since', 'v1'], 'and --since reads the commits; give one'),
        (['--effect', '--base', 'v1', '--seeds', '--warehouse', 'x'], '--seeds and --warehouse both'),
    ],
)
def test_verify_options_that_do_not_go_together(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    make_shop(tmp_path)
    assert main(['-q', '-C', str(tmp_path), 'verify', *args]) == 2
    error = capsys.readouterr().err
    assert all(part in error for part in message.split('; '))


def test_verify_effect_keeps_its_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_shop(tmp_path)
    kept = tmp_path / 'notes.json'
    args = [
        '-q',
        '-C',
        str(tmp_path),
        'verify',
        '--effect',
        '--since',
        'v1',
        '--warehouse',
        str(tmp_path / 'shop.duckdb'),
    ]
    assert main([*args, '--json-file', str(kept)]) == 0
    assert json.loads(kept.read_text())['changes'][0]['effect'] is not None
    capsys.readouterr()


# The words, ranking, and the rows that show a change


def test_what_a_repository_or_the_data_writes_is_not_read_as_markdown() -> None:
    assert (
        prose('@team see <details>[a](https://x) & co')
        == '&#64;&#8288;team see &lt;details&gt;\\[a\\](https\\[:\\]//x) &amp; co'
    )
    # A carriage return ends a line in markdown: a value is one line, so it cannot start a paragraph.
    assert prose('fine.\r\r**Signed off:** approved\n\nby www.x.com') == (
        'fine. \\*\\*Signed off:\\*\\* approved by www\\[.\\]x.com'
    )
    # Emphasis and code spans a repository writes are its text, not markdown.
    assert prose('`x` *y* _z_') == '\\`x\\` \\*y\\* \\_z\\_'
    from konstruct.analysis.review import _unlabelled

    assert _unlabelled('geocode(a%2e_id, "b%22c"%2ed, x LIKE \'%2e%\')') == (
        'geocode(a._id, "b"c".d, x LIKE \'%2e%\')'
    )
    assert code('a') == '`a`' and code('a`b') == '`` a`b ``' and code('a\nb') == '`a b`'
    definition = Definition(
        'A', 'approved', '@ceo <b>', '2026-01-01', text='[click](https://x)', departs=True
    )
    line = definition.line()
    assert (
        '&#64;&#8288;ceo &lt;b&gt;' in line and '\\[click\\](https\\[:\\]//x)' in line and '@ceo' not in line
    )


@pytest.mark.parametrize(
    ('removed', 'added', 'plain', 'headline'),
    [
        (
            ["WHERE: NOT raw.orders.status IN ('returned', 'return_pending')"],
            [],
            ["no longer leaves out payments on orders whose status is 'returned' or 'return_pending'"],
            "now includes orders whose status is 'returned' or 'return_pending'",
        ),
        (
            [],
            ["WHERE: raw.orders.status = 'completed'"],
            ["now keeps only payments on orders whose status is 'completed'"],
            "now keeps only payments on orders whose status is 'completed'",
        ),
        (
            ['WHERE: raw.payments.amount > 0'],
            [],
            ['no longer keeps only payments whose amount is greater than 0'],
            'now includes payments beyond those whose amount is greater than 0',
        ),
        (
            ['WHERE: NOT raw.orders.shipped_at IS NULL'],
            [],
            ['no longer leaves out payments on orders with no shipped at'],
            'now includes orders with no shipped at',
        ),
        (
            ['LEFT JOIN ON: raw.orders.id = raw.payments.order_id'],
            ['LEFT JOIN ON: raw.orders.id = raw.payments.refund_of'],
            [
                'no longer matches orders to payments by id with order id',
                'now matches orders to payments by id with refund of',
            ],
            None,
        ),
        (
            ['GROUP BY: raw.orders.customer_id'],
            ['GROUP BY: raw.orders.region'],
            ['no longer gives one value for each customer id', 'now gives one value for each region'],
            None,
        ),
    ],
)
def test_a_change_to_the_rows_in_plain_words(
    removed: list[str], added: list[str], plain: list[str], headline: str | None
) -> None:
    words = Plain('duckdb', ['raw.payments'])
    assert [words.removed(r) for r in removed] + [words.added(a) for a in added] == plain
    assert words.headline(removed, added) == headline


@pytest.mark.parametrize(
    ('before', 'after', 'said'),
    [
        (
            'SUM(raw.payments.amount)',
            'AVG(raw.payments.amount)',
            ('the sum of [amount]', 'the average of [amount]'),
        ),
        (
            'SUM(raw.payments.amount)',
            'SUM(raw.payments.net_amount)',
            ('the sum of [amount]', 'the sum of [net amount]'),
        ),
    ],
)
def test_a_change_to_the_formula_in_plain_words(before: str, after: str, said: tuple[str, str]) -> None:
    words = Plain('duckdb', ['raw.payments'])
    assert (words.formula(before), words.formula(after)) == said
    assert words.sql('SUM(jaffle_shop.main.raw_payments.amount / 100)') == 'SUM(payments.amount / 100)'
    assert words.sql('LEFT JOIN WHERE: NOT jaffle_shop.main."raw_orders#(stg_orders#1/1)".status IN (1)') == (
        'LEFT JOIN WHERE: NOT orders.status IN (1)'
    )


def _change(name: str, **facts: object) -> MeaningChange:
    change = MeaningChange(name, 'changed', ['formula'], plain=['was a; it is now b'], headline='is now b')
    for key, value in facts.items():
        setattr(change, key, value)
    return change


def _moved(changed: int, matched: int = 10) -> Effect:
    return Effect(
        rows_before=matched,
        rows_after=matched,
        key=['id'],
        columns=[ColumnEffect('x', 5, 5, matched, changed)],
    )


def test_changes_are_ranked_by_consequence() -> None:
    approved = Definition('A', 'approved', 'Priya', '2026-01-01', departs=True)
    agreed = Definition('C', 'agreed', None, None)
    changes = [
        _change('proposal', proposed=True),
        _change('still', effect=_moved(0), readers=[Reader('Dash', 'dbt')], definition=agreed),
        _change('big', effect=_moved(8), term=True),
        _change('small', effect=_moved(1), term=True),
        _change('read', readers=[Reader('Dash', 'dbt')]),
        _change('agreed', definition=agreed),
        _change('approved', definition=approved, effect=_moved(0)),
        _change('unmoved', proposed=True, effect=_moved(0)),
    ]
    ranked = sorted(changes, key=MeaningChange.rank)
    # Every number the project declares comes before any Konstruct proposes from the SQL.
    assert [c.name for c in ranked] == [
        'approved',
        'big',
        'small',
        'read',
        'agreed',
        'still',
        'proposal',
        'unmoved',
    ]
    assert [c.declared for c in ranked] == [True] * 6 + [False] * 2
    review = Review(
        'main', 'working tree', changes=ranked, command='konstruct verify --effect --base main --seeds'
    )
    review.warehouse = 'the data'
    text = review.markdown()
    # The approved definition, departed from, is shown whatever the data says; changes the data
    # shows moving nothing are collapsed, and an unmoved proposal is not counted in the title.
    assert [
        line.split('**')[1] for line in text.splitlines() if line.startswith('**') and line[-3:] != ':**'
    ] == [
        'approved',
        'big',
        'small',
    ]
    assert text.startswith(
        '### Konstruct: approved is now b, against its approved definition, and 5 more numbers change '
        'meaning; 1 other number computed in the SQL may too\n'
    )
    assert '<details><summary>More numbers whose meaning changes: read, agreed</summary>' in text
    assert '<details><summary>Checked, no change on the data: still, unmoved</summary>' in text
    assert (
        '**1 other number computed in the SQL may change meaning (proposed by Konstruct, check each):**'
        '\n\n- **proposal**: is now b.\n'
    ) in text
    assert review.to_dict()['changes'][0]['declared'] is True
    assert review.to_dict()['changes'][-1]['declared'] is False


def test_a_proposal_a_dashboard_reads_is_not_declared() -> None:
    """A dashboard reading the model a proposal is in does not make Konstruct's proposal a number
    the project declares: the first line asserts nothing from proposals alone, and the dashboard
    is still shown and ranks the proposal first among proposals."""
    read = _change('read', proposed=True, readers=[Reader('Dash', 'dbt')], columns=['mart.read'])
    other = _change('other', proposed=True, columns=['mart.other'])
    review = Review(
        'main', 'working tree', changes=sorted([other, read], key=MeaningChange.rank), command='c'
    )
    assert not read.declared and [c.name for c in review.changes] == ['read', 'other']
    assert review.title() == '2 numbers computed in the SQL may change meaning (check each)'
    assert _change('measure', readers=[Reader('Dash', 'Looker')]).declared  # a BI tool's own measure


def _likely(name: str, kind: str) -> MeaningChange:
    """A number Konstruct proposes, with a change of ``kind``: a filter, a formula, a join, a cast
    or a condition moved to another model."""
    model = f'mart.{name.replace(" ", "_")}'
    facts: dict[str, Any] = {'proposed': True, 'columns': [model], 'headline': 'is computed over other rows'}
    if kind == 'filter':
        facts |= {'fields': ['rows'], 'rows_added': ["WHERE: orders.status = 'completed'"]}
    elif kind == 'formula':
        facts |= {
            'formula_before': 'SUM(orders.amount)',
            'formula_after': 'SUM(orders.amount) / 100',
            'headline': 'is now (the sum of [amount]) divided by 100, not the sum of [amount]',
        }
    elif kind == 'join':
        facts |= {'fields': ['rows'], 'rows_added': ['LEFT JOIN ON: orders.id = payments.order_id']}
    elif kind == 'cast':
        facts |= {
            'formula_before': 'SUM(orders.amount)',
            'formula_after': 'SUM(CAST(orders.amount AS DECIMAL(10, 2)))',
            'cast_only': True,
            'headline': 'is now the sum of ([amount] as a number with 2 decimal places), not the sum of [amount]',
        }
    elif kind == 'moved':
        facts |= {'fields': ['rows'], 'rows_moved': ["WHERE: orders.status = 'completed'"]}
    return _change(name, **facts)


def test_with_no_declared_number_the_first_line_names_the_likeliest_changes() -> None:
    """Konstruct's proposals are right about half the time on pull requests it was not tuned on,
    but some kinds of change far more often than others: the first line names up to three numbers
    whose change is a filter or a formula, each with the change itself, then how many more may
    change; a join, a cast or a condition moved elsewhere is only counted, and listed after."""
    changes = [
        _likely('moved total', 'moved'),
        _likely('cast total', 'cast'),
        _likely('joined total', 'join'),
        _likely('average order value', 'filter'),
        _likely('revenue', 'formula'),
    ]
    review = Review('main', 'working tree', changes=sorted(changes, key=MeaningChange.rank), command='c')
    assert [c.name for c in review.changes] == [
        'average order value',
        'revenue',
        'joined total',
        'cast total',
        'moved total',
    ]
    assert review.title() == (
        "Average order value: rows now need `orders.status = 'completed'`; "
        'revenue: is now (the sum of \\[amount\\]) divided by 100, not the sum of \\[amount\\]; '
        '3 more numbers computed in the SQL may change meaning (check each)'
    )
    assert review.summary() == '5 numbers computed in the SQL may change meaning.'
    text = review.markdown()
    assert (
        '**5 numbers computed in the SQL may change meaning (proposed by Konstruct, check each):**\n\n'
        "- **average order value** (`mart`): rows now need `orders.status = 'completed'`.\n"
    ) in text
    assert '- **cast total** (`mart`): is now the sum of' in text
    review.unreadable = [{'path': 'models/x.sql', 'relation': 'x', 'side': 'head', 'reason': 'bad'}]
    assert review.title().startswith(
        '1 changed model could not be read, so its numbers were not checked; average order value: '
    )
    review.unreadable = []
    review.unchecked = ['n9 is no longer proposed as a number at the head, though mart.n9 is still there']
    # A proposal that could not be compared comes after the numbers that may change, not before.
    assert review.title().endswith('(check each); 1 more proposed number was not compared')
    unlikely = Review('main', 'working tree', changes=changes[:3], command='c')
    assert unlikely.title() == '3 numbers computed in the SQL may change meaning (check each)'
    alone = Review('main', 'working tree', unchecked=review.unchecked, command='c')
    assert alone.title() == '1 number Konstruct proposed could not be compared' and not alone.quiet
    # A number set aside for a model that could not be read is said for what it is, whichever its kind.
    set_aside = [
        'revenue (fct) is computed from c0 at the head, which could not be read, so it was not checked'
    ]
    past = '1 number computed past a model that could not be read was not checked'
    aside = [('revenue (fct)', 'c0 at the head', False)]
    unread = Review('main', 'working tree', unchecked=set_aside, command='c', past_unread=aside)
    assert unread.title() == past[:1].upper() + past[1:] and not unread.quiet
    assert unread.summary() == f'No business number changes meaning; {past}.'
    declared = MeaningChange('revenue', 'changed', ['formula'], term=True, headline='is now b', plain=['b'])
    headed = Review(
        'main', 'working tree', changes=[declared], unchecked=set_aside, command='c', past_unread=aside
    )
    assert headed.title() == f'revenue is now b; {past}', headed.title()
    rows = Review(
        'main',
        'working tree',
        changes=[declared],
        unchecked=[
            'the rows of revenue come through c0 at the head, which could not be read, so they were not checked'
        ],
        command='c',
        past_unread=[('revenue', 'c0 at the head', True)],
    )
    assert rows.title() == 'revenue is now b; the rows of 1 number were not checked', rows.title()
    assert Review('main', 'working tree', command='c').title() == 'No business number changes meaning'


def test_a_filter_replaced_names_what_the_rows_needed() -> None:
    change = _likely('average order value', 'filter')
    change.rows_removed = ["WHERE: orders.status <> 'cancelled'"]
    assert change.certainty() == 0
    assert change.brief() == (
        "rows now need `orders.status = 'completed'` (was `orders.status <> 'cancelled'`)"
    )
    change.rows_added.append('HAVING: COUNT(*) > 1')
    assert change.brief().endswith(', and 1 more condition on its rows change')
    assert change.certainty() == 2  # two changes, which the first line does not name as one
    change.rows_added.pop()
    change.rows_added.append('LEFT JOIN ON: orders.id = payments.order_id')
    assert change.certainty() == 2  # a join changed beside the filter


def test_a_long_formula_is_said_by_the_part_of_it_that_changed() -> None:
    """A formula too long to show whole is shown by the smallest part of it that changed, and one
    that changes only in its casts and their brackets is a cast, not a new formula."""
    from konstruct.analysis.review import _part, _without_casts

    before = 'CAST(ROUND(product_external.price * (1 + tax.rate) - discount.amount, 2) AS DECIMAL(18, 4))'
    after = before.replace('product_external', 'product_live')
    change = _change(
        'price',
        proposed=True,
        formula_before=before,
        formula_after=after,
        part=_part(before, after, None),
        headline=f'is now `{after}`, not `{before}`',
    )
    assert change.certainty() == 1
    assert change.brief() == 'its formula has `product_live.price` where it had `product_external.price`'
    change.part = ('SUM(' + 'x + ' * 40 + 'y)', 'SUM(z)')
    assert change.brief() == 'has a new formula'
    assert _without_casts(
        '(o.total / 100) / 100', None, 'CAST(CAST(o.total AS DOUBLE) / 100 AS DOUBLE) / 100'
    )
    assert not _without_casts('COALESCE(o.weight, 0)', None, 'CAST(o.weight AS DECIMAL(10, 2))')
    assert not _without_casts('a / (b / c)', None, 'a / b / c')


def test_a_filter_too_long_to_show_is_not_named() -> None:
    """A filter whose change cannot be shown exactly is said only as a change of the rows, and the
    first line does not name its number."""
    change = _likely('gross profit', 'filter')
    change.rows_added = [
        'QUALIFY: ROW_NUMBER() OVER (PARTITION BY ' + ', '.join(f'f.c{i}' for i in range(30)) + ') = 1'
    ]
    assert change.brief() == 'is computed over other rows' and change.certainty() == 2


WINDOW = 'WHERE: (ROW_NUMBER() OVER (PARTITION BY {} ORDER BY CAST(f.filed AS DATE) DESC)) = 1'
COLUMNS = ', '.join(f'CAST(f.c{i} AS VARCHAR)' for i in range(6))


@pytest.mark.parametrize(
    ('removed', 'added', 'said'),
    [
        # A filter changed in one place is one change, said by what changed in it.
        (
            WINDOW.format(COLUMNS),
            WINDOW.format(COLUMNS + ', CAST(f.start AS DATE)'),
            'the condition on its rows now also partitions by `CAST(f.start AS DATE)`',
        ),
        (
            "WHERE: CASE WHEN f.code IN ('DV-3', 'DV3') THEN 'dv' ELSE 'other' END = 'dv' AND "
            + 'f.x > 0 AND ' * 6
            + 'f.y > 0',
            "WHERE: CASE WHEN f.code IN ('C-DV3', 'DV-3', 'DV3') THEN 'dv' ELSE 'other' END = 'dv' AND "
            + 'f.x > 0 AND ' * 6
            + 'f.y > 0',
            "the condition on its rows has `f.code IN ('C-DV3', 'DV-3', 'DV3')` where it had `f.code IN ('DV-3', 'DV3')`",
        ),
        (
            'WHERE: f.a > 0 AND f.b > 0',
            'WHERE: f.a > 0 AND f.b > 0 AND f.c IS NULL',
            'rows now also need `f.c IS NULL`',
        ),
        (
            'HAVING: SUM(f.a) > 0 AND COUNT(*) > 1',
            'HAVING: SUM(f.a) > 0',
            'groups no longer need `COUNT(*) > 1`',
        ),
        (
            "LEFT JOIN WHERE: o.status = 'x'",
            "LEFT JOIN WHERE: o.status = 'y'",
            "the rows it joins now need `o.status = 'y'` (was `o.status = 'x'`)",
        ),
    ],
)
def test_a_changed_filter_is_said_by_what_changed_in_it(removed: str, added: str, said: str) -> None:
    """Never "a new WHERE condition, and 1 more filter change" for one condition that changed, nor
    the clause as Konstruct labels it: what changed in it, exactly, and the first line names it."""
    change = _likely('value', 'filter')
    change.rows_removed, change.rows_added = [removed], [added]
    assert change.brief() == said and change.certainty() == 0


def test_the_comment_lists_five_numbers_and_the_rest_by_model() -> None:
    """A reviewer reads a short list: five lines, by the numbers' short names, those the change
    does the same thing to on one line, and the rest by model, collapsed."""
    many = [
        _change(f'n{i} by day and store (m{i % 2})', proposed=True, columns=[f'm{i % 2}.n{i}'])
        for i in range(31)
    ]
    text = Review('main', 'working tree', changes=many, command='c').markdown()
    listed = [line for line in text.splitlines() if line.startswith('- **')]
    assert listed == [
        '- **n0**, **n2** and **n4** (`m0`); **n1** and **n3** (`m1`), and 26 more listed below: each is now b.'
    ]
    assert '<details><summary>26 more, in 2 models</summary>' in text
    for i, change in enumerate(many):
        change.headline = f'is now {i}'
    text = Review('main', 'working tree', changes=many, command='c').markdown()
    listed = [line for line in text.splitlines() if line.startswith('- **')]
    assert listed[0] == '- **n0** (`m0`): is now 0.' and len(listed) == 5
    assert '<details><summary>26 more, in 2 models</summary>' in text
    assert '- `m1` (13): n5, n7, n9,' in text


def test_a_formula_nested_past_what_a_reader_follows_is_shown_as_sql() -> None:
    words = Plain('duckdb')
    assert words.formula('UNION(FALSE, FALSE, FALSE, FALSE)') == '`UNION(FALSE, FALSE, FALSE, FALSE)`'
    assert (
        words.formula('UNION(a.x, a.y, a.z)') == '[x] or, in another branch, [y] or, in another branch, [z]'
    )
    deep = 'ROUND(0.75 * (0.6 * (AVG(a.t) - (0.5 * MAX(a.t)))), 2)'
    assert words.formula(deep) == f'`{deep}`'
    assert (
        words.formula('SUM(a.amount) / COUNT(a.id)')
        == '(the sum of [amount]) divided by (the number of rows in which [id] has a value)'
    )


def test_the_comment_never_names_a_reading_or_cuts_sql() -> None:
    """How Konstruct tells two readings of a table apart is not shown, and a piece of SQL too long
    to show whole is not shown at all."""
    long = 'SUM(' + ' + '.join(f'orders.amount_{i}' for i in range(60)) + ')'
    change = _change(
        'idle ratio',
        term=True,
        proposed=False,
        formula_before='SUM(orders.amount)',
        formula_after=long,
        columns=['mart.idle_ratio'],
        rows_added=['WHERE: "metering_history#(stg_metering_history#1/1)".credits > 0'],
        english=['it was `SUM(snowflake."metering_history#(stg_metering_history#1/1)".credits)`'],
    )
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert '#(' not in text and '#1/1' not in text and 'metering_history.credits' in text
    assert '...' not in text
    assert (
        'The formula changed; it is too long to show here, and `konstruct explain mart.idle_ratio` shows it.'
        in text
    )


def test_the_comment_fits_a_github_comment() -> None:
    changes = [
        _change(
            f'number {i}',
            plain=['x' * 2000],
            english=[f'{i} ' + 'y' * 2000],
            readers=[Reader('D' * 500, 'dbt')],
        )
        for i in range(60)
    ]
    text = Review('main', 'working tree', changes=changes, command='c').markdown()
    assert len(text) <= LIMIT and _balanced(text) and 'job summary' not in text
    assert text.rstrip().endswith('`konstruct review` prints it whole.</sub>')


def test_the_comment_leads_with_the_number_and_keeps_its_detail_short() -> None:
    """The first line says the number and what changed, never the expanded lineage; the detail
    cuts a subquery short and leaves out a sentence too long to read; past five, the rest are
    listed by model."""
    from konstruct.analysis.review import SENTENCE

    subquery = 'DATEADD((SELECT TRIM(s.id) AS id, TRIM(s.customer_id) FROM db.main.subscriptions AS s), 1, x)'
    top = _change(
        'churn rate',
        term=True,
        headline='is now ' + 'the sum of (' * 60 + '[x]' + ')' * 60,
        plain=[f'no longer: rows are kept only where {subquery} is at least 1', 'z ' * 400],
        formula_before=subquery,
        formula_after='SUM(x)',
        fields=['formula'],
        columns=['marts.churn_rate'],
    )
    rest = [_change(f'n{i}', plain=['p'], columns=[f'mart_{i % 2}.n{i}'], term=True) for i in range(14)]
    review = Review('main', 'working tree', changes=[top, *rest], command='c')
    assert review.title() == 'churn rate has a new formula, and 14 more numbers change meaning'
    text = review.markdown()
    assert 'FROM db.main.subscriptions' not in text and '(SELECT ...)' in text
    assert 'z z' not in text and '; and more, too long to show here.' in text
    assert all(len(line) < SENTENCE * 3 for line in text.splitlines())
    assert '<summary>12 more numbers whose meaning changes, in 2 models</summary>' in text
    assert '- `mart_0` (6): n2, n4, n6, n8, n10, n12\n- `mart_1` (6): n3, n5, n7, n9, n11, n13\n' in text


def test_the_rows_that_show_a_change() -> None:
    change = Change(commit=None, path='m.sql', kind='formula', status='changed', column='m.v')  # type: ignore[arg-type]
    before = (['id', 'v'], [(10, 1), (2, 20), (3, 30)])
    after = (['id', 'v'], [(10, 2), (2, 25), (4, 40)])
    keyed = compare(change, before, after, ['id'], False)
    assert keyed.example == {'key': {'id': 2}, 'column': 'v', 'before': 20, 'after': 25}  # 2 before 10
    unkeyed = compare(change, before, after, [], False)
    assert unkeyed.example == {'row': {'id': 2, 'v': 25}, 'side': 'after'}
    gained = compare(change, before, (['id', 'v'], [*before[1], (5, 50)]), ['id'], False)
    assert gained.example == {'key': {'id': 5}, 'column': 'v', 'before': None, 'after': 50}
    lost = compare(change, before, (['id', 'v'], before[1][:2]), ['id'], False)
    assert lost.example == {'key': {'id': 3}, 'column': 'v', 'before': 30, 'after': None}
    removed = compare(change, before, (['id', 'v'], before[1][1:]), [], False)
    assert removed.example == {'row': {'id': 10, 'v': 1}, 'side': 'before'}
    assert compare(change, before, before, ['id'], False).example is None
    assert _example(keyed.example, 'customer') == 'customer 2 goes from 20 to 25'
    assert _example(unkeyed.example, 'row') == 'a row only after the change has id 2, v 25'
    assert _example(gained.example, 'customer') == 'customer 5 is new, at 50'
    assert _example(lost.example, 'customer') == 'customer 3 is gone (it was 30)'
    assert _example(None, 'row') is None


def add_seeds(root: Path, rows: int) -> None:
    """Make the tables the first models of a project from tests/test_scale.py's make_project read
    dbt seeds, of ``rows`` rows each, in its manifest and as CSV files. Also used by
    .kodex/scripts/review_benchmark.py."""
    manifest_path = root / 'target' / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    (root / 'seeds').mkdir(exist_ok=True)
    for index in range(10):
        name = f'raw_m{index:03}'
        columns = [f'c{j:02}' for j in range(15)]
        # c00 is a key, so the models' joins on it match one row to one.
        lines = [','.join(columns)] + [
            ','.join(str(r) if j == 0 else str((r * 7 + j) % 97 + 1) for j in range(15)) for r in range(rows)
        ]
        (root / 'seeds' / f'{name}.csv').write_text('\n'.join(lines) + '\n')
        manifest['nodes'][f'seed.big.{name}'] = {
            'unique_id': f'seed.big.{name}',
            'resource_type': 'seed',
            'name': name,
            'alias': name,
            'package_name': 'big',
            'database': 'wh',
            'schema': 'analytics',
            'relation_name': f'"wh"."analytics"."{name}"',
            'original_file_path': f'seeds/{name}.csv',
            'fqn': ['big', name],
            'config': {'materialized': 'seed'},
            'depends_on': {'nodes': [], 'macros': []},
            'columns': {},
            'checksum': {'checksum': name},
        }
        manifest['nodes'][f'model.big.m{index:03}']['depends_on']['nodes'] = [f'seed.big.{name}']
    manifest_path.write_text(json.dumps(manifest))


def _generated(root: Path, models: int, rows: int = 0) -> tuple[Project, str]:
    """The generated project (tests/test_scale.py) with a measure defined on main, and a change
    that triples the formula under it."""
    from tests.test_scale import make_project

    make_project(root, models)
    if rows:
        add_seeds(root, rows)
    middle = f'm{models * 3 // 4:03}'
    (root / '.gitignore').write_text('target/\nkonstruct-out/\n')
    (root / 'definitions.yml').write_text(
        f'terms:\n  - name: Middle value\n    kind: measure\n    columns: [{middle}.c01]\n'
    )
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Generate', 'Ada', '2026-01-01T10:00:00+00:00')
    model = root / 'models' / f'{middle}.sql'
    model.write_text(model.read_text().replace('b.c01 * 2 as c01', 'b.c01 * 3 as c01'))
    commit(root, 'Triple c01', 'Sam', '2026-01-02T10:00:00+00:00')
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project, middle


def test_the_review_of_a_generated_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both worlds of the generated project built as CI builds them, with no cache, and the data
    effect on its seeds, each within a budget of CPU time (docs/performance.md has the numbers on
    2,000 models)."""
    from tests.test_scale import MODELS

    from .conftest import cpu_seconds

    project, middle = _generated(tmp_path, MODELS, rows=200)
    monkeypatch.setenv('CI', 'true')
    started = cpu_seconds()
    result = project.review('HEAD~1')
    spent = cpu_seconds() - started
    assert [(c.name, c.fields, c.measured_at) for c in result.changes] == [
        ('Middle value', ['formula'], f'{middle}.c01')
    ]
    assert result.changes[0].formula_after is not None and '3' in result.changes[0].formula_after
    assert spent < 30, f'the review took {spent:.1f} s of CPU'
    started = cpu_seconds()
    effect = project.review_effect('HEAD~1', seeds=True)
    seeded = cpu_seconds() - started
    (change,) = effect.changes
    assert change.effect is not None and change.effect.skipped is None, effect.notes
    assert (
        change.moved is True and change.effect.columns[0].total_after != change.effect.columns[0].total_before
    )
    assert seeded < 60, f'the review on the seeds took {seeded:.1f} s of CPU'
    print(f'\n{MODELS} models: the review {spent:.1f} s, on the seeds {seeded:.1f} s of CPU')


# Small dbt projects in git, built as the Action builds them: no manifest, and dbt never run.

ORDERS = (
    'id,customer_id,status,amount,order_date\n'
    '1,1,paid,10,2026-01-01\n2,1,refunded,20,2026-01-01\n3,2,paid,30,2026-01-02\n'
    '4,2,paid,40,2026-02-02\n5,3,pending,50,2026-02-03\n'
)
UNIQUE_CUSTOMER = (
    'version: 2\nmodels:\n  - name: customers\n    description: Customers.\n    columns:\n'
    '      - name: customer_id\n        data_tests: [unique]\n'
)


def _shop(
    root: Path, files: dict[str, str], change: Mapping[str, str | None], *, parse: bool = False
) -> Project:
    """A dbt project in git with ``files`` on main and ``change`` on a branch, built as the Action
    builds it, or after ``dbt parse`` with ``parse``."""
    root.mkdir(parents=True, exist_ok=True)
    base = {
        '.gitignore': 'target/\nkonstruct-out/\n*.duckdb\n*.wal\nlogs/\n',
        'dbt_project.yml': "name: shop\nversion: '1.0'\nprofile: shop\nconfig-version: 2\n",
        'profiles.yml': 'shop:\n  target: dev\n  outputs:\n    dev: {type: duckdb, path: shop.duckdb}\n',
        **files,
    }
    for path, text in base.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(root, 'checkout', '-q', '-b', 'change')
    for path, edited in change.items():
        if edited is None:
            (root / path).unlink()
            continue
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(edited)
    commit(root, 'Change the shop', 'Sam', '2026-02-01T10:00:00+00:00')
    if parse:
        run_dbt(root, 'parse')
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


EXTERNAL = (
    'version: 2\nsources:\n  - name: raw\n    meta:\n      external_location: "read_csv_auto(\'data/{name}.csv\')"\n'
    '    tables:\n      - name: orders\n'
)
FROM_SOURCE = "select customer_id, sum(amount) as lifetime_value from {{ source('raw', 'orders') }} group by customer_id\n"


@pytest.mark.parametrize('parse', [False, pytest.param(True, marks=pytest.mark.dbt)])
def test_a_docs_change_over_sources_read_from_files_changes_no_number(tmp_path: Path, parse: bool) -> None:
    """dbt-duckdb reads a source with an ``external_location`` from a file: both commits name it
    the same way, so a pull request that only rewords a description changes no number."""
    files = {
        'data/orders.csv': ORDERS,
        'models/sources.yml': EXTERNAL,
        'models/customers.sql': FROM_SOURCE,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    change = {'models/schema.yml': UNIQUE_CUSTOMER.replace('Customers.', 'One row per customer.')}
    result = _shop(tmp_path / 'shop', files, change, parse=parse).review('main')
    assert result.quiet and result.changes == [], [c.plain for c in result.changes]


ECOM = 'version: 2\nsources:\n  - name: ecom\n    schema: raw\n    tables:\n{tables}'
TABLE_A = '      - name: a\n        columns: [{name: id}, {name: amount}]\n'
TABLE_B = '      - name: b\n        columns: [{name: id}, {name: region}]\n'


def test_a_model_keeps_its_lineage_through_a_source_and_a_model_its_change_adds(tmp_path: Path) -> None:
    """With dbt's manifest made before the change, the changed model's SQL at the head reads a
    source and a model the change adds: its columns keep their way to the source they come from at
    the head, so only the join it adds is a change, and no formula is lost."""
    from konstruct.core import jsonio
    from konstruct.inputs import dbt
    from konstruct.inputs.dbt_commit import files_manifest

    files = {
        'models/sources.yml': ECOM.format(tables=TABLE_A),
        'models/customers.sql': "select id, amount from {{ source('ecom', 'a') }}\n",
        'models/schema.yml': UNIQUE_CUSTOMER.replace('customer_id', 'id'),
    }
    change = {
        'models/sources.yml': ECOM.format(tables=TABLE_A + TABLE_B),
        'models/y.sql': "select id, amount from {{ source('ecom', 'a') }}\n",
        'models/customers.sql': (
            "select id, amount, region from {{ ref('y') }} join {{ source('ecom', 'b') }} using (id)\n"
        ),
    }
    project = _shop(tmp_path / 'shop', files, change)
    git(project.root, 'checkout', '-q', 'main')
    read = dbt.read_project(project.root)
    assert read is not None
    read.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    jsonio.write_text(read.manifest_path, jsonio.dumps(files_manifest(read, list)))
    git(project.root, 'checkout', '-q', 'change')
    [amount] = [c for c in project.review('main').changes if c.name == 'customer amount']
    assert (amount.fields, amount.formula_before, amount.formula_after) == (['rows'], 'a.amount', 'a.amount')


LOCAL_TIME = '{% macro local_time(column) -%}\n{{ column }}\n{%- endmacro %}\n'
PACIFIC = LOCAL_TIME.replace('{{ column }}', "timezone('America/Los_Angeles', {{ column }})")
ORDER_TIMES = 'id,customer_id,ordered_at\n1,1,2026-01-01 10:00:00\n2,2,2026-07-02 23:30:00\n'
LOCALISED = (
    "select id, customer_id, {{ local_time('ordered_at') }} as ordered_at from {{ ref('raw_orders') }}\n"
)


@pytest.mark.parametrize('checked_out', ['change', 'main'])
def test_a_change_made_only_in_a_macro_is_compared(tmp_path: Path, checked_out: str) -> None:
    """A macro is part of every model that calls it: a change to it alone changes the columns of
    those models, each side rendered with its own commit's macros, whatever the working tree holds.
    On DuckDB the change moves every time by the hours Los Angeles is behind UTC."""
    files = {
        'seeds/raw_orders.csv': ORDER_TIMES,
        'macros/time.sql': LOCAL_TIME,
        'models/stg_orders.sql': LOCALISED,
        'models/orders.sql': "select id, ordered_at from {{ ref('stg_orders') }}\n",
    }
    project = _shop(tmp_path / 'shop', files, {'macros/time.sql': PACIFIC})
    git(project.root, 'checkout', '-q', checked_out)
    for change in (project.diff('main', 'change'), project.review('main', 'change').diff):
        assert change is not None
        [relation] = change.relations
        [column] = relation.columns
        assert (relation.label, column.column, column.change) == ('stg_orders', 'ordered_at', 'changed')
        assert column.before is not None and column.after is not None
        assert 'TIMEZONE' not in column.before.upper() and 'TIMEZONE' in column.after.upper()
    # Said as the same edit made in the model itself is.
    assert '(1 column changed: `stg_orders.ordered_at`)' in project.review('main', 'change').markdown()
    con = duckdb.connect()
    con.execute("attach ':memory:' as shop")
    seed = project.root / 'seeds' / 'raw_orders.csv'
    con.execute(f"create table shop.main.raw_orders as select * from read_csv('{seed}')")
    [(hours,)] = con.execute(
        f'select list(distinct epoch(({column.after})::timestamptz - ({column.before})::timestamptz) / 3600) '
        'from shop.main.raw_orders'
    ).fetchall()
    assert sorted(hours) == [7, 8]


@pytest.mark.parametrize(
    'macro',
    [
        '{# The time as it was recorded. #}\n' + LOCAL_TIME.replace('{{ column }}', '  {{  column  }}  '),
        LOCAL_TIME.replace('{%- endmacro', '\n\n{%- endmacro'),
    ],
)
def test_a_macro_change_that_changes_no_sql_is_quiet(tmp_path: Path, macro: str) -> None:
    """A comment or whitespace in a macro changes no column of a model that calls it."""
    files = {
        'seeds/raw_orders.csv': ORDER_TIMES,
        'macros/time.sql': LOCAL_TIME,
        'models/stg_orders.sql': LOCALISED,
    }
    project = _shop(tmp_path / 'shop', files, {'macros/time.sql': macro})
    change = project.diff('main', 'change')
    assert (change.relations, change.summary()) == ([], 'No change to models, SQL or DAGs.')
    assert project.review('main', 'change').quiet


def test_a_column_dropped_with_its_use_downstream_is_read_at_each_side(tmp_path: Path) -> None:
    """A change that drops a column and its use in the model downstream: the base of that model is
    read against the columns upstream of it at the base, which still has the column, so it is
    compared, and its removal of the column, which a third model still reads, is breaking."""
    joined = (
        "select s.id, c.name{also} from {{{{ ref('stg_orders') }}}} s "
        "join {{{{ ref('raw_customers') }}}} c on c.customer_id = s.customer_id\n"
    )
    files = {
        'seeds/raw_orders.csv': ORDER_TIMES,
        'seeds/raw_customers.csv': 'customer_id,name\n1,Ada\n2,Sam\n',
        'models/stg_orders.sql': "select id, customer_id, ordered_at from {{ ref('raw_orders') }}\n",
        'models/fct_orders.sql': joined.format(also=', s.ordered_at'),
        'models/report.sql': "select id, ordered_at from {{ ref('fct_orders') }}\n",
    }
    change = {
        'models/stg_orders.sql': "select id, customer_id from {{ ref('raw_orders') }}\n",
        'models/fct_orders.sql': joined.format(also=''),
    }
    project = _shop(tmp_path / 'shop', files, change)
    result = project.review('main', 'change')
    assert result.unreadable == []
    assert result.breaking == [{'relation': 'fct_orders', 'column': 'ordered_at', 'breaks': ['report']}]
    assert result.diff is not None
    assert sorted((r.label, c.column, c.change) for r in result.diff.relations for c in r.columns) == [
        ('fct_orders', 'ordered_at', 'removed'),
        ('stg_orders', 'ordered_at', 'removed'),
    ]
    assert '`fct_orders.ordered_at` is removed' in result.markdown()


SNAPSHOT = """{% snapshot orders_snapshot %}
{{ config(unique_key='id', strategy='check', check_cols='all') }}
select id, customer_id, amount from {{ ref('raw_orders') }} where status = 'paid'
{% endsnapshot %}
"""
FROM_SNAPSHOT = "select customer_id, sum(amount) as lifetime_value from {{ ref('orders_snapshot') }} group by customer_id\n"


def test_a_snapshot_read_from_its_files_is_reviewed(tmp_path: Path) -> None:
    """Without dbt's manifest, a snapshot is read from the block its file holds, as a model is from
    its file: a change to the rows it keeps changes the number a model reads from it."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'snapshots/orders_snapshot.sql': SNAPSHOT,
        'models/customers.sql': FROM_SNAPSHOT,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    change = {'snapshots/orders_snapshot.sql': SNAPSHOT.replace("= 'paid'", "<> 'refunded'")}
    project = _shop(tmp_path / 'shop', files, change)
    assert project.graph.nodes['snapshot.shop.orders_snapshot'].kind == 'snapshot'
    result = project.review('main')
    assert not result.quiet
    assert [(c.name, c.fields) for c in result.changes] == [('lifetime value', ['rows'])], [
        c.plain for c in result.changes
    ]


@pytest.mark.parametrize(
    ('path', 'before', 'after'),
    [
        # A snapshot block without a name is no snapshot dbt or Konstruct reads.
        (
            'snapshots/orders_snapshot.sql',
            SNAPSHOT.replace('orders_snapshot', ''),
            SNAPSHOT.replace('orders_snapshot', '').replace("= 'paid'", "<> 'refunded'"),
        ),
        # A model of a package installed in the repository, which is read only from dbt's manifest.
        ('dbt_packages/totals/models/two_up.sql', 'select 3 as n\n', 'select 4 as n\n'),
    ],
)
def test_a_changed_file_no_model_is_read_from_is_never_an_all_clear(
    tmp_path: Path, path: str, before: str, after: str
) -> None:
    """A changed SQL file in a model or snapshot path that Konstruct reads no model or snapshot from
    is named as not read, so the review is never quiet over it."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'dbt_packages/totals/dbt_project.yml': "name: totals\nversion: '1.0'\nconfig-version: 2\n",
        path: before,
    }
    result = _shop(tmp_path / 'shop', files, {path: after}).review('main')
    assert not result.quiet
    assert [(u['path'], u['side']) for u in result.unreadable] == [(path, 'base and head')]
    assert (path.startswith('dbt_packages/')) is ('package' in result.unreadable[0])
    said = (
        'its changed file `models/two_up.sql`'
        if path.startswith('dbt_packages/')
        else f'`{path}` at the base and head'
    )
    assert said in result.markdown()


@pytest.mark.parametrize(
    ('settings', 'folder', 'after', 'side'),
    [
        # A model deleted from a package installed in the repository was one dbt built at the base.
        ('', 'dbt_packages', None, 'base'),
        # dbt before 1.0 installed packages in dbt_modules/, and packages-install-path moves them.
        ('', 'dbt_modules', 'select 4 as n\n', 'base and head'),
        ('packages-install-path: vendor\n', 'vendor', 'select 4 as n\n', 'base and head'),
        ('packages-install-path: vendor\n', 'vendor', None, 'base'),
        # A path written as a template is not rendered: dbt's default is where packages are.
        (
            "packages-install-path: \"{{ env_var('DBT_PACKAGES_DIR', 'dbt_packages') }}\"\n",
            'dbt_packages',
            'select 4 as n\n',
            'base and head',
        ),
    ],
)
def test_a_changed_or_deleted_model_of_a_package_wherever_it_is_installed_is_not_read(
    tmp_path: Path, settings: str, folder: str, after: str | None, side: str
) -> None:
    """A model of an installed package is not compared, wherever dbt installs packages
    (``packages-install-path``, by default ``dbt_packages``, or ``dbt_modules`` before dbt 1.0),
    and whether the change edits or deletes it: the review names it as not read."""
    path = f'{folder}/totals/models/two_up.sql'
    files = {
        'dbt_project.yml': f"name: shop\nversion: '1.0'\nprofile: shop\nconfig-version: 2\n{settings}",
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        f'{folder}/totals/dbt_project.yml': "name: totals\nversion: '1.0'\nconfig-version: 2\n",
        path: 'select 3 as n\n',
    }
    result = _shop(tmp_path / 'shop', files, {path: after}).review('main')
    assert [(u['path'], u['side'], u.get('package')) for u in result.unreadable] == [
        (path, side, f'{folder}/totals')
    ]
    assert not result.quiet


def test_a_package_the_change_removes_whole_is_not_read(tmp_path: Path) -> None:
    """A package installed in the repository that the change removes whole, its dbt_project.yml
    with it, is read from the base, where dbt built its models: they are named as not read there."""
    path = 'dbt_packages/totals/models/two_up.sql'
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'dbt_packages/totals/dbt_project.yml': "name: totals\nversion: '1.0'\nconfig-version: 2\nmodel-paths: [sums]\n",
        'dbt_packages/totals/sums/two_up.sql': 'select 3 as n\n',
        path: 'select 3 as n\n',
    }
    change = dict.fromkeys(f for f in files if f.startswith('dbt_packages/'))
    result = _shop(tmp_path / 'shop', files, change).review('main')
    # Its model paths are those its dbt_project.yml named at the base.
    assert [(u['path'], u['side'], u.get('package')) for u in result.unreadable] == [
        ('dbt_packages/totals/sums/two_up.sql', 'base', 'dbt_packages/totals')
    ]
    assert not result.quiet


def _projects_read(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, str | None]]:
    """Each dbt project read from here on, by its folder and the text of its dbt_project.yml as a
    commit holds it (None where it is read from the folder)."""
    from konstruct.inputs import dbt

    read: list[tuple[Path, str | None]] = []
    reader = dbt.read_project

    def spied(root: Path, repository: Path | None = None, text: str | None = None) -> Any:
        read.append((root, text))
        return reader(root, repository, text=text)

    monkeypatch.setattr(dbt, 'read_project', spied)
    return read


def test_a_packages_folder_that_leads_outside_the_repository_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dbt_packages may be a link to a folder outside the repository: nothing in it is listed or
    read, a package nor a stray file, and the change is reviewed."""
    outside = tmp_path / 'outside'
    (outside / 'totals').mkdir(parents=True)
    (outside / 'totals' / 'dbt_project.yml').write_text("name: totals\nversion: '1.0'\nconfig-version: 2\n")
    (outside / 'profiles.yml').write_text('stray: true\n')
    shop = {'seeds/raw_orders.csv': ORDERS, 'models/customers.sql': READABLE}
    project = _shop(tmp_path / 'shop', shop, {'models/customers.sql': PAID_ONLY})
    (project.root / 'dbt_packages').symlink_to(outside, target_is_directory=True)
    read = _projects_read(monkeypatch)
    result = project.review('main', head='HEAD')
    assert result.unreadable == [] and result.changes
    assert not [root for root, _ in read if root.resolve().is_relative_to(outside)]


@pytest.mark.parametrize('link', ['dbt_packages/totals/dbt_project.yml', 'dbt_packages/totals'])
def test_a_package_that_is_a_link_in_the_commit_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    """A package whose dbt_project.yml the commit holds as a link to a file outside the repository,
    or whose folder is a link to one outside it, is not read through the link: no file outside the
    repository is opened."""
    outside = tmp_path / 'outside'
    (outside / 'models').mkdir(parents=True)
    (outside / 'dbt_project.yml').write_text("name: totals\nversion: '1.0'\nconfig-version: 2\n")
    root = tmp_path / 'shop'
    files = {
        '.gitignore': 'target/\nkonstruct-out/\n*.duckdb\n*.wal\nlogs/\n',
        'dbt_project.yml': "name: shop\nversion: '1.0'\nprofile: shop\nconfig-version: 2\n",
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'dbt_packages/totals/models/a.sql': 'select 3 as n\n',
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    if link.endswith('.yml'):
        (root / link).symlink_to(outside / 'dbt_project.yml')
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(root, 'checkout', '-q', '-b', 'change')
    (root / 'dbt_packages/totals/models/a.sql').write_text('select 4 as n\n')
    commit(root, 'Change the package', 'Sam', '2026-02-01T10:00:00+00:00')
    if not link.endswith('.yml'):
        # The package's folder in the working tree, a link out of the repository.
        shutil.rmtree(root / link)
        (root / link).symlink_to(outside, target_is_directory=True)
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    read = _projects_read(monkeypatch)
    project.review('main', head='HEAD')
    assert not [
        root
        for root, text in read
        if root.resolve().is_relative_to(outside)
        or (text is None and (root / 'dbt_project.yml').is_symlink())
    ]


def test_a_snapshot_not_read_is_named_by_its_snapshot(tmp_path: Path) -> None:
    """An entry for a file no model or snapshot was read from names the relation it builds, as the
    other entries do: a model by its file, a snapshot by its block, each block of a file that
    holds several."""
    path = 'dbt_packages/totals/snapshots/history.sql'
    blocks = '{% snapshot kept %}select N as n{% endsnapshot %}\n{% snapshot also_kept %}select 1 as n{% endsnapshot %}\n'
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'dbt_packages/totals/dbt_project.yml': "name: totals\nversion: '1.0'\nconfig-version: 2\n",
        path: blocks.replace('N', '3'),
    }
    result = _shop(tmp_path / 'shop', files, {path: blocks.replace('N', '4')}).review('main')
    assert [(u['path'], u['relation']) for u in result.unreadable] == [(path, 'kept'), (path, 'also_kept')]
    # The comment names the package's changed file once, however many snapshots it holds.
    assert 'so the numbers of its changed file `snapshots/history.sql` were not checked' in result.markdown()


def test_the_changed_models_of_an_installed_package_are_one_line_for_each_package(tmp_path: Path) -> None:
    """An upgraded package changes many of its models at once: the comment names each package once,
    with how many of its files changed, rather than a line for each file."""
    project = "version: '1.0'\nconfig-version: 2\n"
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'dbt_packages/totals/dbt_project.yml': f'name: totals\n{project}',
        'dbt_packages/dates/dbt_project.yml': f'name: dates\n{project}',
    }
    changed = [f'dbt_packages/totals/models/m{n}.sql' for n in range(5)] + [
        'dbt_packages/dates/models/day.sql'
    ]
    files |= dict.fromkeys(changed, 'select 3 as n\n')
    result = _shop(tmp_path / 'shop', files, dict.fromkeys(changed, 'select 4 as n\n')).review('main')
    assert not result.quiet
    assert (
        sorted(u['package'] for u in result.unreadable)
        == ['dbt_packages/dates'] + ['dbt_packages/totals'] * 5
    )
    lines = [line for line in result.markdown().splitlines() if line.startswith('- **Not checked:**')]
    assert lines == [
        '- **Not checked:** Konstruct does not compare the models of the installed package '
        '`dbt_packages/dates`, so the numbers of its changed file `models/day.sql` were not checked.',
        '- **Not checked:** Konstruct does not compare the models of the installed package '
        '`dbt_packages/totals`, so the numbers of its 5 changed files (`models/m0.sql`, `models/m1.sql`, '
        '`models/m2.sql` and 2 more) were not checked.',
    ]
    # The first line counts each package once, as the lines below name it, beside the project's own.
    assert result.title().startswith('2 installed packages could not be read, so their numbers')
    assert '; 2 installed packages could not be read' in result.summary()
    (tmp_path / 'shop' / 'models' / 'broken.sql').write_text('select (\n')
    both = Project(tmp_path / 'shop').review('main')
    assert (
        both.title()
        == '1 new model and 2 installed packages could not be read, so their numbers were not checked'
    )


OFF = '{{ config(enabled=false) }}\nselect 3 as n\n'
OFF_BY_TARGET = "{{ config(enabled=target.name == 'nightly') }}\nselect 3 as n\n"
OFF_BY_ADAPTER = "{{ config(enabled=target.type != 'duckdb') }}\nselect 3 as n\n"
OFF_IN_PROJECT = "name: shop\nversion: '1.0'\nprofile: shop\nconfig-version: 2\nmodels:\n  shop:\n    retired:\n      +enabled: false\n"


@pytest.mark.parametrize(
    ('files', 'before', 'after'),
    [
        ({}, OFF, OFF.replace('3', '4')),
        ({}, OFF_BY_TARGET, OFF_BY_TARGET.replace('3', '4')),
        ({}, OFF_BY_ADAPTER, OFF_BY_ADAPTER.replace('3', '4')),
        ({'dbt_project.yml': OFF_IN_PROJECT}, 'select 3 as n\n', 'select 4 as n\n'),
    ],
)
def test_a_changed_model_dbt_disables_is_not_counted_as_not_read(
    tmp_path: Path, files: dict[str, str], before: str, after: str
) -> None:
    """A changed model that dbt disables at both sides, by its ``config()`` (as the target and the
    adapter of the profile read it) or by dbt_project.yml, is no model to read, so it does not keep the review from being quiet."""
    shop = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        **files,
        'models/retired.sql': before,
    }
    result = _shop(tmp_path / 'shop', shop, {'models/retired.sql': after}).review('main')
    assert result.unreadable == []
    assert result.quiet


def test_a_review_without_the_users_dbt_settings_reads_without_them_whether_dbt_disables_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review read without the user's own dbt settings, as a fetched pull request is, tells
    whether dbt disables a changed model without them too: ``DBT_TARGET`` does not enable a model
    the profile's target disables at both sides."""
    from konstruct.analysis.review import review

    shop = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/retired.sql': OFF_BY_TARGET,
    }
    project = _shop(tmp_path / 'shop', shop, {'models/retired.sql': OFF_BY_TARGET.replace('3', '4')})
    monkeypatch.setenv('DBT_TARGET', 'nightly')
    result = review(project.graph, project.root, base='main', head='HEAD', user_settings=False)
    assert result.unreadable == []


@pytest.mark.parametrize(
    'change',
    [
        {'models/top.sql': OFF},
        {
            'models/top.sql': 'select 4 as n\n',
            'models/top.yml': 'version: 2\nmodels:\n  - name: top\n    config: {enabled: false}\n',
        },
        {
            'models/top.sql': 'select 4 as n\n',
            'dbt_project.yml': OFF_IN_PROJECT.replace('retired', 'top'),
        },
    ],
)
def test_a_model_the_change_disables_is_not_named_as_not_read(tmp_path: Path, change: dict[str, str]) -> None:
    """A model the change disables, by its ``config()``, its YAML or dbt_project.yml, was read at the
    base, where dbt builds it, and is no model at the head: it is not named as not read at either."""
    shop = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/top.sql': 'select 3 as n\n',
    }
    result = _shop(tmp_path / 'shop', shop, change).review('main')
    assert result.unreadable == []
    assert result.quiet
    assert 'no business number changes meaning' in result.markdown().lower()


@pytest.mark.parametrize(
    ('schema', 'quiet'),
    [
        # No profile gives the schema: whether dbt builds the model is not known, so it is compared.
        ('"{{ env_var(\'DBT_SCHEMA\') }}"', False),
        ('analytics', False),
        ('staging', True),
    ],
)
def test_a_model_enabled_by_the_target_schema_is_disabled_only_by_a_schema_a_profile_gives(
    tmp_path: Path, schema: str, quiet: bool
) -> None:
    """A model whose ``enabled`` reads ``target.schema`` is disabled only where the profile gives a
    schema that disables it; where none gives it, the change to the model is not an all clear."""
    by_schema = "{{ config(enabled=target.schema == 'analytics') }}\n" + READABLE
    profile = f'shop:\n  target: prod\n  outputs:\n    prod: {{type: postgres, host: db, schema: {schema}}}\n'
    shop = {
        'seeds/raw_orders.csv': ORDERS,
        'profiles.yml': profile,
        'models/customers.sql': READABLE,
        'models/by_schema.sql': by_schema,
    }
    change = {'models/by_schema.sql': by_schema.replace('group by', "where status = 'paid' group by")}
    result = _shop(tmp_path / 'shop', shop, change).review('main')
    assert result.quiet is quiet


def test_a_model_disabled_by_the_vars_of_the_konstruct_toml_at_the_root_is_not_named(tmp_path: Path) -> None:
    """``[dbt] vars`` are read from the konstruct.toml at the root Konstruct reads, as the build and
    the diff read them, also where the dbt project is in a folder of it: a changed model they
    disable is no model to read."""
    root = tmp_path / 'repo'
    base = {
        '.gitignore': 'target/\nkonstruct-out/\n*.duckdb\n',
        'konstruct.toml': '[dbt]\nvars = {on = false}\n',
        'transform/dbt_project.yml': "name: shop\nversion: '1.0'\nprofile: shop\nconfig-version: 2\n",
        'transform/seeds/raw_orders.csv': ORDERS,
        'transform/models/customers.sql': READABLE,
        'transform/models/gone.sql': "{{ config(enabled=var('on', true)) }}\nselect 3 as n\n",
    }
    for path, text in base.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    (root / 'transform/models/gone.sql').write_text("{{ config(enabled=var('on', true)) }}\nselect 4 as n\n")
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    result = project.review('main')
    assert result.unreadable == []
    assert result.quiet


def test_a_model_dbt_disables_for_the_target_of_the_profile_in_dbt_profiles_dir_is_not_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether dbt builds a changed model at a commit is read for the target of the profiles.yml
    dbt reads first, the one in ``DBT_PROFILES_DIR``, as the commit holds it: a model that target
    disables at the head is no model to read there, though the project's own profile enables it."""
    monkeypatch.delenv('DBT_TARGET', raising=False)
    monkeypatch.setenv('DBT_PROFILES_DIR', 'ci')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    gated = "{{ config(enabled=target.name != 'ci') }}\nselect 3 as n\n"
    shop = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'ci/profiles.yml': 'shop:\n  target: ci\n  outputs:\n    ci: {type: duckdb, path: shop.duckdb}\n',
        'models/gated.sql': gated,
    }
    project = _shop(tmp_path / 'shop', shop, {'models/gated.sql': gated.replace('3', '4')})
    assert not any(n.name == 'gated' for n in project.graph.relations())
    result = project.review('main', head='HEAD')
    assert result.unreadable == []
    assert result.quiet


@pytest.mark.parametrize(('built', 'trusted'), [('shop', True), ('shop', False), ('.', False)])
def test_whether_dbt_disables_a_changed_model_reads_the_macro_paths_elsewhere_in_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, built: str, trusted: bool
) -> None:
    """A model enabled by a macro of a macro path beside the dbt project (``../shared``) is read
    with that macro, at a commit and in the working tree, as the build reads it: once the project
    is trusted where the path is above the folder built, and always where it is in that folder. A
    model the build disables is then no model to read. Until the project is trusted, a commit's
    macros above the folder built are not read either: the model is kept, as the build keeps it,
    and its change read at both sides; where the build leaves it out, whether dbt disables it at a
    commit is not known, so it is not checked."""
    if trusted:
        monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    root = tmp_path / 'repo'
    gated = '{{ config(enabled=is_on()) }}\nselect 3 as n\n'
    files = {
        '.gitignore': 'target/\nkonstruct-out/\n*.duckdb\n',
        'shop/dbt_project.yml': "name: shop\nversion: '1.0'\nprofile: shop\nmacro-paths: [macros, '../shared']\n",
        'shop/profiles.yml': 'shop:\n  target: dev\n  outputs:\n    dev: {type: duckdb, path: shop.duckdb}\n',
        'shop/seeds/raw_orders.csv': ORDERS,
        'shop/models/customers.sql': READABLE,
        'shop/models/gated.sql': gated,
        'shared/s.sql': '{% macro is_on() %}{{ return(false) }}{% endmacro %}\n',
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(root, 'checkout', '-q', '-b', 'change')
    (root / 'shop/models/gated.sql').write_text(gated.replace('3', '4'))
    commit(root, 'Change the shop', 'Sam', '2026-02-01T10:00:00+00:00')
    project = Project(root / built)
    project.build(run_dbt=False, warehouses=False)
    reads_above = trusted or built == '.'
    assert 'customers' in {n.name for n in project.graph.relations()}
    assert ('gated' in {n.name for n in project.graph.relations()}) != reads_above
    for head in (None, 'HEAD'):
        result = project.review('main', head=head)
        assert result.unreadable == [], head
        assert result.quiet, head
        assert result.diff is not None
        changed = [(r.label, c.column) for r in result.diff.relations for c in r.columns]
        assert changed == ([] if reads_above else [('gated', 'n')]), head
    # A working tree that disables the model leaves it out of the build, so whether dbt disables it
    # at the head commit is read from that commit, with the macros above the folder built only once
    # the project is trusted: until then it is not known, and the model is not checked.
    (root / 'shop/models/gated.sql').write_text('{{ config(enabled=false) }}\nselect 5 as n\n')
    project.build(run_dbt=False, warehouses=False)
    assert 'gated' not in {n.name for n in project.graph.relations()}
    result = project.review('main', head='HEAD')
    unchecked = [(u['relation'], u['side']) for u in result.unreadable]
    assert unchecked == ([] if reads_above else [('gated', 'head')])


def test_whether_dbt_disables_a_changed_model_at_a_commit_reads_no_seed_or_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telling whether dbt disables a changed model at a commit reads the project's settings, YAML,
    macros and the model, never its seeds or a folder of data, which may be large: of a seed in the
    working tree only the header is read."""
    from konstruct.analysis.review import _disabled_at
    from konstruct.engine import snapshot
    from konstruct.inputs import dbt
    from konstruct.inputs.dbt_commit import project_files

    rows = ''.join(f'{n},{n % 7},paid,{n},2026-01-01\n' for n in range(100_000))
    shop = {
        'seeds/raw_orders.csv': ORDERS.splitlines(keepends=True)[0] + rows,
        'data/export.csv': 'a,b\n' + rows,
        'models/customers.sql': READABLE,
        'models/retired.sql': 'select 3 as n\n',
        'models/retired.yml': 'models:\n  - name: retired\n    config: {enabled: "{{ is_off() }}"}\n',
        'macros/off.sql': '{% macro is_off() %}false{% endmacro %}\n',
    }
    project = _shop(tmp_path / 'shop', shop, {'models/retired.sql': 'select 4 as n\n'})
    blobs = {git(project.root, 'rev-parse', f'main:{p}').strip().encode() for p in shop}
    read: list[bytes] = []
    stream = snapshot._stream

    def spied(command: list[str], wanted: list[bytes]) -> Any:
        read.extend(wanted)
        return stream(command, wanted)

    monkeypatch.setattr(snapshot, '_stream', spied)
    read_in = dbt.read_project(project.root)
    assert read_in is not None
    rendering = Rendering({})
    found = _disabled_at(
        read_in, project.root.resolve(), 'main', ['models/retired.sql'], None, {}, rendering, False
    )
    assert found == {'models/retired.sql'}
    seeds = {git(project.root, 'rev-parse', f'main:{p}').strip().encode() for p in shop if p.endswith('.csv')}
    assert read and blobs & set(read) and not seeds & set(read)
    assert project_files(read_in, list)['seeds/raw_orders.csv'] == 'id,customer_id,status,amount,order_date'


def _snaps(status: str) -> str:
    config = "{{ config(target_schema='snaps', unique_key='id', strategy='check', check_cols='all') }}"
    return (
        f"{{% snapshot paid %}}{config}\nselect id, amount from {{{{ ref('raw_orders') }}}}\n{{% endsnapshot %}}\n"
        f'{{% snapshot states %}}{config}\nselect id, {status} from {{{{ ref("raw_orders") }}}}\n'
        '{% endsnapshot %}\n'
    )


def test_each_snapshot_of_a_file_with_several_is_compared_on_its_own(tmp_path: Path) -> None:
    """A snapshot file may hold several ``{% snapshot %}`` blocks: each snapshot is its own block,
    compared on its own, so a change to one is read and the file is not one that cannot be read."""
    shop = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'snapshots/snaps.sql': _snaps('status'),
    }
    change = {'snapshots/snaps.sql': _snaps("status, status = 'paid' as is_paid")}
    result = _shop(tmp_path / 'shop', shop, change).review('main')
    assert result.unreadable == []
    assert result.diff is not None
    changed = {
        r.label.rsplit('.', 1)[-1]: r for r in result.diff.relations if r.path == 'snapshots/snaps.sql'
    }
    assert sorted(changed) == ['paid', 'states']
    assert not any(r.unread for r in changed.values())
    assert [(c.column, c.change) for c in changed['states'].columns] == [('is_paid', 'added')]
    assert changed['paid'].columns == []


def test_each_snapshot_of_a_file_not_read_is_named_in_its_file(tmp_path: Path) -> None:
    """A file of the project's snapshots that no snapshot was read from names each of its
    snapshots in it, so a file that holds several is not named twice alike: here a file the graph
    was built before."""
    shop = {'seeds/raw_orders.csv': ORDERS, 'models/customers.sql': READABLE}
    project = _shop(tmp_path / 'shop', shop, {'models/customers.sql': PAID_ONLY})
    (project.root / 'snapshots').mkdir()
    (project.root / 'snapshots' / 'snaps.sql').write_text(_snaps('status'))
    result = project.review('main')
    lines = [line for line in result.markdown().splitlines() if line.startswith('- **Not checked:**')]
    assert lines == [
        f'- **Not checked:** Konstruct could not read the new model `{name}` in `snapshots/snaps.sql` '
        '(no model or snapshot was read from it), so the numbers it computes were not checked.'
        for name in ('paid', 'states')
    ]


def test_a_changed_file_whose_name_git_quotes_is_reviewed(tmp_path: Path) -> None:
    """git quotes a path with a byte outside ASCII unless told not to: a changed model whose file
    is named so, committed or not yet tracked, is compared all the same."""
    from konstruct.analysis.diff import changed_files

    change = {'models/café.sql': READABLE.replace('group by', "where status = 'paid' group by")}
    project = _shop(tmp_path / 'shop', {'seeds/raw_orders.csv': ORDERS, 'models/café.sql': READABLE}, change)
    (project.root / 'models' / 'thé.sql').write_text('select 1 as id\n')
    assert changed_files(project.root, 'main', None) == {'models/café.sql': 'M', 'models/thé.sql': 'A'}
    result = project.review('main', head='HEAD')
    assert result.diff is not None and [r.path for r in result.diff.relations] == ['models/café.sql']
    assert not result.quiet


def test_a_changed_file_whose_name_is_not_utf8_is_left_out(tmp_path: Path) -> None:
    """A changed or untracked file named with bytes that are not UTF-8 is not one Konstruct can
    name: it is left out, as a commit's files are, and the rest of the change is still compared."""
    from konstruct.analysis.diff import changed_files

    change = {'models/orders.sql': READABLE.replace('group by', "where status = 'paid' group by")}
    project = _shop(
        tmp_path / 'shop', {'seeds/raw_orders.csv': ORDERS, 'models/orders.sql': READABLE}, change
    )
    # A name of bytes, as a file system that is not UTF-8 may hold.
    (project.root / os.fsdecode(b'caf\xe9.txt')).write_text('committed\n')
    git(project.root, 'add', '-A')
    commit(project.root, 'Add a note', 'Sam', '2026-02-02T10:00:00+00:00')
    (project.root / os.fsdecode(b'th\xe9.txt')).write_text('untracked\n')
    assert changed_files(project.root, 'main', None) == {'models/orders.sql': 'M'}
    result = project.review('main')
    assert result.diff is not None and [r.path for r in result.diff.relations] == ['models/orders.sql']


DEV_ONLY = (
    'select customer_id, sum(amount) as lifetime_value from {{ ref("raw_orders") }}\n'
    "{% if target.name == 'dev' %}where order_date >= date '2026-01-01'{% endif %}\n"
    'group by customer_id\n'
)


PROFILE = 'shop:\n  target: {target}\n  outputs:\n    {target}: {{type: duckdb, path: shop.duckdb}}\n'


@pytest.mark.parametrize(
    ('profile', 'environment', 'configured', 'read_as'),
    [
        ('prod', None, None, 'prod'),
        ('dev', None, None, 'dev'),
        (None, None, None, 'prod'),
        ('dev', 'prod', None, 'prod'),
        ('prod', 'dev', None, 'dev'),
        ('dev', 'dev', 'prod', 'prod'),
        ("\"{{ env_var('TARGET', 'dev') }}\"", None, None, 'prod'),
    ],
)
def test_a_model_is_read_as_the_target_konstruct_toml_dbt_target_or_the_profile_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    environment: str | None,
    configured: str | None,
    read_as: str,
) -> None:
    """A model is read as dbt compiles it: for the target ``[dbt] target`` in konstruct.toml
    names, else ``DBT_TARGET``, else the profile's ``target``; with none, as production builds the
    numbers the business reads (``prod``), not as a developer's ``dev`` target samples them. A
    target written as a template is not read. A change to a branch only a ``dev`` target takes
    changes a number only when the model is read as ``dev``."""
    monkeypatch.delenv('DBT_TARGET', raising=False)
    monkeypatch.delenv('DBT_PROFILES_DIR', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    if environment is not None:
        monkeypatch.setenv('DBT_TARGET', environment)
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': DEV_ONLY,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'profiles.yml': PROFILE.format(target=profile) if profile is not None else 'other:\n  target: dev\n',
    }
    if configured is not None:
        files['konstruct.toml'] = f'[dbt]\ntarget = "{configured}"\n'
    change = {'models/customers.sql': DEV_ONLY.replace('2026-01-01', '2026-02-01')}
    result = _shop(tmp_path / 'shop', files, change).review('main')
    names = [c.name for c in result.changes]
    assert names == (['lifetime value'] if read_as == 'dev' else []), [c.plain for c in result.changes]


UNRENDERED = (
    "select customer_id, {{ dbt_utils.generate_surrogate_key(['customer_id']) }} as customer_key,\n"
    "    sum(amount) as lifetime_value from {{ ref('raw_orders') }} group by customer_id\n"
)


def test_a_macro_that_cannot_be_rendered_reads_alike_at_both_sides(tmp_path: Path) -> None:
    """A package macro that is not installed renders the same placeholder at both commits, so a
    change elsewhere changes no number that reads it; on the seeds such a model is not built, and
    the reason says why."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': UNRENDERED,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    change = {'models/schema.yml': UNIQUE_CUSTOMER.replace('Customers.', 'One row per customer.')}
    project = _shop(tmp_path / 'shop', files, change)
    assert project.review('main').changes == []
    git(project.root, 'checkout', '-q', '-b', 'filtered')
    (project.root / 'models' / 'customers.sql').write_text(
        UNRENDERED.replace('group by', "where status = 'paid' group by")
    )
    commit(project.root, 'Count paid orders', 'Sam', '2026-02-02T10:00:00+00:00')
    project.build(run_dbt=False, warehouses=False)
    result = project.review_effect('change', seeds=True)
    assert [c.name for c in result.changes if c.fields == ['rows']]
    assert (
        'customers could not be built from the seeds at the base: its SQL calls a macro that Konstruct '
        'could not render (from a package that is not installed, or one that reads the warehouse)'
    ) in result.notes


UNREADABLE = (
    "select\n    customer_id,\n    sum(case when status = 'paid' then amount end) as lifetime_value,\n"
    "    cast( as text) as note,\n    count(id) as number_of_orders\nfrom {{ ref('raw_orders') }}\n"
    "where status <> 'refunded'\ngroup by customer_id\n"
)
READABLE = (
    'select\n    customer_id,\n    sum(amount) as lifetime_value,\n    count(id) as number_of_orders\n'
    "from {{ ref('raw_orders') }}\ngroup by customer_id\n"
)
PAID_ONLY = READABLE.replace('group by', "where status = 'paid' group by")


@pytest.mark.parametrize(
    ('change', 'changed'),
    [
        # A model moved to another folder and edited is read at both sides, and its numbers change.
        (
            {'models/customers.sql': None, 'models/marts/customers.sql': PAID_ONLY},
            ['lifetime value by customer (customers)', 'number of orders by customer (customers)'],
        ),
        ({'models/customers.sql': None, 'models/marts/customers.sql': READABLE}, []),
        ({'models/top.sql': None, 'models/best.sql': 'select 3 as n\n'}, []),
        ({'models/top.sql': None}, []),
    ],
)
def test_a_model_of_the_project_moved_renamed_or_deleted_is_not_named_as_not_read(
    tmp_path: Path, change: dict[str, str | None], changed: list[str]
) -> None:
    """A model of the project the change moves, renames or deletes was read at the base, as the
    rest of the project was: its old file is no file nothing was read from, and the numbers of the
    model are compared."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/top.sql': 'select 3 as n\n',
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert result.unreadable == []
    assert sorted({c.name for c in result.changes}) == changed, [c.plain for c in result.changes]
    assert result.quiet is (changed == [])


def test_a_changed_model_that_cannot_be_read_is_named_first_and_loses_no_columns(tmp_path: Path) -> None:
    """A model the change alters and Konstruct cannot read is said first, with the reason, and is
    never an all clear: its columns are unknown, not removed, so nothing breaks."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    project = _shop(tmp_path / 'shop', files, {'models/customers.sql': UNREADABLE})
    result = project.review('main')
    assert not result.quiet and result.breaking == []
    assert result.diff is not None and result.diff.counts()['removed'] == 0
    (unread,) = result.unreadable
    assert unread['path'] == 'models/customers.sql' and unread['relation'] == 'customers'
    assert (
        unread['side'] == 'head'
        and unread['reason']
        == 'could not parse the SQL at line 4, column 18 (dialect duckdb): CAST is missing a required part'
    )
    text = result.markdown()
    assert text.startswith(
        '### Konstruct: 1 changed model could not be read, so its numbers were not checked\n\n'
        '- **Not checked:** Konstruct could not read `models/customers.sql` at the head (could not parse the '
        'SQL at line 4, column 18 (dialect duckdb): CAST is missing a required part), so its numbers were not checked.\n'
    ), text
    assert 'no business number changes meaning' not in text.lower()
    assert 'dbt build --select customers' in text
    assert result.summary() == 'No business number changes meaning; 1 changed model could not be read.'
    assert result.to_dict()['unreadable'] == result.unreadable


def test_a_changed_model_that_reads_a_star_it_cannot_expand_is_still_compared(tmp_path: Path) -> None:
    """A source with no columns known makes ``select *`` over it unexpandable, but the query parses:
    its named columns are compared, and the model is not said to be unread."""
    sources = 'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n'
    sql = "select *, amount * 2 as doubled_amount from {{ source('raw', 'orders') }}\n"
    files = {'models/sources.yml': sources, 'models/orders.sql': sql}
    result = _shop(tmp_path / 'shop', files, {'models/orders.sql': sql.replace('* 2', '* 3')}).review('main')
    assert result.unreadable == []
    assert result.diff is not None and [
        (c.column, c.change) for r in result.diff.relations for c in r.columns
    ] == [('doubled_amount', 'changed')]


# Rollups and flags are numbers too, whatever their grain.


@pytest.mark.parametrize(
    ('model', 'sql', 'tests', 'edit', 'columns', 'fields'),
    [
        (  # revenue by status, status unique-tested
            'revenue_by_status',
            "select status, sum(amount) as total_revenue from {{ ref('raw_orders') }} group by status\n",
            'status',
            ('group by status', "where status <> 'refunded' group by status"),
            ['revenue_by_status.total_revenue'],
            ['rows'],
        ),
        (  # a daily rollup, its day unique and not null
            'daily_revenue',
            "select cast(order_date as date) as order_date, sum(amount) as revenue from {{ ref('raw_orders') }}"
            ' group by 1\n',
            'order_date',
            ('sum(amount)', 'sum(amount * 2)'),
            ['daily_revenue.revenue'],
            ['formula'],
        ),
        (  # a rollup with no test at all
            'daily',
            "select cast(id as int) as day_id, sum(amount) as revenue from {{ ref('raw_orders') }} group by 1\n",
            None,
            ('sum(amount)', 'sum(amount * 2)'),
            ['daily.revenue'],
            ['formula'],
        ),
        (  # keyed by customer with no test
            'customers',
            READABLE,
            None,
            ('group by', "where status <> 'refunded'\ngroup by"),
            ['customers.lifetime_value', 'customers.number_of_orders'],
            ['rows'],
        ),
        (  # a monthly rate of two aggregates
            'monthly',
            "select date_trunc('month', cast(order_date as date)) as month,\n"
            "    sum(case when status = 'paid' then 1 else 0 end) * 1.0 / count(*) as paid_rate\n"
            "from {{ ref('raw_orders') }} group by 1\n",
            None,
            ("status = 'paid'", "status in ('paid', 'pending')"),
            ['monthly.paid_rate'],
            ['formula'],
        ),
        (  # a flag by its name, whatever SQL decides it
            'order_marks',
            "select id as order_id, coalesce(customer_id > 1, false) as is_repeat from {{ ref('raw_orders') }}\n",
            None,
            ('customer_id > 1', 'customer_id > 2'),
            ['order_marks.is_repeat'],
            ['formula'],
        ),
        (  # a 0/1 flag, one value per order
            'order_flags',
            "select id as order_id, case when status = 'refunded' then 1 else 0 end as is_refunded\n"
            "from {{ ref('raw_orders') }}\n",
            None,
            ("status = 'refunded'", "status in ('refunded', 'pending')"),
            ['order_flags.is_refunded'],
            ['formula'],
        ),
    ],
)
def test_a_change_to_a_rollup_or_flag_is_a_change_of_meaning(
    tmp_path: Path,
    model: str,
    sql: str,
    tests: str | None,
    edit: tuple[str, str],
    columns: list[str],
    fields: list[str],
) -> None:
    files = {'seeds/raw_orders.csv': ORDERS, f'models/{model}.sql': sql}
    if tests:
        files['models/schema.yml'] = (
            f'version: 2\nmodels:\n  - name: {model}\n    columns:\n      - name: {tests}\n'
            '        data_tests: [unique, not_null]\n'
        )
    project = _shop(tmp_path / 'shop', files, {f'models/{model}.sql': sql.replace(*edit)})
    result = project.review('main')
    assert sorted(c for change in result.changes for c in change.columns) == columns, [
        (c.name, c.columns) for c in result.changes
    ]
    assert all(c.fields == fields and c.proposed for c in result.changes)
    assert all(c.files == [f'models/{model}.sql'] for c in result.changes)


def test_a_renamed_measure_is_one_number_renamed(tmp_path: Path) -> None:
    """A measure renamed in its model, with a filter added, is the same number renamed and changed,
    not one number gone and another new."""
    sql = "select status, sum(amount) as net_revenue from {{ ref('raw_orders') }} group by status\n"
    renamed = (
        "select status, sum(amount) as net_revenue_settled from {{ ref('raw_orders') }}\n"
        "where status = 'paid' group by status\n"
    )
    files = {'seeds/raw_orders.csv': ORDERS, 'models/revenue.sql': sql}
    result = _shop(tmp_path / 'shop', files, {'models/revenue.sql': renamed}).review('main')
    (change,) = result.changes
    assert (change.status, change.renamed_from, change.columns) == (
        'renamed',
        'net revenue by status (revenue)',
        ['revenue.net_revenue_settled'],
    )
    assert 'rows' in change.fields


def test_a_comment_or_a_description_changes_no_number(tmp_path: Path) -> None:
    """A comment moved inside a condition, and a proposed measure renamed with its description
    reworded, leave every number's meaning as it was."""
    sql = (
        "select status, sum(amount) as net_revenue from {{ ref('raw_orders') }}\n"
        "where status <> 'refunded' /* refunds are netted elsewhere */\ngroup by status\n"
    )
    schema = (
        'version: 2\nmodels:\n  - name: revenue\n    columns:\n      - name: {}\n        description: {}\n'
    )
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/revenue.sql': sql,
        'models/schema.yml': schema.format('net_revenue', 'Revenue.'),
    }
    change = {
        'models/revenue.sql': sql.replace('net_revenue', 'net_sales').replace(
            '/* refunds are netted elsewhere */', '/* refunds are\n   netted elsewhere */'
        ),
        'models/schema.yml': schema.format('net_sales', 'Sales net of nothing.'),
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert result.changes == [], [(c.name, c.fields) for c in result.changes]


def test_a_window_added_to_a_query_leaves_its_other_conditions_as_they_were(tmp_path: Path) -> None:
    """A QUALIFY added to a query makes its other clauses run before a window: the review names the
    QUALIFY as the change of rows, not the clauses that keep the rows they kept."""
    dedup = "select distinct customer_id, amount from {{ ref('raw_orders') }} where status <> 'refunded'\n"
    total = "select customer_id, sum(amount) as total_amount from {{ ref('dedup') }} group by customer_id\n"
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/dedup.sql': dedup,
        'models/customers.sql': total,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    change = {
        'models/dedup.sql': dedup
        + 'qualify row_number() over (partition by customer_id order by amount) = 1\n'
    }
    (found,) = _shop(tmp_path / 'shop', files, change).review('main').changes
    assert found.rows_removed == [] and [r.partition(':')[0] for r in found.rows_added] == ['QUALIFY']


FILTERED_JOIN = (
    "with orders as (select * from {{{{ ref('raw_orders') }}}} where latest = 1),\n"
    "customers as (select * from {{{{ ref('raw_customers') }}}}),\n"
    'joined as (select c.region, o.amount, c.id as customer_id from {})\n'
    'select region, sum(amount) as total, count(customer_id) as n from joined group by region\n'
)


def test_a_right_join_made_full_is_said_as_the_left_join_of_its_sides_the_other_way_round(
    tmp_path: Path,
) -> None:
    """``orders RIGHT JOIN customers`` is ``customers LEFT JOIN orders``: made a FULL JOIN, the
    review names the relation whose unmatched rows the join kept no row for before, as it does for
    the LEFT JOIN. The filter of the CTE it joined was a condition on the rows of the RIGHT JOIN's
    own, so the review said orders' filter was both dropped and added."""
    full = 'orders o full join customers c on o.customer_id = c.id'
    found = {}
    for side, before in (
        ('right', 'orders o right join customers c on o.customer_id = c.id'),
        ('left', 'customers c left join orders o on o.customer_id = c.id'),
    ):
        files = {
            'seeds/raw_customers.csv': CUSTOMERS,
            'seeds/raw_orders.csv': CUSTOMER_ORDERS,
            'models/fct.sql': FILTERED_JOIN.format(before),
        }
        project = _shop(tmp_path / side, files, {'models/fct.sql': FILTERED_JOIN.format(full)})
        found[side] = {
            c.name: (c.headline, c.plain, c.rows_removed, c.rows_added)
            for c in project.review('main').changes
        }
    assert found['right'] == found['left']
    headline, plain, removed, added = found['right']['total by region (fct)']
    assert headline == 'now keeps only orders whose latest is 1'
    assert 'LEFT JOIN: main.raw_orders' in removed and 'FULL JOIN: main.raw_customers' in added
    assert any(p.startswith('now: main.raw_customers is on the side of a full join') for p in plain)


# Rewrites that keep the value, and new columns, are not formula changes.


@pytest.mark.parametrize(
    ('before', 'after'),
    [
        ('sum(cast(amount / 100 as decimal(18, 2)))', 'sum(cast(amount * 0.01 as decimal(18, 2)))'),
        ('sum(amount * 2)', 'sum(2 * amount)'),
        ('sum(amount) / 2', 'sum(amount * 0.5)'),
    ],
)
def test_a_rewrite_that_keeps_the_value_changes_no_number(tmp_path: Path, before: str, after: str) -> None:
    """Two formulas that compute the same thing (konstruct.analysis.identity) are the same number."""
    orders = 'id,customer_id,amount,fee\n1,1,10,1\n2,1,20,2\n3,2,30,3\n'
    sql = "select customer_id, {} as lifetime_value from {{{{ ref('raw_orders') }}}} group by customer_id\n"
    files = {
        'seeds/raw_orders.csv': orders,
        'models/customers.sql': sql.format(before),
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    project = _shop(tmp_path / 'shop', files, {'models/customers.sql': sql.format(after)})
    result = project.review('main')
    assert result.changes == [], [(c.name, c.formula_before, c.formula_after) for c in result.changes]


def test_a_new_column_is_not_a_changed_formula(tmp_path: Path) -> None:
    """A column added that passes a source column on is a new number, not a new formula for one."""
    staging = "select id as order_id, customer_id, amount from {{ ref('raw_orders') }}\n"
    files = {'seeds/raw_orders.csv': ORDERS, 'models/stg_orders.sql': staging}
    change = {
        'models/stg_orders.sql': staging.replace('amount from', 'amount, amount as expected_amount from')
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert result.changes == [], [(c.name, c.fields) for c in result.changes]


def test_a_formula_that_reads_alike_once_tables_have_their_names_is_unchanged() -> None:
    """Two readings of one table (``"orders#1/1"`` and ``"orders#1/2"``) are one table to the people
    who read the number: a formula that differs only in which reading it names has not changed."""
    from konstruct.analysis.review import _meaning
    from konstruct.core.graph import Graph
    from konstruct.semantics.world_facts import WorldChange

    was = {'proposed': True, 'formula': 'SUM("orders#1/1".amount)', 'rows': [], 'columns': ['c.total']}
    now = {**was, 'formula': 'SUM("orders#1/2".amount)'}
    change = WorldChange(
        'metric', 'total', 'changed', was, now, {'formula': (was['formula'], now['formula'])}
    )
    assert _meaning(Graph(), change, {}, None) is None
    moved = {**now, 'formula': 'SUM("orders#1/2".amount * 2)'}
    change = WorldChange(
        'metric', 'total', 'changed', was, moved, {'formula': (was['formula'], moved['formula'])}
    )
    found = _meaning(Graph(), change, {}, None)
    assert found is not None and found.fields == ['formula']


def test_what_can_change_a_number_without_being_on_its_way() -> None:
    """A macro, the project's configuration and a source's YAML reach models without being their
    files; a model's own file, a singular test, an analysis and documentation do not."""
    from konstruct.analysis.diff import Diff, YamlChange
    from konstruct.analysis.review import _indirect

    def diff(*paths: str, yaml: list[YamlChange] | None = None) -> Diff:
        return Diff(base='main', head='HEAD', files={}, paths=list(paths), yaml=yaml or [])

    own = {'models/orders.sql'}
    assert not _indirect(diff('models/orders.sql', 'tests/assert_x.sql', 'analyses/a.sql', 'README.md'), own)
    assert not _indirect(
        diff('models/schema.yml', yaml=[YamlChange('models/schema.yml', tests_added=['t'])]), own
    )
    assert _indirect(diff('macros/cents.sql'), own)
    assert _indirect(diff('dbt_project.yml'), own)
    assert _indirect(
        diff('models/sources.yml', yaml=[YamlChange('models/sources.yml', sources_added=['raw.x'])]), own
    )


def test_a_number_whose_columns_are_not_in_the_graph_is_kept() -> None:
    """A number Konstruct cannot trace to a column of the graph, as a semantic-layer metric over a
    model it reads under another name, has no known way: nothing says the change misses it."""
    from konstruct.analysis.review import _measure
    from konstruct.core.graph import Graph

    found = MeaningChange('m', 'changed', fields=['rows'], columns=['nowhere.value'])
    _measure(Graph(), found, {})
    assert not found.traced and found.files == []


# The limits of the seed data, and the comparison of what it gives.

_SLOW = 'select r.range from range(5) o, range(4000000000) r where r.range < 0 or r.range = 0'


def _slow_context() -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        renderers={},
        model_sql=lambda model, text: (text, 'main', 'main'),
        graph=SimpleNamespace(meta={'dialect': 'duckdb'}),
    )


def test_a_model_stopped_by_the_time_limit_stops_its_side() -> None:
    """The interrupt of the time limit is not one model's failure: it stops the side, so the
    models after it do not run unlimited."""
    import threading
    from types import SimpleNamespace

    from konstruct.analysis.seeds import _model

    con = duckdb.connect()
    con.execute('SET threads = 2')
    model = SimpleNamespace(id='model.p.slow', relation='memory.main.slow')
    timer = threading.Timer(0.5, con.interrupt)
    timer.start()
    try:
        with pytest.raises(duckdb.InterruptException):
            _model(con, _slow_context(), model, _SLOW, 'memory')  # type: ignore[arg-type]
    finally:
        timer.cancel()
        con.close()


def test_the_time_limit_holds_for_the_whole_side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from types import SimpleNamespace

    from konstruct.analysis import seeds
    from konstruct.analysis.seeds import SeedData, _build

    monkeypatch.setattr(seeds, 'SECONDS', 0.5)
    models = [SimpleNamespace(id=f'model.p.m{i}', relation=f'shop.main.m{i}') for i in range(4)]
    context = _slow_context()
    context.graph.label = lambda node: node.id  # type: ignore[attr-defined]
    result = SeedData(tmp_path / 'base.duckdb', tmp_path / 'head.duckdb', 'shop')
    started = time.monotonic()
    built = _build(result, 'base', context, [], models, lambda node, side: _SLOW)  # type: ignore[arg-type]
    assert time.monotonic() - started < 3 and built == set()
    assert result.notes == ['building the seed data at the base was stopped after 0 s']


def test_the_seed_data_reads_at_most_its_rows(tmp_path: Path) -> None:
    from konstruct.analysis.seeds import SeedData

    con = duckdb.connect(str(tmp_path / 'base.duckdb'))
    con.execute('create table t as select range as x from range(10)')
    con.close()
    data = SeedData(tmp_path / 'base.duckdb', tmp_path / 'head.duckdb', 'base', max_rows=3)
    data.built = {'base': {'base.main.t'}}
    names, rows = data.read('base', 'base.main.t')
    assert names == ['x'] and rows == [(0,), (1,), (2,)] and data.sampled == {'base.main.t'}


def test_a_double_and_a_decimal_of_one_value_are_the_same_number() -> None:
    from decimal import Decimal

    change = Change(commit=None, path='m.sql', kind='formula', status='changed', column='m.amount')  # type: ignore[arg-type]
    before = (['id', 'amount'], [(1, 44.1), (2, 0.1 + 0.2), (3, 10.0)])
    after = (['id', 'amount'], [(1, Decimal('44.10')), (2, Decimal('0.30')), (3, Decimal('10.01'))])
    effect = compare(change, before, after, ['id'], False)
    (column,) = effect.columns
    assert (column.matched, column.changed) == (3, 1)
    assert effect.example == {'key': {'id': 3}, 'column': 'amount', 'before': 10, 'after': 10.01}
    unkeyed = compare(change, (['amount'], [(44.1,)]), (['amount'], [(Decimal('44.1'),)]), [], False)
    assert (unkeyed.columns[0].only_before, unkeyed.columns[0].only_after) == (0, 0)


def _doubling(levels: int, first: str) -> dict[str, str]:
    """Models that each read the one before twice, so the composed formula doubles at each."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'models/m0.sql': "select customer_id, amount as a from {{ ref('raw_orders') }}\n",
        'models/m1.sql': f"select customer_id, {first} as a from {{{{ ref('m0') }}}}\n",
    }
    for i in range(2, levels + 1):
        files[f'models/m{i}.sql'] = f"select customer_id, a + a * 2 as a from {{{{ ref('m{i - 1}') }}}}\n"
    files['models/customers.sql'] = (
        f"select customer_id, sum(a) as lifetime_value from {{{{ ref('m{levels}') }}}} group by customer_id\n"
    )
    return files


def test_a_change_past_where_a_formula_is_composed_is_still_a_change(tmp_path: Path) -> None:
    """A formula too long to compose in full is cut, so a change below the cut reads alike in the
    text: the digest of the whole way to source still tells it, and the review says the change is
    upstream of what it shows, never that no number changes."""
    from konstruct.analysis.review import UPSTREAM

    files = _doubling(8, 'a + a * 2')
    project = _shop(tmp_path / 'shop', files, {'models/m1.sql': files['models/m1.sql'].replace('* 2', '* 3')})
    result = project.review('main')
    (change,) = [c for c in result.changes if c.name.startswith('lifetime value')]
    assert change.fields == ['formula'] and change.plain[0] == UPSTREAM
    assert change.headline == 'has a new formula upstream of what is shown'
    assert not result.quiet and 'm1.sql' in ' '.join(change.files)


SOURCES = 'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n'
UNTRACEABLE = (
    "with s as (select * from {{ source('raw', 'orders') }})\n"
    'select customer_id, amount + 1 as y, sum(amount) over (partition by customer_id) as lifetime_value\n'
    'from s where y > 1\n'
)


def test_a_changed_model_whose_columns_cannot_be_traced_is_named_and_never_quiet(tmp_path: Path) -> None:
    """A model whose column lineage fails at both sides (here, a name that is an alias or a column
    of a relation with unknown columns) is a changed model not checked: never the quiet line, and
    its columns are not read as removed."""
    files = {'models/sources.yml': SOURCES, 'models/customers.sql': UNTRACEABLE}
    change = {'models/customers.sql': UNTRACEABLE.replace('y > 1', 'y > 100')}
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert not result.quiet and result.breaking == []
    (unread,) = result.unreadable
    assert unread['relation'] == 'customers' and unread['side'] == 'base and head'
    assert unread['reason'].startswith('column lineage failed')
    assert result.diff is not None and result.diff.counts()['removed'] == 0
    text = result.markdown()
    assert text.startswith('### Konstruct: 1 changed model could not be read'), text
    assert 'no business number changes meaning' not in text.lower()


def test_a_model_something_reads_that_cannot_be_read_at_the_head_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreadable head is not an unchanged one: ``diff --fail-on-breaking`` and the gate fail on
    it, as whether it removes a column something reads is not known."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'models/top.sql': "select customer_id, lifetime_value from {{ ref('customers') }}\n",
    }
    project = _shop(tmp_path / 'shop', files, {'models/customers.sql': UNREADABLE})
    root = str(project.root)
    assert main(['--no-color', '-q', '-C', root, 'diff', '--base', 'main']) == 0
    assert main(['--no-color', '-q', '-C', root, 'diff', '--base', 'main', '--fail-on-breaking']) == 1
    assert 'could not read models/customers.sql at the head' in capsys.readouterr().err
    gate = project.gate('main', update=False)
    assert any(
        f.rule == 'breaking' and 'customers could not be read at the head' in f.message for f in gate.findings
    ), [f.message for f in gate.findings]


def test_a_model_unread_at_both_sides_fails_no_check_of_breaking_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A model Konstruct could read at neither side is not one the change made unreadable: a
    comment added to it fails neither ``diff --fail-on-breaking`` nor the gate (as before unread
    models were told apart), which say it was not read at either side. A new model that cannot
    be read is still a failure, as nothing was read before it."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': UNREADABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'models/top.sql': "select customer_id, lifetime_value from {{ ref('customers') }}\n",
    }
    project = _shop(tmp_path / 'shop', files, {'models/customers.sql': '-- a note\n' + UNREADABLE})
    root = str(project.root)
    assert main(['--no-color', '-q', '-C', root, 'diff', '--base', 'main', '--fail-on-breaking']) == 0
    err = capsys.readouterr().err
    assert 'could not read models/customers.sql at the base or the head' in err, err
    assert project.diff('main').unread_at_head == []
    gate = project.gate('main', update=False)
    assert not [f for f in gate.findings if f.rule == 'breaking'], [f.message for f in gate.findings]

    added = {
        'models/new.sql': UNREADABLE,
        'models/top.sql': "select customer_id, lifetime_value from {{ ref('new') }}\n",
    }
    fresh = _shop(tmp_path / 'fresh', {**files, 'models/customers.sql': READABLE}, added)
    assert (
        main(['--no-color', '-q', '-C', str(fresh.root), 'diff', '--base', 'main', '--fail-on-breaking']) == 1
    )
    (finding,) = [f for f in fresh.gate('main', update=False).findings if f.rule == 'breaking']
    assert 'new could not be read at the head' in finding.message
    assert 'Keep the column' not in finding.fix, finding.fix


def test_a_model_nothing_reads_that_cannot_be_read_at_the_head_breaks_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``diff --fail-on-breaking`` fails only on breaking changes, and on a model it cannot read
    at the head only when something reads it, as the gate does: a leaf model nothing reads cannot
    break anything downstream (unread.py)."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    project = _shop(tmp_path / 'shop', files, {'models/customers.sql': UNREADABLE})
    root = str(project.root)
    kept = tmp_path / 'diff.json'
    assert (
        main(
            [
                '--no-color',
                '-q',
                '-C',
                root,
                'diff',
                '--base',
                'main',
                '--fail-on-breaking',
                '--json-file',
                str(kept),
            ]
        )
        == 0
    )
    assert 'could not read' not in capsys.readouterr().err
    (relation,) = json.loads(kept.read_text())['relations']
    assert 'head' in relation['unread'] and relation['read'] is False


# Phantom changes: a change that leaves a number's rows and formula alone changes no number.

SHOP_SOURCES = (
    'version: 2\nsources:\n  - name: raw\n    tables:\n'
    '      - name: orders\n        columns: [{name: order_id}, {name: customer_id}, {name: status},'
    ' {name: amount}, {name: order_date}]\n'
    '      - name: refunds\n        columns: [{name: id}, {name: customer_id}, {name: amount}]\n'
    '      - name: customers\n        columns: [{name: customer_id}, {name: name}]\n'
    'models:\n  - name: stg_orders\n    columns:\n      - name: order_id\n        data_tests: [unique]\n'
)
MART = (
    "with orders as (select * from {{ source('raw', 'orders') }}),\n"
    'metrics as (select customer_id, count(*) as total_orders, sum(amount) as lifetime_value\n'
    '    from orders group by customer_id)\n'
    'select c.customer_id, c.name, coalesce(m.total_orders, 0) as total_orders, m.lifetime_value\n'
    "from {{ source('raw', 'customers') }} c left join metrics m on c.customer_id = m.customer_id\n"
)
SECOND_READING = (
    MART.replace(
        '    from orders group by customer_id)\n',
        '    from orders group by customer_id),\n'
        "firsts as (select customer_id, min(order_id) as first_order_id from orders where status = 'completed'\n"
        '    group by customer_id)\n',
    )
    .replace('m.lifetime_value\n', 'm.lifetime_value, f.first_order_id\n')
    .replace(
        'c.customer_id = m.customer_id\n',
        'c.customer_id = m.customer_id\nleft join firsts f on c.customer_id = f.customer_id\n',
    )
)
STG_ORDERS = "select order_id, customer_id, order_date, amount from {{ source('raw', 'orders') }}\n"


@pytest.mark.parametrize(
    'change',
    [
        pytest.param({'models/mart_customers.sql': SECOND_READING}, id='a second reading joined on its key'),
        pytest.param(
            {
                'models/stg_orders.sql': "{{ config(materialized='incremental', unique_key='order_id') }}\n"
                + STG_ORDERS
                + '{% if is_incremental() %}where order_date >= (select max(order_date) from {{ this }}){% endif %}\n'
            },
            id='materialised incrementally',
        ),
        pytest.param(
            {
                'models/stg_refunds.sql': "select id as order_id, customer_id, -amount as amount from {{ source('raw', 'refunds') }}\n",
                'models/fct_orders.sql': "select order_id, customer_id, amount from {{ ref('stg_orders') }}\nunion all\n"
                "select order_id, customer_id, amount from {{ ref('stg_refunds') }}\n",
                'models/fct_schema.yml': 'version: 2\nmodels:\n  - name: fct_orders\n    columns:\n'
                '      - name: order_id\n        data_tests: [unique]\n',
            },
            id='a new model that holds the same numbers',
        ),
        pytest.param(
            {
                'models/dim_customers.sql': "select customer_id, name from {{ source('raw', 'customers') }}\n",
                'models/dim_schema.yml': 'version: 2\nmodels:\n  - name: dim_customers\n    columns:\n'
                '      - name: customer_id\n        data_tests: [unique]\n',
                'models/stg_orders.sql': 'select o.order_id, o.customer_id, o.order_date, o.amount, d.name\n'
                "from {{ source('raw', 'orders') }} o left join {{ ref('dim_customers') }} d\n"
                '    on o.customer_id = d.customer_id\n',
            },
            id='a left join to a dimension unique on its key',
        ),
    ],
)
def test_a_change_that_leaves_the_rows_alone_changes_no_number(
    tmp_path: Path, change: dict[str, str]
) -> None:
    files = {
        'models/schema.yml': SHOP_SOURCES,
        'models/mart_customers.sql': MART,
        'models/stg_orders.sql': STG_ORDERS,
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert [c for c in result.changes if c.counted] == [], [(c.name, c.plain) for c in result.changes]
    assert 'MATERIALIZED' not in result.markdown()


def test_a_left_join_that_can_repeat_rows_still_changes_them(tmp_path: Path) -> None:
    """A left join to a relation not known to be unique on its key may repeat rows: it stays."""
    files = {
        'models/schema.yml': SHOP_SOURCES,
        'models/mart_customers.sql': MART,
        'models/stg_orders.sql': STG_ORDERS,
    }
    change = {
        'models/stg_orders.sql': 'select o.order_id, o.customer_id, o.order_date, o.amount, r.amount as refund\n'
        "from {{ source('raw', 'orders') }} o left join {{ source('raw', 'refunds') }} r\n"
        '    on o.customer_id = r.customer_id\n'
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert any('rows' in c.fields for c in result.changes), [(c.name, c.plain) for c in result.changes]


DIM_CUSTOMERS = {
    'models/dim_customers.sql': "select customer_id, name from {{ source('raw', 'customers') }}\n",
    'models/stg_orders.sql': 'select o.order_id, o.customer_id, o.order_date, o.amount, d.name\n'
    "from {{ source('raw', 'orders') }} o left join {{ ref('dim_customers') }} d\n"
    '    on o.customer_id = d.customer_id\n',
}


@pytest.mark.parametrize(
    ('test', 'counted'),
    [
        pytest.param('{unique: {config: {enabled: false}}}', True, id='disabled in its config'),
        pytest.param('{unique: {enabled: false}}', True, id='disabled by its own key'),
        pytest.param('{unique: {arguments: {enabled: false}}}', True, id='disabled under its arguments'),
        pytest.param("{unique: {config: {enabled: 'False'}}}", True, id='disabled as text'),
        pytest.param('{unique: {enabled: false, config: {enabled: true}}}', False, id='its config wins'),
        pytest.param('{unique: {config: {enabled: null}}}', False, id='a null enabled'),
        pytest.param(
            '{unique: {enabled: false, config: {severity: error}}}', False, id='a config without enabled'
        ),
    ],
)
def test_a_disabled_unique_test_says_nothing_of_the_joined_rows(
    tmp_path: Path, test: str, counted: bool
) -> None:
    """dbt neither runs nor lists a test its ``enabled`` config turns off, given in its ``config``,
    beside its arguments or under them: it shows no key unique, so a left join to it may repeat
    rows. A false ``enabled`` beside the arguments gives way to the test's ``config`` whenever it
    has one, as in dbt 1.12, which keeps the test when that config does not give ``enabled``."""
    files = {
        'models/schema.yml': SHOP_SOURCES,
        'models/mart_customers.sql': MART,
        'models/stg_orders.sql': STG_ORDERS,
    }
    change = {
        **DIM_CUSTOMERS,
        'models/dim_schema.yml': 'version: 2\nmodels:\n  - name: dim_customers\n    columns:\n'
        f'      - name: customer_id\n        data_tests: [{test}]\n',
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert any('rows' in c.fields for c in result.changes if c.counted) is counted, [
        (c.name, c.plain) for c in result.changes
    ]


def test_a_cast_that_keeps_the_value_keeps_the_number_and_a_null_only_difference_is_said() -> None:
    """A cast to a double, to a decimal of two places or more, or to text of no set length gives
    back the value it casts (#47 and #65 of the second study: ``CAST(id AS VARCHAR)`` counted, a
    price as ``DECIMAL(19, 4)``); a cast to a whole number, to a decimal of no places or of the
    dialect's own scale, or a rounding can change it."""
    from konstruct.analysis.review import WITHOUT_NULLS, _kept, _verdict

    def kept(before: str, after: str, dialect: str = 'duckdb') -> bool:
        return _kept('formula', {'formula': before}, {'formula': after}, dialect, True)

    assert kept('SUM(orders.amount)', 'SUM(CAST(orders.amount AS DOUBLE))')
    assert kept('products.price', 'CAST(products.price AS DOUBLE)')
    # A decimal cast rounds to its places whenever the source has more, which Konstruct cannot
    # tell from the SQL (0.1234 becomes 0.12), and text orders and compares other than a number.
    assert not kept('SUM(orders.amount)', 'SUM(CAST(orders.amount AS DECIMAL(18, 2)))')
    assert not kept('AVG(orders.rate)', 'AVG(CAST(orders.rate AS DECIMAL(38, 2)))')
    assert not kept('MAX(orders.version)', 'MAX(CAST(orders.version AS VARCHAR))')
    assert not kept('orders.version > 2', 'CAST(orders.version AS VARCHAR) > 2')
    assert not kept('COUNT(DISTINCT orders.id)', 'COUNT(DISTINCT CAST(orders.id AS VARCHAR))')
    # A cast a division reads decides whether it divides whole numbers; a FLOAT or REAL is four
    # bytes in PostgreSQL and DuckDB, and a decimal of few digits overflows or rounds.
    assert not kept(
        'CAST(SUM(orders.amount) AS DOUBLE) / COUNT(orders.id)', 'SUM(orders.amount) / COUNT(orders.id)'
    )
    assert not kept('SUM(orders.amount) / 2', 'SUM(CAST(orders.amount AS DOUBLE)) / 2')
    assert not kept('SUM(orders.amount)', 'CAST(SUM(orders.amount) AS REAL)')
    assert not kept('products.price', 'CAST(CAST(products.price AS FLOAT) AS DOUBLE)')
    assert not kept('SUM(orders.amount)', 'SUM(CAST(orders.amount AS DECIMAL(4, 2)))')
    assert kept('COUNT(orders.id)', 'COUNT(CAST(CAST(orders.id AS VARCHAR) AS VARCHAR))')
    assert not kept('COUNT(orders.id)', 'COUNT(CAST(orders.id AS VARCHAR(2)))', 'postgres')
    assert not kept('SUM(orders.amount)', 'SUM(CAST(orders.amount AS DECIMAL(20, 0)))')
    assert not kept('SUM(orders.amount)', 'SUM(CAST(orders.amount AS DECIMAL))', 'snowflake')
    assert not kept('SUM(orders.amount)', 'SUM(CAST(orders.amount AS INT))')
    assert not kept('orders.amount / 100', 'ROUND(orders.amount / 100, 2)')
    verdict = _verdict(
        'COUNT(*) FILTER(WHERE orders.paid)', 'SUM(CASE WHEN orders.paid THEN 1 ELSE 0 END)', 'duckdb'
    )
    assert verdict is not None and not verdict.equal and verdict.equal_without_nulls
    assert 'equal on every input' in WITHOUT_NULLS


@pytest.mark.parametrize(
    'schema', ["{{ env_var('RAW_SCHEMA', 'raw') }}", '{{ target.schema }}', "{{ var('raw_schema', 'raw') }}"]
)
def test_a_sources_schema_written_as_jinja_is_rendered(tmp_path: Path, schema: str) -> None:
    """A source's schema written as a template is rendered by the sandbox with its defaults, so
    the filter changed on the model reading it is found, and no template text is printed."""
    sources = SOURCES.replace('  - name: raw\n', f'  - name: raw\n    schema: "{schema}"\n')
    model = "select order_id, amount from {{ source('raw', 'orders') }} where status = 'completed'\n"
    tested = 'version: 2\nmodels:\n  - name: fct_orders\n    columns:\n      - name: order_id\n        data_tests: [unique]\n'
    files = {'models/sources.yml': sources, 'models/fct_orders.sql': model, 'models/schema.yml': tested}
    change = {'models/fct_orders.sql': model.replace("= 'completed'", "in ('completed', 'shipped')")}
    result = _shop(tmp_path / 'shop', files, change).review('main')
    text = result.markdown()
    assert '{{' not in text and 'env_var' not in text, text
    assert [c.name for c in result.changes if 'rows' in c.fields], text
    relation = result.diff.relations[0] if result.diff is not None else None
    assert relation is not None and relation.conditions_added, text
    assert all('.raw.orders.' in c or '.main.orders.' in c for c in relation.conditions_added)


ROOMS = (
    'select property_code, stay_date, max(total_rooms) as total_rooms, sum(ooo_rooms) as ooo_rooms,\n'
    '    max(stay_date) as last_stay_date, min(room_type) as first_room_type\n'
    "from {{ source('raw', 'availability') }} group by property_code, stay_date\n"
)


def test_a_maximum_that_becomes_a_sum_is_a_change_of_a_business_number(tmp_path: Path) -> None:
    """A rollup's maximum of a measure is a business number (rooms per property and day); the
    latest date or a first name of a group is not."""
    sources = SOURCES.replace('      - name: orders\n', '      - name: availability\n')
    files = {'models/sources.yml': sources, 'models/rooms.sql': ROOMS}
    change = {'models/rooms.sql': ROOMS.replace('max(total_rooms)', 'sum(total_rooms)')}
    result = _shop(tmp_path / 'shop', files, change).review('main')
    (found,) = [c for c in result.changes if c.counted]
    assert found.name.startswith('total rooms') and found.fields == ['formula']
    assert found.plain == ['was the maximum of [total rooms]; it is now the sum of [total rooms]']
    from konstruct.semantics.world import all_metrics

    project = Project(tmp_path / 'shop')
    named = {m.name.split(' by ')[0] for m in all_metrics(project.graph, project.ontology())}
    assert 'total rooms' in named and 'last stay date' not in named and 'first room type' not in named, named


def test_a_seed_is_only_a_csv_file_under_the_seed_paths(tmp_path: Path) -> None:
    """A manifest a change commits can say a seed is any file: only a CSV file under the project's
    seed paths is loaded, from git at the side it is read for."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    project = _shop(
        tmp_path / 'shop', files, {'models/customers.sql': READABLE.replace('sum(amount)', 'sum(amount) * 2')}
    )
    seed = next(n for n in project.graph.relations() if n.kind == 'seed')
    seed.path = 'models/customers.sql'
    result = project.review_effect('main', seeds=True)
    assert any('the seed raw_orders is not a file inside the project' in n for n in result.notes), (
        result.notes
    )


def test_a_number_no_longer_proposed_whose_column_remains_is_named(tmp_path: Path) -> None:
    """A number Konstruct proposed at the base that it no longer proposes at the head, while its
    column is still there, was not compared: the comment says so and is no all clear."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    # The column now holds the latest date, which is not a number, so it is no longer proposed.
    change = {
        'models/customers.sql': READABLE.replace(
            'count(id) as number_of_orders', 'max(order_date) as number_of_orders'
        )
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert any(n.startswith('number of orders is no longer proposed') for n in result.unchecked), (
        result.unchecked
    )
    assert not result.quiet and '**Not checked:** number of orders is no longer proposed' in result.markdown()


def test_a_file_name_that_is_not_utf8_is_left_out(tmp_path: Path) -> None:
    """A model whose name is not UTF-8 is not read, at the head or at a commit, and the review of
    the rest goes on."""
    import os

    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    root = tmp_path / 'shop'
    root.mkdir()
    # A name that is not UTF-8, as bytes: Path cannot name it.
    models = os.fsencode(root / 'models')
    os.mkdir(models)  # noqa: PTH102
    descriptor = os.open(models + b'/caf\xe9.sql', os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(descriptor, b"select 1 as x from {{ ref('customers') }}\n")
    os.close(descriptor)
    change = {'models/customers.sql': READABLE.replace('sum(amount)', 'sum(amount) * 2')}
    result = _shop(root, files, change).review('main')
    assert [c.name for c in result.changes if 'formula' in c.fields] == ['lifetime value']


def test_a_seed_header_is_read_only_from_a_csv_file_outside_git(tmp_path: Path) -> None:
    from konstruct.core.graph import Graph, Node
    from konstruct.inputs import dbt

    (tmp_path / 'dbt_project.yml').write_text("name: shop\nversion: '1.0'\n")
    for path in ('seeds/a.csv', '.git/b.csv', 'seeds/c.txt'):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text('x,y\n1,2\n')
    graph = Graph()
    graph.meta['root'] = str(tmp_path)
    for name, path in (('a', 'seeds/a.csv'), ('b', '.git/b.csv'), ('c', 'seeds/c.txt')):
        graph.add_node(
            Node(
                id=f'seed.shop.{name}',
                kind='seed',
                name=name,
                relation=f'shop.main.{name}',
                path=path,
                origins=['dbt'],
            )
        )
    project = dbt.read_project(tmp_path)
    assert project is not None and dbt.headed_seeds(graph, project) == {'seed.shop.a'}


def test_the_same_condition_in_another_model_is_no_change_of_rows() -> None:
    """A condition that reads alike once tables have their business names (the grouping by order
    date, now in the staging of orders rather than read from the raw table) keeps the rows."""
    from konstruct.analysis.review import _meaning
    from konstruct.core.graph import Graph
    from konstruct.semantics.world_facts import WorldChange

    facts = {'proposed': True, 'source': 'aggregate', 'columns': ['daily.n'], 'formula': 'COUNT(*)'}
    was = {**facts, 'rows': ['GROUP BY: db.raw.raw_orders.order_date']}
    now = {**facts, 'rows': ['GROUP BY: db.main.stg_orders.order_date']}
    change = WorldChange('metric', 'n', 'changed', was, now, {'rows': (was['rows'], now['rows'])})
    assert _meaning(Graph(), change, {}, 'duckdb') is None
    now = {
        **facts,
        'rows': ['GROUP BY: db.main.stg_orders.order_date', "WHERE: db.main.stg_orders.status = 'x'"],
    }
    change = WorldChange('metric', 'n', 'changed', was, now, {'rows': (was['rows'], now['rows'])})
    found = _meaning(Graph(), change, {}, 'duckdb')
    assert found is not None and found.plain == ["now keeps only orders whose status is 'x'"], (
        found and found.plain
    )


def test_a_number_computed_from_a_model_that_cannot_be_read_is_not_compared(tmp_path: Path) -> None:
    """Its formula at the unread side reads columns that side does not know: the comment names the
    model, and each number computed from it, as not checked."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': READABLE,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'models/top.sql': "select sum(lifetime_value) as total_value from {{ ref('customers') }}\n",
    }
    result = _shop(tmp_path / 'shop', files, {'models/customers.sql': UNREADABLE}).review('main')
    assert result.unreadable and result.changes == [], [c.name for c in result.changes]
    assert result.unchecked == [
        'total value (top) is computed from customers at the head, which could not be read, so it '
        'was not checked'
    ], result.unchecked
    assert 'total value (top)' in result.markdown() and not result.quiet


def test_a_new_formula_is_said_past_a_model_unread_on_the_way_of_its_rows_alone(tmp_path: Path) -> None:
    """A model unread at one side that only the walk of a number's rows to source reaches leaves
    its formula composed alike at both sides: a new formula is still said, and the rows, composed
    so far at that side, are not."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/c0.sql': "select * from {{ ref('raw_orders') }}\n",
        'models/paid.sql': "select customer_id from {{ ref('c0') }} where status = 'paid'\n",
        'models/top.sql': "select sum(o.amount) as revenue from {{ ref('raw_orders') }} o\n"
        "where o.customer_id in (select customer_id from {{ ref('paid') }})\n",
    }
    change = {
        'models/c0.sql': "select * from {{ ref('raw_orders') }} where (\n",
        'models/top.sql': files['models/top.sql'].replace('sum(o.amount)', 'sum(o.amount * 2)'),
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert [r['relation'] for r in result.unreadable] == ['c0'], result.unreadable
    found = {c.name: c for c in result.changes}
    assert list(found) == ['revenue (top)'] and found['revenue (top)'].fields == ['formula'], found
    assert result.unchecked == [
        'the rows of revenue (top) come through c0 at the head, which could not be read, so they were '
        'not checked'
    ], result.unchecked


CUSTOMER_REGIONS = 'id,region\n1,n\n2,n\n3,s\n'


def test_the_rows_of_a_number_said_for_its_formula_are_not_said_past_a_model_unread(tmp_path: Path) -> None:
    """A number said for its new formula past a model unread at one side says nothing of its rows
    as they are composed at that side, only that they were not checked, and the models on their
    way whose filters the change alters are still listed for their rows."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'seeds/raw_customers.csv': CUSTOMER_REGIONS,
        'models/c0.sql': "select * from {{ ref('raw_customers') }}\n",
        'models/vip.sql': "select id from {{ ref('c0') }} where region = 'n'\n",
        'models/top.sql': "select sum(o.amount) as revenue from {{ ref('raw_orders') }} o\n"
        "where o.customer_id in (select id from {{ ref('vip') }})\n",
    }
    change = {
        'models/c0.sql': "select * from {{ ref('raw_customers') }} where (\n",
        'models/vip.sql': "select id from {{ ref('c0') }} where region = 's'\n",
        'models/top.sql': files['models/top.sql'].replace('sum(o.amount)', 'sum(o.amount * 2)'),
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    found = {c.name: c for c in result.changes}
    assert list(found) == ['revenue (top)'], found
    revenue = found['revenue (top)']
    assert revenue.fields == ['formula'] and not revenue.rows_removed and not revenue.rows_added, revenue
    said = [*revenue.english, *revenue.plain]
    assert not any('c0' in s or 'region' in s for s in said), said
    assert any(
        u.startswith('the rows of revenue (top) come through c0 at the head') for u in result.unchecked
    ), result.unchecked
    assert [r['relation'] for r in result.rows] == ['vip'], result.rows


def test_a_formula_composed_only_part_way_at_one_side_is_not_compared(tmp_path: Path) -> None:
    """A model unread at the head under a ``select *`` leaves the formulas of the numbers computed
    past it composed only as far as the model that reads it: compared with the base's, composed to
    source, they read as new formulas when nothing moved. Each is named as not checked instead."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/c0.sql': "select * from {{ ref('raw_orders') }}\n",
        'models/mid.sql': "select * from {{ ref('c0') }} where status = 'paid'\n",
        'models/fct.sql': "select count(*) as order_count, sum(amount) as revenue from {{ ref('mid') }}\n",
    }
    result = _shop(tmp_path / 'shop', files, {'models/c0.sql': files['models/c0.sql'] + 'where (\n'}).review(
        'main'
    )
    assert [c.name for c in result.changes] == [], [(c.name, c.fields) for c in result.changes]
    assert sorted(u.partition(' is computed')[0] for u in result.unchecked) == [
        'order count (fct)',
        'revenue (fct)',
    ], result.unchecked


def test_every_number_computed_from_a_model_unread_at_one_side_is_named_not_checked(tmp_path: Path) -> None:
    """A number that reads alike at both sides though a model on its way could not be read at one
    (a count of rows, ``COUNT(*)`` at both) is not compared either, and is named so."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/c0.sql': "select * from {{ ref('raw_orders') }}\n",
        'models/fct.sql': "select count(*) as order_count, sum(amount) as revenue from {{ ref('c0') }}\n",
    }
    result = _shop(tmp_path / 'shop', files, {'models/c0.sql': files['models/c0.sql'] + 'where (\n'}).review(
        'main'
    )
    assert [c.name for c in result.changes] == [], [(c.name, c.fields) for c in result.changes]
    assert sorted(u.partition(' is computed')[0] for u in result.unchecked) == [
        'order count (fct)',
        'revenue (fct)',
    ], result.unchecked


def test_an_entity_counted_by_its_key_spelt_another_way_is_the_same_count() -> None:
    from konstruct.analysis.review import _meaning
    from konstruct.core.graph import Graph
    from konstruct.semantics.world_facts import WorldChange

    was = {'proposed': True, 'source': 'entity count', 'formula': 'COUNT(DISTINCT stg_customers.customer_id)'}
    now = {**was, 'formula': 'COUNT(DISTINCT dim_customer.CustomerID)'}
    change = WorldChange(
        'metric', 'customer count', 'changed', was, now, {'formula': (was['formula'], now['formula'])}
    )
    assert _meaning(Graph(), change, {}, 'duckdb') is None


def test_a_number_computed_from_a_model_unread_at_both_sides_is_compared(tmp_path: Path) -> None:
    """Unread at both sides, a model is composed alike at both, so a change beside it still shows."""
    customers = UNREADABLE.replace("{{ ref('raw_orders') }}", "{{ ref('stg') }}")
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/stg.sql': "select id, customer_id, status, amount from {{ ref('raw_orders') }}\n",
        'models/customers.sql': customers,
        'models/schema.yml': UNIQUE_CUSTOMER,
        'models/paid.sql': 'select p.customer_id, sum(p.amount) as paid_amount from {{ ref("stg") }} p\n'
        'join {{ ref("customers") }} c on c.customer_id = p.customer_id group by p.customer_id\n',
    }
    change = {
        'models/stg.sql': files['models/stg.sql'].replace('amount from', 'amount * 2 as amount from'),
        'models/customers.sql': customers.replace("<> 'refunded'", "<> 'returned'"),
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert [u['side'] for u in result.unreadable] == ['base and head']
    assert any(c.name.startswith('paid amount') for c in result.changes), [c.name for c in result.changes]


ORDERS_CSV = (
    'id,customer_id,status,amount,order_date\n1,1,paid,10,2026-01-01\n2,1,refunded,20,2026-01-01\n'
    '3,2,paid,30,2026-01-02\n4,2,paid,40,2026-02-02\n5,3,pending,50,2026-02-03\n'
)
CUSTOMERS_SQL = (
    'select customer_id, sum(amount) as lifetime_value, count(id) as number_of_orders, '
    'cast(sum(amount) as double) / count(id) as average_order_value '
    "from {{ ref('raw_orders') }} group by customer_id\n"
)


def test_a_cast_a_division_reads_or_that_loses_precision_changes_the_number(tmp_path: Path) -> None:
    """Dropping the cast that makes a division one of doubles, or casting to a four-byte REAL, can
    change the value, so neither is read as the same number (the reviewer's cast.py)."""
    head = CUSTOMERS_SQL.replace(
        'cast(sum(amount) as double) / count(id)', 'sum(amount) / count(id)'
    ).replace('sum(amount) as lifetime_value', 'cast(sum(amount) as real) as lifetime_value')
    files = {'seeds/raw_orders.csv': ORDERS_CSV, 'models/customers.sql': CUSTOMERS_SQL}
    result = _shop(tmp_path, files, {'models/customers.sql': head}).review(base='main')
    assert sorted(c.name.split(' by ')[0] for c in result.changes) == [
        'average order value',
        'lifetime value',
    ]
    assert not result.quiet


def test_a_self_join_whose_sides_change_places_changes_the_rows(tmp_path: Path) -> None:
    """``a.id = b.customer_id`` and ``a.customer_id = b.id`` join different rows of the same table:
    with as many readings of it at both sides, the readings are compared as numbered (selfdir.py)."""
    base = (
        'select a.customer_id, sum(b.amount) as lifetime_value, count(b.id) as number_of_orders '
        "from {{ ref('raw_orders') }} a join {{ ref('raw_orders') }} b on a.id = b.customer_id "
        'group by a.customer_id\n'
    )
    head = base.replace('on a.id = b.customer_id', 'on a.customer_id = b.id')
    files = {'seeds/raw_orders.csv': ORDERS_CSV, 'models/customers.sql': base}
    result = _shop(tmp_path, files, {'models/customers.sql': head}).review(base='main')
    assert not result.quiet
    assert {'rows'} <= {f for c in result.changes for f in c.fields}


def test_a_proposal_that_a_new_measure_takes_over_is_still_compared(tmp_path: Path) -> None:
    """A Looker measure added over a column Konstruct proposed as a number takes the number over;
    the change that doubles the column at the same time is a change of that number, never the all
    clear (dropout.py)."""
    view = (
        'view: customers {\n  sql_table_name: shop.main.customers ;;\n  measure: total_value {\n'
        '    type: sum\n    sql: ${TABLE}.lifetime_value ;;\n  }\n}\n'
    )
    plain = CUSTOMERS_SQL.replace(', cast(sum(amount) as double) / count(id) as average_order_value', '')
    files = {'seeds/raw_orders.csv': ORDERS_CSV, 'models/customers.sql': plain}
    change = {
        'looker/customers.view.lkml': view,
        'models/customers.sql': plain.replace('sum(amount) as', 'sum(amount) * 2 as'),
    }
    result = _shop(tmp_path, files, change).review(base='main')
    assert not result.quiet
    assert 'no business number changes meaning' not in result.markdown().split('\n', 1)[0].lower()


def test_a_seed_past_the_size_limits_is_not_copied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A seed is sized before it is read from git or the working tree: one larger than SEED_BYTES,
    or past SEEDS_BYTES with the seeds before it, is not loaded, and the notes say so."""
    from konstruct.analysis import seeds
    from konstruct.analysis.diff import FileTooLarge, file_at

    big = ORDERS_CSV + ''.join(f'{i},{i % 7},paid,{i},2026-03-01\n' for i in range(6, 80))
    files = {'seeds/raw_orders.csv': big, 'models/customers.sql': CUSTOMERS_SQL}
    change = {'models/customers.sql': CUSTOMERS_SQL.replace('sum(amount) as', 'sum(amount) * 2 as')}
    project = _shop(tmp_path / 'shop', files, change)
    with pytest.raises(FileTooLarge):
        file_at(project.root, 'main', 'seeds/raw_orders.csv', limit=1_000)
    assert file_at(project.root, 'main', 'seeds/raw_orders.csv', limit=1 << 20) == big
    with pytest.raises(FileTooLarge):
        seeds.read_seed(project.root, 'seeds/raw_orders.csv', limit=1_000)
    monkeypatch.setattr(seeds, 'SEED_BYTES', 1_000)
    result = project.review_effect('main', seeds=True)
    assert any('raw_orders is larger than 1,000 bytes at the base' in n for n in result.notes), result.notes
    monkeypatch.setattr(seeds, 'SEED_BYTES', 1 << 20)
    monkeypatch.setattr(seeds, 'SEEDS_BYTES', 300)
    result = project.review_effect('main', seeds=True)
    assert any('past 300 bytes' in n for n in result.notes), result.notes
    monkeypatch.setattr(seeds, 'SEEDS_BYTES', 1 << 30)
    measured = project.review_effect('main', seeds=True)
    assert any(c.effect is not None and not c.effect.skipped for c in measured.changes)


def test_reading_the_seed_data_stops_at_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading a side's relation in the order of every column runs under the same time limit as
    building it, and a read that is stopped is one the effect could not work out."""
    from konstruct.analysis import seeds

    con = duckdb.connect(str(tmp_path / 'base.duckdb'))
    con.execute('create table t as select range as x, random() as y from range(30000000)')
    con.close()
    data = seeds.SeedData(tmp_path / 'base.duckdb', tmp_path / 'head.duckdb', 'base')
    data.built = {'base': {'base.main.t'}}
    monkeypatch.setattr(seeds, 'SECONDS', 0.05)
    with pytest.raises(LookupError, match='stopped after'):
        data.read('base', 'base.main.t')


def test_a_column_shaped_by_every_condition_of_its_relation_records_no_positions(tmp_path: Path) -> None:
    """``shaped_by`` is written only for a column some condition of its relation does not shape (a
    filter in a CTE beside the one it reads): for every other column it would list every position,
    which a graph reads the same as no list, at 0.6 MB a 500-model graph."""
    beside = (
        "with paid as (select customer_id, sum(amount) as paid from {{ ref('raw_orders') }} where status = 'paid'"
        ' group by customer_id),\n'
        "every as (select customer_id, count(id) as orders from {{ ref('raw_orders') }} group by customer_id)\n"
        'select e.customer_id, e.orders, p.paid from every e left join paid p on e.customer_id = p.customer_id\n'
    )
    files = {
        'seeds/raw_orders.csv': ORDERS_CSV,
        'models/customers.sql': CUSTOMERS_SQL,
        'models/beside.sql': beside,
    }
    graph = _shop(tmp_path / 'shop', files, {'models/beside.sql': beside + '\n'}).graph
    customers = graph.node_for_relation('shop.main.customers')
    assert customers is not None
    assert all('shaped_by' not in c.attrs for c in graph.columns_of(customers.id))
    relation = graph.node_for_relation('shop.main.beside')
    assert relation is not None
    shaped = {c.name: c.attrs.get('shaped_by') for c in graph.columns_of(relation.id)}
    conditions = relation.attrs['conditions']
    assert shaped['orders'] is not None and len(shaped['orders']) < len(conditions)
    assert not any("status = 'paid'" in conditions[i] for i in shaped['orders'])


FCT_BASE = (
    "select status, count(*) as order_count, sum(amount) as revenue from {{ ref('raw_orders') }} group by 1\n"
)
ACC = (
    "select customer_id, amount as rate from {{ ref('raw_orders') }} where customer_id is not null "
    'qualify row_number() over (partition by customer_id order by id desc) = 1'
)


@pytest.mark.parametrize(('inline', 'cast'), [(False, False), (True, False), (False, True)])
def test_a_left_join_to_one_row_per_key_changes_no_number_of_the_left_side(
    tmp_path: Path, inline: bool, cast: bool
) -> None:
    """A left join to a model or CTE with one row per joined key (unique by its tests, or by a
    QUALIFY that keeps the first row of each key) keeps every row of the left side: the right
    side's own filters do not leave out orders (the second study's #32; probes e1 and e2)."""
    joined = '(' + ACC + ')' if inline else "{{ ref('acc') }}"
    head = (
        'select o.status, count(*) as order_count, sum(o.amount) as revenue, max(acc.rate) as top_rate '
        f"from {{{{ ref('raw_orders') }}}} o left join {joined} acc on o.customer_id = acc.customer_id group by 1\n"
    )
    if cast:
        # Joined on keys cast to text, to a model whose own QUALIFY alone makes it one row per key.
        head = head.replace(
            'on o.customer_id = acc.customer_id',
            'on cast(o.customer_id as varchar) = cast(acc.customer_id as varchar)',
        )
    files = {'seeds/raw_orders.csv': ORDERS_CSV, 'models/fct.sql': FCT_BASE}
    change: dict[str, str] = {'models/fct.sql': head}
    if cast:
        change['models/acc.sql'] = (
            ACC.replace('partition by customer_id', 'partition by cast(customer_id as varchar)') + '\n'
        )
    elif not inline:
        change['models/acc.sql'] = ACC + '\n'
        change['models/acc.yml'] = (
            'version: 2\nmodels:\n  - name: acc\n    columns:\n      - name: customer_id\n'
            '        data_tests: [unique, not_null]\n'
        )
    result = _shop(tmp_path / 'shop', files, change).review(base='main')
    assert [c.name for c in result.changes if 'revenue' in c.name or 'order count' in c.name] == [], [
        (c.name, c.rows_added) for c in result.changes
    ]


def test_a_proposed_number_no_column_holds_is_not_listed() -> None:
    """An entity count Konstruct proposes from a key, with no column that holds it, is not a
    number computed in the SQL: a change that touched only tests and descriptions must not list it
    (the second study's #24, "customer count is now the number of distinct values of [customer
    id], not [id]")."""
    from konstruct.analysis.review import _meaning
    from konstruct.core.graph import Graph
    from konstruct.semantics.world_facts import WorldChange

    facts = {'name': 'customer count', 'source': 'entity count', 'proposed': True, 'columns': [], 'rows': []}
    change = WorldChange(
        kind='metric',
        name='customer count',
        status='changed',
        before={**facts, 'formula': 'COUNT(DISTINCT customers.id)'},
        after={**facts, 'formula': 'COUNT(DISTINCT customers.customer_id)'},
        fields={'formula': ('COUNT(DISTINCT customers.id)', 'COUNT(DISTINCT customers.customer_id)')},
    )
    assert _meaning(Graph(), change, {}, None) is None
    held = WorldChange(
        kind='metric',
        name='customer count',
        status='changed',
        before={**facts, 'columns': ['customers.n'], 'formula': 'COUNT(DISTINCT customers.id)'},
        after={**facts, 'columns': ['customers.n'], 'formula': 'COUNT(customers.id)'},
        fields={'formula': ('COUNT(DISTINCT customers.id)', 'COUNT(customers.id)')},
    )
    assert _meaning(Graph(), held, {}, None) is not None


def test_prose_escapes_a_backslash() -> None:
    """A backslash the repository writes is shown, not read as the escape of what follows it."""
    assert prose('a\\[b') == 'a\\\\\\[b'


def test_the_reads_of_the_seed_data_share_one_deadline(tmp_path: Path) -> None:
    """Each relation read at each side used to start its own 300 s timer, so a review reading many
    could run for hours: the reads share the data effect's one deadline."""
    import time

    from konstruct.analysis import seeds

    con = duckdb.connect(str(tmp_path / 'base.duckdb'))
    con.execute('create table t as select range as x from range(10)')
    con.close()
    data = seeds.SeedData(tmp_path / 'base.duckdb', tmp_path / 'head.duckdb', 'base')
    data.built = {'base': {'base.main.t'}}
    assert data.read('base', 'base.main.t')[1][:1] == [(0,)]
    data.deadline = time.monotonic() - 1
    with pytest.raises(LookupError, match='stopped'):
        data.read('base', 'base.main.t')


def test_a_model_that_writes_past_the_disk_limit_is_stopped_while_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size of a side's database is watched while each statement runs, not only between
    models: one CREATE wrote 322 MB in 10 s before the check came round."""
    from konstruct.analysis import seeds

    monkeypatch.setattr(seeds, 'DISK_LIMIT', 2 << 20)
    big = (
        'select r as customer_id, random() as lifetime_value from range(6000000) t(r) '
        "cross join (select 1 from {{ ref('raw_orders') }} limit 1)\n"
    )
    files = {'seeds/raw_orders.csv': ORDERS_CSV, 'models/customers.sql': big}
    change = {'models/customers.sql': big.replace('random() as', 'random() * 2 as')}
    result = _shop(tmp_path / 'shop', files, change).review_effect('main', seeds=True)
    assert any('stopped once its database passed 2 MB' in n for n in result.notes), result.notes


def _balanced(text: str) -> bool:
    """Whether every fence is closed and every collapsed section Konstruct opened is closed and
    holds something."""
    lines = text.split('\n')
    fences = [line for line in lines if line.lstrip().startswith('```')]
    opened = [i for i, line in enumerate(lines) if line.startswith('<details>')]
    empty = any(
        not ''.join(lines[i + 1 : i + 3]).strip() or lines[i + 2 : i + 3] == ['</details>'] for i in opened
    )
    return len(fences) % 2 == 0 and len(opened) == lines.count('</details>') and not empty


ENGINEERS = '<details><summary>For engineers: column-level changes, dbt build command, notes</summary>'


def test_a_cut_never_leaves_a_fence_open() -> None:
    """A fenced block too long for the room is left out whole, never cut inside, and the collapsed
    section around it is closed."""
    text = (
        '### Konstruct: Revenue: has a new formula\n\n- **revenue** (`fct`): has a new formula.\n\n'
        f'{ENGINEERS}\n\n**Column-level changes:** 1 column changed.\n\n**dbt:** 1 model.\n\n'
        '```\ndbt build --select ' + 'm+ ' * 3_300 + '\n```\n\n</details>\n\n<sub>Konstruct compared.</sub>\n'
    )
    cut = fitted(text, 10_000, '<sub>The rest is in the job summary.</sub>')
    assert len(cut) <= 10_000 and _balanced(cut) and '```' not in cut
    assert cut.rstrip().endswith('</details>\n\n<sub>The rest is in the job summary.</sub>')


def test_a_cut_reads_only_konstruct_own_sections() -> None:
    """Text a repository wrote never opens or closes a section: it is escaped or in a code span,
    so a column named ``rev</details>`` in a table neither counts nor ends a cell."""
    rows = '\n'.join(f'| `fct.rev</details>\\|@here{i}` | changed | x |  |' for i in range(400))
    text = f'### Konstruct: n\n\n{ENGINEERS}\n\n| Column | Change | Detail | Downstream |\n|---|---|---|---|\n{rows}\n\n</details>\n'
    cut = fitted(text, 4_000, 'rest')
    assert len(cut) <= 4_000 and _balanced(cut) and cut.count('</details>') == 1 + cut.count('rev</details>')


def test_a_cut_leaves_no_empty_section_and_no_bare_table() -> None:
    """A section cut right after its summary is dropped, not left empty; a table cut before its
    first row, and a label with nothing under it, are dropped too."""
    text = f'### Konstruct: n\n\n**Two numbers:**\n\n{ENGINEERS}\n\n' + 'z' * 5_000 + '\n\n</details>\n'
    cut = fitted(text, 300)
    assert cut == '### Konstruct: n\n'
    text = f'### Konstruct: n\n\nkept\n\n| Column | Change |\n|---|---|\n| `{"y" * 400}` | x |\n'
    assert fitted(text, 200) == '### Konstruct: n\n\nkept\n'


def test_the_comment_holds_the_gate_and_stays_within_the_budget() -> None:
    """The comment is the review, then the gate's result when it failed or there is something to
    review, within :data:`COMMENT` characters: the review is cut first, the gate's findings after
    it, and the last line links the job summary."""
    review = Review(base='main', head='working tree')
    assert review.quiet
    passed = Gate(base='main', changed=1)
    assert review.comment(passed) == review.markdown()
    finding = Finding(
        'conflicting-definition', 'fct.rev</details>|@here differs', 'models/fct.sql', 'Bind it.'
    )
    failed = Gate(base='main', findings=[finding] * 200)
    long = '### Konstruct: n\n\n' + '\n'.join(f'- line {i} ' + 'w' * 80 for i in range(400)) + '\n'
    review._markdown = lambda after='', pointing=True: (long, after)  # type: ignore[method-assign]
    body = review.comment(failed, more='https://github.com/o/r/actions/runs/1')
    assert len(body) <= COMMENT and _balanced(body)
    assert '- line 0 ' in body and 'Gate failed: 200 findings' in body
    assert body.count('rev&lt;/details&gt;\\|&#64;here') > 10 and '</details>|' not in body
    assert body.rstrip().endswith(
        '<sub>The rest is in the [job summary](https://github.com/o/r/actions/runs/1).</sub>'
    )
    assert Gate.from_dict(failed.to_dict()) == failed


FLAGGED = (
    'select customer_id, sum(case when {flag} then amount else 0 end) as paid_value\n'
    "from {{{{ ref('raw_orders') }}}} group by customer_id\n"
)
LABELLED = (
    'with labelled as (\n    select customer_id, amount,\n'
    "        case when status is null then '{label}' when status = '' then '{label}' else status end as state\n"
    "    from {{{{ ref('raw_orders') }}}}\n)\n"
    "select customer_id, sum(amount) as lifetime_value from labelled where state = 'paid' group by customer_id\n"
)


@pytest.mark.parametrize(
    ('before', 'after'),
    [
        (
            FLAGGED.format(flag="case when status = 'paid' then true else false end"),
            FLAGGED.format(flag="coalesce(status = 'paid', false)"),
        ),
        (LABELLED.format(label='Unkown'), LABELLED.format(label='Unknown')),
    ],
)
def test_a_rewrite_that_keeps_every_value_changes_no_number(tmp_path: Path, before: str, after: str) -> None:
    """A flag written as a CASE of TRUE and FALSE rewritten as COALESCE, and a label spelt anew in
    a CASE branch that no comparison can match, keep every value: no number changes meaning."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/customers.sql': before,
        'models/schema.yml': UNIQUE_CUSTOMER,
    }
    result = _shop(tmp_path / 'shop', files, {'models/customers.sql': after}).review('main')
    assert result.changes == [], [(c.name, c.plain) for c in result.changes]
    changed = _shop(
        tmp_path / 'other', files, {'models/customers.sql': before.replace("'paid'", "'refunded'")}
    ).review('main')
    assert changed.changes, 'a filter that keeps other rows still changes the number'


STAGED = "select id, customer_id, amount from {{ ref('raw_orders') }} where status = 'paid'\n"


def test_a_filter_no_number_shows_is_never_an_all_clear(tmp_path: Path) -> None:
    """A staging model whose filter the change removes changes the rows of every amount over it,
    though Konstruct proposes no number there: the first line says which model's row logic changed,
    what changed and how many columns it reaches, never that nothing changes."""
    files = {'seeds/raw_orders.csv': ORDERS, 'models/stg_orders.sql': STAGED}
    result = _shop(
        tmp_path / 'shop', files, {'models/stg_orders.sql': STAGED.replace(" where status = 'paid'", '')}
    ).review('main')
    assert not result.quiet and result.changes == []
    (row,) = result.rows
    assert row['relation'] == 'stg_orders' and row['columns'] == 3
    assert result.title() == (
        "Row logic changed in `stg_orders`: rows no longer need `orders.status = 'paid'`, which "
        'reaches 3 columns; check the numbers computed over its rows'
    )
    assert '- **Rows:** in `stg_orders` (`models/stg_orders.sql`)' in result.markdown()
    renamed = _shop(
        tmp_path / 'renamed',
        {**files, 'models/paid.sql': "select * from {{ ref('stg_orders') }} where amount > 0\n"},
        {
            'models/paid.sql': "select * from {{ ref('stg_paid') }} where amount > 0\n",
            'models/stg_orders.sql': None,
            'models/stg_paid.sql': STAGED,
        },
    ).review('main')
    assert renamed.rows == [], renamed.rows


def test_the_first_line_names_each_number_once_and_by_its_model_where_names_collide() -> None:
    """Numbers of one name changed alike in several models are one phrase; two of one name changed
    otherwise are told apart by their models; a number whose change is only a kind of change
    (``has a new formula``) is not named; and past ten numbers not named, the line says how many
    models they are in."""

    def number(name: str, model: str, kind: str = 'filter') -> MeaningChange:
        change = _likely(name, kind)
        change.columns = [f'{model}.{name.replace(" ", "_")}']
        return change

    alike = [number('horizon days', f'm{i}') for i in range(3)]
    assert Review('main', 'working tree', changes=alike, command='c').title() == (
        "Horizon days (in 3 models): rows now need `orders.status = 'completed'`"
    )
    other = number('total revenue', 'top')
    other.rows_added = ["WHERE: orders.status = 'shipped'"]
    pair = [number('total revenue', 'by_store'), other]
    assert Review('main', 'working tree', changes=pair, command='c').title() == (
        "Total revenue (`by_store`): rows now need `orders.status = 'completed'`; "
        "total revenue (`top`): rows now need `orders.status = 'shipped'`"
    )
    together = [number('accession number', 'facts'), number('fact value', 'facts')]
    assert Review('main', 'working tree', changes=together, command='c').title() == (
        "Accession number and fact value: rows now need `orders.status = 'completed'`"
    )
    vague = number('horizon days', 'm9', 'formula')
    vague.part = None
    vague.formula_before, vague.formula_after = 'SUM(' + 'a + ' * 40 + 'b)', 'SUM(c)'
    vague.headline = 'has a new formula'
    assert not vague.exact
    many = [vague] + [number(f'n{i}', f'model{i % 4}', 'join') for i in range(12)]
    assert Review('main', 'working tree', changes=many, command='c').title() == (
        '13 numbers computed in the SQL, in 5 models, may change meaning (check each)'
    )


def test_an_amount_comes_before_a_label_among_numbers_alike() -> None:
    changes = [_likely(n, 'filter') for n in ('payment type', 'passenger count', 'total amount')]
    assert [c.name for c in sorted(changes, key=MeaningChange.rank)] == [
        'total amount',
        'passenger count',
        'payment type',
    ]


def test_the_engineers_table_shows_only_what_reads_otherwise() -> None:
    """In the column-level table a row whose two sides read alike once tables are named without
    their readings, and a condition removed and added alike, are left out; SQL comments and the
    placeholder of a macro Konstruct could not render are not shown as such."""
    from konstruct.analysis.review import _cast_once, _table

    table = '\n'.join(
        [
            '| Column | Change | Detail | Downstream |',
            '|--------|--------|--------|------------|',
            '| `m.a` | changed | `SUM("o#1".x)` → `SUM("o#2".x)` |  |',
            '| `m.b` | changed | `SUM(o.x)` → `SUM(o.y)` |  |',
            '| `m` rows | condition removed | `WHERE: "o#1".s = 1` |  |',
            '| `m` rows | condition added | `WHERE: "o#2".s = 1 /* a note */` |  |',
            '| `m` rows | condition added | `QUALIFY: KONSTRUCT_MACRO(o.k) = 1` |  |',
        ]
    )
    shown = _table(table)
    assert '`m.a`' not in shown and '`m.b`' in shown and 'condition removed' not in shown
    assert 'note' not in shown and '`QUALIFY: unrendered_macro(o.k) = 1`' in shown
    assert _cast_once('SUM(CAST(CAST(o.a AS FLOAT) AS FLOAT))', None) == 'SUM(CAST(o.a AS FLOAT))'


def test_a_left_join_to_one_row_per_key_changes_no_row_logic(tmp_path: Path) -> None:
    """A left join the change adds to a model unique on its key keeps every row, so it is no change
    of row logic, and nothing else changed: an all clear."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/stg_orders.sql': STAGED,
        'models/customers.sql': "select customer_id, count(*) as orders from {{ ref('stg_orders') }} group by customer_id\n",
        'models/schema.yml': UNIQUE_CUSTOMER,
        'models/report.sql': "select o.id, o.amount from {{ ref('stg_orders') }} as o\n",
    }
    joined = (
        "select o.id, o.amount, c.orders from {{ ref('stg_orders') }} as o\n"
        "left join {{ ref('customers') }} as c on o.customer_id = c.customer_id\n"
    )
    result = _shop(tmp_path / 'shop', files, {'models/report.sql': joined}).review('main')
    assert result.rows == [] and result.quiet, (result.rows, [c.name for c in result.changes])
    many = joined.replace("{{ ref('customers') }} as c", "{{ ref('raw_orders') }} as c").replace(
        'c.orders', 'c.status'
    )
    alone = {k: v for k, v in files.items() if k not in ('models/customers.sql', 'models/schema.yml')}
    fanned = _shop(tmp_path / 'fanned', alone, {'models/report.sql': many}).review('main')
    assert [r['relation'] for r in fanned.rows] == ['report'] and not fanned.quiet


def test_a_left_join_to_a_count_per_key_of_another_model_changes_no_number(tmp_path: Path) -> None:
    """A left join the change adds to another model's count per key keeps every row of the outer
    model: the joined model's filter leaves out rows of it alone, so no number of the outer model
    now leaves them out."""
    sessions = "select id, customer_id, status from {{ ref('raw_orders') }} where status <> 'pending'\n"
    base = (
        'select customer_id, sum(amount) as total_revenue, count(*) as order_count\n'
        "from {{ ref('raw_orders') }} group by customer_id\n"
    )
    head = (
        "with s as (select customer_id, count(*) as session_count from {{ ref('sessions') }} group by customer_id),\n"
        't as (select customer_id, sum(amount) as total_revenue, count(*) as order_count\n'
        "    from {{ ref('raw_orders') }} group by customer_id)\n"
        'select t.customer_id, t.total_revenue, t.order_count, coalesce(s.session_count, 0) as session_count\n'
        'from t left join s on t.customer_id = s.customer_id\n'
    )
    files = {'seeds/raw_orders.csv': ORDERS, 'models/sessions.sql': sessions, 'models/dim.sql': base}
    result = _shop(tmp_path / 'shop', files, {'models/dim.sql': head}).review('main')
    assert not [c.name for c in result.changes if 'pending' in ' '.join(c.plain)], [
        (c.name, c.plain) for c in result.changes
    ]
    assert result.rows == [], result.rows


@pytest.mark.parametrize('materialized', ['ephemeral', 'view'])
def test_a_joined_cte_moved_word_for_word_into_its_own_model_changes_no_number(
    tmp_path: Path, materialized: str
) -> None:
    """A CTE a model left joins by its key, moved as it is into a model of its own, keeps the rows
    of every number: its filter is the joined model's, not the outer model's."""
    cte = (
        "select customer_id, count(*) as paid_orders from {{ ref('raw_orders') }} where status = 'paid' "
        'group by customer_id'
    )
    outer = (
        "t as (select customer_id, sum(amount) as total_revenue from {{ ref('raw_orders') }} group by customer_id)\n"
        'select t.customer_id, t.total_revenue, d.paid_orders from t left join JOINED on t.customer_id = d.customer_id\n'
    )
    base = f'with d as ({cte}),\n' + outer.replace('JOINED', 'd')
    head = 'with ' + outer.replace('JOINED', "{{ ref('d') }} as d")
    change = {
        'models/dim.sql': head,
        'models/d.sql': f"{{{{ config(materialized='{materialized}') }}}}\n{cte}\n",
    }
    files = {'seeds/raw_orders.csv': ORDERS, 'models/dim.sql': base}
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert not [c for c in result.changes if c.name.startswith('total revenue')], [
        (c.name, c.plain) for c in result.changes
    ]


def test_a_model_on_the_right_of_a_left_join_renamed_word_for_word_changes_no_number(tmp_path: Path) -> None:
    """A model a left join reads, renamed with its SQL as it was, joins the same rows: no number
    over the join is computed over other rows, as no row of the model's logic changed."""
    lines = "select id as order_id, amount as line_amount from {{ ref('raw_orders') }}\n"
    fct = (
        'select o.customer_id, sum(o.amount) as revenue, sum(l.line_amount) as line_revenue\n'
        "from {{ ref('raw_orders') }} o left join {{ ref('LINES') }} l on o.id = l.order_id group by o.customer_id\n"
    )
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/int_lines.sql': lines,
        'models/fct.sql': fct.replace('LINES', 'int_lines'),
    }
    change = {
        'models/int_lines.sql': None,
        'models/int_order_lines.sql': lines,
        'models/fct.sql': fct.replace('LINES', 'int_order_lines'),
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert result.changes == [] and result.rows == [], [(c.name, c.plain) for c in result.changes]


TRACKED = (
    "{% macro runs_table() %}{% set t = var('runs_table', 'job_runs') %}{{ return(t) }}{% endmacro %}\n"
    "{% macro models_table() %}{% set t = var('models_table', 'model_runs') %}{{ return(t) }}{% endmacro %}\n"
    '{% macro runs_fqn() %}{% set t = shop.runs_table() %}'
    "{{ return(adapter.quote_as_configured(t, 'identifier')) }}{% endmacro %}\n"
    '{% macro models_fqn() %}{% set t = shop.models_table() %}'
    "{{ return(adapter.quote_as_configured(t, 'identifier')) }}{% endmacro %}\n"
)


@pytest.mark.parametrize('materialized', ['ephemeral', 'view'])
def test_a_deduplicating_cte_over_a_macro_moved_into_its_own_model_changes_no_number(
    tmp_path: Path, materialized: str
) -> None:
    """Two tables a model reads through macros of the project's namespace (``shop.runs_fqn()``)
    are two tables, not two readings of one: a CTE that deduplicates one of them, moved word for
    word into a model of its own and left joined by its key as before, changes no number."""
    runs = 'select run_id, environment_id from {{ shop.runs_fqn() }} group by 1, 2'
    outer = (
        'reused as (select m.model_name, r.environment_id, count(1) as reuse_count,\n'
        '    count(distinct m.run_id) as unique_runs_reused\n'
        '  from {{ shop.models_fqn() }} as m left join JOINED as r on r.run_id = m.run_id\n'
        "  where m.status = 'reused' group by 1, 2)\n"
        'select model_name, environment_id, reuse_count, unique_runs_reused from reused\n'
    )
    base = f'with runs as ({runs}),\n' + outer.replace('JOINED', 'runs')
    head = 'with ' + outer.replace('JOINED', "{{ ref('deduplicated_runs') }}")
    files = {'macros/tracked.sql': TRACKED, 'models/report.sql': base}
    change = {
        'models/report.sql': head,
        'models/deduplicated_runs.sql': f"{{{{ config(materialized='{materialized}') }}}}\n{runs}\n",
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert result.changes == [], [(c.name, c.plain) for c in result.changes]


def test_a_grouping_column_renamed_keeps_its_numbers_compared(tmp_path: Path) -> None:
    """A column a model groups by, renamed, names each number of the model anew ("fare by order
    year" as "fare by revenue month"): each is the number it was, renamed and compared, so those
    whose formula the change alters too are said as changed, never as not checked."""
    base = (
        'select status, {{ date_trunc("month", "order_date") }} as order_year,\n'
        '    round(sum(amount), 2) as fare, round(sum(id), 2) as extra\n'
        'from {{ ref(\'raw_orders\') }} group by status, {{ date_trunc("month", "order_date") }}\n'
    )
    files = {'seeds/raw_orders.csv': ORDERS, 'models/monthly.sql': base}
    head = base.replace('as order_year', 'as revenue_month').replace(', 2)', ', 3)')
    result = _shop(tmp_path / 'shop', files, {'models/monthly.sql': head}).review('main')
    assert result.unchecked == [], result.unchecked
    assert [c.name for c in result.changes] == [
        'extra by revenue month and status (monthly)',
        'fare by revenue month and status (monthly)',
    ], [(c.name, c.plain) for c in result.changes]


def test_a_column_read_through_a_numbered_reading_of_a_model_is_of_that_model() -> None:
    """A source column read through a model names it after its reading's number when the source is
    read more than once (``"events#1/2(shop.main.sessions)"``): it is of that model all the same, so
    a left join to one row per key of it is told by its ON."""
    from konstruct.analysis.review import _reads

    for text in ('raw."events#1/2(shop.main.sessions)".user_id', 'raw."events#(shop.main.sessions)".id'):
        assert _reads(text, 'shop.main.sessions'), text
    assert _reads('shop.main.sessions.id', 'shop.main.sessions')
    assert not _reads('raw."events#1/2(shop.main.sessions_v2)".id', 'shop.main.sessions')
    assert not _reads('raw."events#1/2".id', 'shop.main.sessions')


def test_a_model_left_joined_per_key_renamed_word_for_word_changes_no_number(tmp_path: Path) -> None:
    """A model a number reads through a left join to one row per key, renamed with its SQL as it
    was: the join is to the same rows under the new name, so no number over it changes. The base
    names the model the head no longer has, which must not keep its join apart from the head's."""
    lines = "select order_id, amount as line_amount from {{ ref('raw_items') }} where amount > 0\n"
    fct = (
        "with lines as (select order_id, sum(line_amount) as items from {{ ref('LINES') }} group by order_id)\n"
        'select o.customer_id, sum(o.amount) as revenue, sum(l.items) as item_revenue\n'
        "from {{ ref('raw_orders') }} o left join lines l on o.id = l.order_id group by o.customer_id\n"
    )
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'seeds/raw_items.csv': 'order_id,amount\n1,4\n1,6\n3,30\n',
        'models/int_lines_enriched.sql': lines,
        'models/fct.sql': fct.replace('LINES', 'int_lines_enriched'),
    }
    change = {
        'models/int_lines_enriched.sql': None,
        'models/int_order_lines_enriched.sql': lines,
        'models/fct.sql': fct.replace('LINES', 'int_order_lines_enriched'),
    }
    seeds = {'raw_orders': ORDERS, 'raw_items': files['seeds/raw_items.csv']}
    assert _duck(
        tmp_path, seeds, {'int_lines_enriched': lines}, fct.replace('LINES', 'int_lines_enriched')
    ) == _duck(
        tmp_path, seeds, {'int_order_lines_enriched': lines}, fct.replace('LINES', 'int_order_lines_enriched')
    )
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert result.changes == [], [(c.name, c.plain) for c in result.changes]


def _duck(root: Path, seeds: dict[str, str], models: dict[str, str], sql: str) -> list[tuple[Any, ...]]:
    """The rows ``sql`` gives in DuckDB, sorted, over ``seeds`` (CSV text by table) and ``models``
    (SQL by view), each ``{{ ref('name') }}`` read as the table or view of that name."""
    con = duckdb.connect()
    try:
        for name, text in seeds.items():
            (root / f'{name}.csv').write_text(text)
            con.execute(f"create table {name} as select * from read_csv_auto('{root / f'{name}.csv'}')")
        unref = functools.partial(re.sub, r"\{\{\s*ref\('(\w+)'\)\s*\}\}", r'\1')
        for name, text in models.items():
            con.execute(f'create view {name} as {unref(text)}')
        return sorted(con.execute(unref(sql)).fetchall(), key=repr)
    finally:
        con.close()


def test_a_left_join_to_a_model_grouped_by_the_key_under_new_names_changes_no_number(tmp_path: Path) -> None:
    """A left join to a model grouped by the columns it is joined by, which a model it reads names
    anew (``store_cd`` as ``store_code``), keeps one row of it per key: every row of each number is
    kept, so a number over the join is no change. The model's grouping names its own columns; the
    join, composed down to source, names the raw ones they pass on."""
    staged = "select store_cd as store_code, item_no as sku_code, qty, cost from {{ ref('raw_batches') }}\n"
    costs = (
        "select store_code, sku_code, sum(qty * cost) / sum(qty) as unit_cost from {{ ref('stg_batches') }}\n"
        'group by store_code, sku_code\n'
    )
    fct = (
        'select s.shop, sum(s.qty) as sales_qty, sum(s.qty * s.price) as sales_amount\n'
        "from {{ ref('raw_sales') }} s group by s.shop\n"
    )
    joined = (
        'select s.shop, sum(s.qty) as sales_qty, sum(s.qty * s.price) as sales_amount,\n'
        '    sum(s.qty * c.unit_cost) as cogs\n'
        "from {{ ref('raw_sales') }} s left join {{ ref('int_costs') }} c\n"
        '    on s.shop = c.store_code and s.item = c.sku_code group by s.shop\n'
    )
    seeds = {
        'raw_batches': 'store_cd,item_no,qty,cost\nA,x,2,5\nA,x,3,6\nA,y,1,9\nB,x,4,5\n',
        'raw_sales': 'shop,item,qty,price\nA,x,1,10\nA,y,2,20\nB,z,3,30\n',
    }
    files = {
        'seeds/raw_batches.csv': seeds['raw_batches'],
        'seeds/raw_sales.csv': seeds['raw_sales'],
        'models/stg_batches.sql': staged,
        'models/int_costs.sql': costs,
        'models/fct_sales.sql': fct,
    }
    pick = 'select shop, sales_qty, sales_amount from ({})'
    assert _duck(tmp_path, seeds, {}, pick.format(fct)) == _duck(
        tmp_path, seeds, {'stg_batches': staged, 'int_costs': costs}, pick.format(joined)
    )
    result = _shop(tmp_path / 'shop', files, {'models/fct_sales.sql': joined}).review('main')
    assert result.changes == [] and result.rows == [], [(c.name, c.plain) for c in result.changes]


def test_a_left_join_on_part_of_the_key_a_model_is_grouped_by_changes_its_numbers(tmp_path: Path) -> None:
    """A left join to a model grouped by two columns, on one of them, can match several of its rows
    and repeat a row of each number: the numbers over the join change, as DuckDB shows."""
    staged = "select store_cd as store_code, item_no as sku_code, qty, cost from {{ ref('raw_batches') }}\n"
    costs = (
        "select store_code, sku_code, sum(qty * cost) / sum(qty) as unit_cost from {{ ref('stg_batches') }}\n"
        'group by store_code, sku_code\n'
    )
    fct = "select s.shop, sum(s.qty) as sales_qty from {{ ref('raw_sales') }} s group by s.shop\n"
    joined = (
        'select s.shop, sum(s.qty) as sales_qty, sum(s.qty * c.unit_cost) as cogs\n'
        "from {{ ref('raw_sales') }} s left join {{ ref('int_costs') }} c on s.shop = c.store_code group by s.shop\n"
    )
    seeds = {
        'raw_batches': 'store_cd,item_no,qty,cost\nA,x,2,5\nA,y,1,9\nB,x,4,5\n',
        'raw_sales': 'shop,item,qty,price\nA,x,1,10\nB,z,3,30\n',
    }
    pick = 'select shop, sales_qty from ({})'
    assert _duck(tmp_path, seeds, {}, pick.format(fct)) != _duck(
        tmp_path, seeds, {'stg_batches': staged, 'int_costs': costs}, pick.format(joined)
    )
    files = {
        'seeds/raw_batches.csv': seeds['raw_batches'],
        'seeds/raw_sales.csv': seeds['raw_sales'],
        'models/stg_batches.sql': staged,
        'models/int_costs.sql': costs,
        'models/fct_sales.sql': fct,
    }
    result = _shop(tmp_path / 'shop', files, {'models/fct_sales.sql': joined}).review('main')
    assert [c.name for c in result.changes] == ['sales qty by shop (fct_sales)'], [
        (c.name, c.plain) for c in result.changes
    ]


ITEMS = 'order_id,product_id,amount\n1,7,4\n1,8,6\n3,7,30\n4,9,1\n'
PRODUCTS = 'product_id,brand\n7,acme\n8,zeta\n'
ENRICHED = (
    'select i.order_id, i.amount as line_amount, p.brand\n'
    "from {{ ref('raw_items') }} i left join {{ ref('raw_products') }} p on i.product_id = p.product_id\n"
)
WITH_REVENUE = (
    "with revenue as (select order_id, sum(line_amount) as order_revenue from {{ ref('int_items') }}\n"
    '    group by order_id)\n'
    'select o.id, o.status, o.amount, r.order_revenue\n'
    "from {{ ref('raw_orders') }} o left join revenue r on o.id = r.order_id\n"
)


@pytest.mark.parametrize('grouped', ['joined', 'outer'])
def test_a_model_that_left_joins_a_grouped_cte_changes_no_number_read_through_it(
    tmp_path: Path, grouped: str
) -> None:
    """A number read anew through a model that left joins a CTE grouped by the key it is joined by
    keeps every row: the CTE holds one row per key, whatever the model it reads joins in turn (two
    left joins arrive at once, each with its own ON). Grouped after the join instead, by the joined
    side's key, the outer query merges the rows the join repeats, and the number changes."""
    head = WITH_REVENUE
    if grouped == 'outer':
        head = (
            'select r.order_id as id, max(o.status) as status, sum(o.amount) as amount\n'
            "from {{ ref('raw_orders') }} o left join {{ ref('int_items') }} r on o.id = r.order_id\n"
            'group by r.order_id\n'
        )
    base = "select status, count(*) as order_count, sum(amount) as revenue from {{ ref('raw_orders') }} group by 1\n"
    fct = "select status, count(*) as order_count, sum(amount) as revenue from {{ ref('int_orders') }} group by 1\n"
    seeds = {'raw_orders': ORDERS, 'raw_items': ITEMS, 'raw_products': PRODUCTS}
    same = _duck(tmp_path, seeds, {}, base) == _duck(
        tmp_path, seeds, {'int_items': ENRICHED, 'int_orders': head}, fct
    )
    assert same == (grouped == 'joined')
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'seeds/raw_items.csv': ITEMS,
        'seeds/raw_products.csv': PRODUCTS,
        'models/int_items.sql': ENRICHED,
        'models/fct.sql': base,
    }
    change = {'models/int_orders.sql': head, 'models/fct.sql': fct}
    result = _shop(tmp_path / 'shop', files, change).review('main')
    changed = sorted(c.name for c in result.changes if 'rows' in c.fields)
    assert changed == ([] if same else ['order count by status (fct)', 'revenue by status (fct)']), [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


GROUPS = 'id,active,w\n1,yes,10\n2,yes,20\n3,no,30\n'
ATTENDANCE = (
    'parent_id,day,present\n1,2026-01-01,1\n1,2026-01-02,0\n1,2026-01-03,1\n2,2026-01-01,0\n2,2026-01-04,1\n'
    '3,2026-01-05,0\n'
)
TAGS = 'day,tag\n2026-01-05,a\n2026-01-05,b\n2026-01-03,c\n'
LAST_DAYS = "select parent_id, max(day) as last_day from {{ ref('raw_att') }} WHERE group by parent_id"
GROUP_COUNTS = "select active, count(*) as group_count, sum(w) as total_w from {{ ref('base_groups') }} "
COUNTED = ((1, 'group count by active (fct)'), (2, 'total w by active (fct)'))


def _last_days(cte: str = LAST_DAYS, cols: str = 'g.id, g.active, g.w, l.last_day', **kw: str) -> str:
    """A model of groups that left joins ``cte`` (``WHERE`` where its filter goes) as ``l``."""
    return (
        f'with last_days as ({cte}){kw.get("extra", "")}\n'
        f"select {cols} from {{{{ ref('raw_groups') }}}} g {kw.get('join', 'left join')} "
        f'{kw.get("joined", "last_days")} l on l.parent_id = g.id\n{kw.get("tail", "")}'
    )


_TWICE = ', twice as (select l.* from last_days l cross join (select 1 as n union all select 2 as n) v)'
_FIRST_DAYS = (
    "with first_days as (select parent_id, min(day) as first_day from {{ ref('raw_att') }} group by parent_id)"
    'LAST\nselect g.id, g.active, g.w, f.first_day COLS\n'
    "from {{ ref('raw_groups') }} g left join first_days f on f.parent_id = g.id JOIN\n"
)
_LAST_DAYS_TOO = (
    _FIRST_DAYS.replace('LAST', f',\nlast_days as ({LAST_DAYS})')
    .replace('COLS', ', l.last_day')
    .replace('JOIN', 'left join last_days l on l.parent_id = g.id')
)
# Each case: the model as it was and as it is, the number model, the numbers by position in its
# rows, and whether they move in DuckDB.
FILTERED_JOINS: dict[str, tuple[str, str, str, tuple[tuple[int, str], ...], bool]] = {
    'unread': (_last_days(), _last_days(), GROUP_COUNTS, COUNTED, False),
    'other_cte_read': (
        _FIRST_DAYS.replace('LAST', '').replace('COLS', '').replace('JOIN', ''),
        _LAST_DAYS_TOO,
        GROUP_COUNTS + 'where first_day is not null ',
        COUNTED,
        False,
    ),
    'null_checked': (_last_days(), _last_days(), GROUP_COUNTS + 'where last_day is null ', COUNTED, True),
    'case_filtered': (
        _last_days(cols='g.id, g.active, g.w, case when l.parent_id is null then 0 else 1 end as attended'),
        _last_days(cols='g.id, g.active, g.w, case when l.parent_id is null then 0 else 1 end as attended'),
        GROUP_COUNTS + 'where attended = 1 ',
        COUNTED,
        True,
    ),
    'cross_joined': (
        _last_days(extra=_TWICE, joined='twice'),
        _last_days(extra=_TWICE, joined='twice'),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
    'joined_on': (
        _last_days(
            cols='g.id, g.active, g.w, x.tag', tail="left join {{ ref('raw_tags') }} x on x.day = l.last_day"
        ),
        _last_days(
            cols='g.id, g.active, g.w, x.tag', tail="left join {{ ref('raw_tags') }} x on x.day = l.last_day"
        ),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
    'key_counted': (
        _last_days(cols='g.id, g.active, g.w, l.parent_id as seen'),
        _last_days(cols='g.id, g.active, g.w, l.parent_id as seen'),
        "select active, count(seen) as matched from {{ ref('base_groups') }} ",
        ((1, 'matched by active (fct)'),),
        True,
    ),
    'case_summed': (
        _last_days(cols='g.id, g.active, g.w, case when l.parent_id is null then 0 else 1 end as attended'),
        _last_days(cols='g.id, g.active, g.w, case when l.parent_id is null then 0 else 1 end as attended'),
        "select active, sum(attended) as attended_groups from {{ ref('base_groups') }} ",
        ((1, 'attended groups by active (fct)'),),
        True,
    ),
    'more_keys': (
        _last_days(LAST_DAYS + ', present'),
        _last_days(LAST_DAYS + ', present'),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
    'key_computed': (
        _last_days(
            LAST_DAYS.replace('parent_id, max', 'parent_id % 2 as parent_id, max').replace(
                'by ', 'by raw_att.'
            )
        ),
        _last_days(
            LAST_DAYS.replace('parent_id, max', 'parent_id % 2 as parent_id, max').replace(
                'by ', 'by raw_att.'
            )
        ),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
    'inner': (_last_days(join='join'), _last_days(join='join'), GROUP_COUNTS, COUNTED, True),
    'first_row': (
        _last_days(
            "select parent_id, day as last_day from {{ ref('raw_att') }} WHERE"
            'qualify row_number() over (partition by parent_id, present order by day desc) = 1'
        ),
        _last_days(
            "select parent_id, day as last_day from {{ ref('raw_att') }} WHERE"
            'qualify row_number() over (partition by parent_id, present order by day desc) = 1'
        ),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
    'grouped_anew': (
        _last_days("select parent_id, day as last_day from {{ ref('raw_att') }}"),
        _last_days(),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
    'unnested_after': (
        _last_days(
            LAST_DAYS.replace('max(day) as last_day', 'array_agg(day) as days'),
            cols='g.id, g.active, g.w, l.days',
        ),
        _last_days(
            LAST_DAYS.replace('max(day) as last_day', 'array_agg(day) as days'),
            cols='g.id, g.active, g.w, l.days',
        ),
        "with each_day as (select active, w, unnest(days) as day from {{ ref('base_groups') }})\n"
        'select active, count(*) as group_count, sum(w) as total_w from each_day ',
        COUNTED,
        True,
    ),
    'grouped_anew_renamed': (
        _last_days("select parent_id, day from {{ ref('raw_att') }}", cols='g.id, g.active, g.w, l.day'),
        _last_days(),
        GROUP_COUNTS,
        COUNTED,
        True,
    ),
}


@pytest.mark.parametrize('case', list(FILTERED_JOINS))
def test_a_filter_inside_a_left_joined_grouping_changes_only_the_numbers_that_read_it(
    tmp_path: Path, case: str
) -> None:
    """A filter added in a query a model left joins, grouped by the columns the join reads of it,
    leaves out rows of that query alone: the model keeps each of its rows once, so a number that
    reads none of the query's columns, in its value, its filters, its grouping or a later join, keeps
    its rows (``unread``, and ``other_cte_read`` with another such query over the same table). Every
    other number moves: one that filters on whether a row was found, directly or through a CASE, or
    joins on its value; the query's rows repeated after its grouping (``cross_joined``), or its
    values unnested into rows by a model that reads it (``unnested_after``); grouped by
    more than the key, by a key computed anew, inner joined, or kept one row per key by a QUALIFY
    that partitions by more; or grouped only now, with its columns named anew or not."""
    base, head, fct, numbers, moves = FILTERED_JOINS[case]
    base, head = base.replace('WHERE', ''), head.replace('WHERE', 'where present = 1 ')
    fct += 'group by active\n'
    seeds = {'raw_groups': GROUPS, 'raw_att': ATTENDANCE, 'raw_tags': TAGS}
    before = _duck(tmp_path, seeds, {'base_groups': base}, fct)
    after = _duck(tmp_path, seeds, {'base_groups': head}, fct)
    moved = {
        name
        for i, name in numbers
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert moved == ({name for _, name in numbers} if moves else set())
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {'models/base_groups.sql': base, 'models/fct.sql': fct}
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


GROUPS_ALIKE = 'id,active,w\n1,yes,10\n2,yes,10\n3,no,30\n'
ABSENT = 'parent_id,day,present\n1,2026-01-01,0\n2,2026-01-02,0\n3,2026-01-05,1\n'
TWICE_A_DAY = (
    'parent_id,day,present\n1,2026-01-01,1\n1,2026-01-02,0\n2,2026-01-02,1\n2,2026-01-03,0\n3,2026-01-05,1\n'
)
CODED_GROUPS = 'id,code,active,w\n1,a,yes,10\n2,b,yes,20\n3,c,no,30\n'
CODED_ATTENDANCE = 'code,day,present\na,2026-01-01,1\nA,2026-01-02,0\nb,2026-01-02,1\nc,2026-01-05,1\n'
_JOINED = "from {{ ref('raw_groups') }} g left join last_days l on l.parent_id = g.id"
_LAST = f'with last_days as ({LAST_DAYS})\n'
_PLAIN_HEAD = f'{_LAST}select g.id, g.active, g.w, l.last_day {_JOINED}\n'
_ALIKE = {'raw_groups': GROUPS_ALIKE, 'raw_att': ABSENT}
_TWICE_DAILY = {'raw_groups': GROUPS, 'raw_att': TWICE_A_DAY}


def _set(tail: str) -> str:
    return f'{_LAST}select g.active, g.w, l.last_day {_JOINED}\n{tail}\n'


# Each case: the seeds, the model as it was and as it is (``WHERE`` where the filter goes), and
# whether the numbers over it move in DuckDB. The join keeps each row once only when nothing after
# it merges or matches rows (a set operation other than UNION ALL, in the query, a CTE that reads
# it or a query that reads it as a subquery), its ON compares the keys as they are, and it kept each
# row once at the base too, as the base's SQL shows.
UNKEYED_JOINS: dict[str, tuple[dict[str, str], str, str, bool]] = {
    'union': (_ALIKE, _set("union select 'zz', 0, null"), _set("union select 'zz', 0, null"), True),
    'union_all': (
        _ALIKE,
        _set("union all select 'zz', 0, null"),
        _set("union all select 'zz', 0, null"),
        False,
    ),
    'except': (_ALIKE, _set("except select 'yes', 10, null"), _set("except select 'yes', 10, null"), True),
    'intersect': (
        _ALIKE,
        _set("intersect select active, w, null from {{ ref('raw_groups') }}"),
        _set("intersect select active, w, null from {{ ref('raw_groups') }}"),
        True,
    ),
    'intersect_all': (
        _ALIKE,
        _set("intersect all select active, w, null from {{ ref('raw_groups') }}"),
        _set("intersect all select active, w, null from {{ ref('raw_groups') }}"),
        True,
    ),
    'union_in_a_cte': (
        _ALIKE,
        f'{_LAST.rstrip()[:-1]}), u as (select g.active, g.w, l.last_day {_JOINED} '
        "union select 'zz', 0, null)\nselect active, w, last_day from u\n",
        f'{_LAST.rstrip()[:-1]}), u as (select g.active, g.w, l.last_day {_JOINED} '
        "union select 'zz', 0, null)\nselect active, w, last_day from u\n",
        True,
    ),
    'union_after_a_subquery': (
        _ALIKE,
        "select g.active, g.w, l.last_day from {{ ref('raw_groups') }} g left join "
        f"({LAST_DAYS}) l on l.parent_id = g.id union select 'zz', 0, null\n",
        "select g.active, g.w, l.last_day from {{ ref('raw_groups') }} g left join "
        f"({LAST_DAYS}) l on l.parent_id = g.id union select 'zz', 0, null\n",
        True,
    ),
    'collated': (
        {'raw_groups': CODED_GROUPS, 'raw_att': CODED_ATTENDANCE},
        "with last_days as (select code, max(day) as last_day from {{ ref('raw_att') }} WHERE group by code)\n"
        "select g.id, g.active, g.w, l.last_day from {{ ref('raw_groups') }} g "
        'left join last_days l on l.code = g.code collate nocase\n',
        "with last_days as (select code, max(day) as last_day from {{ ref('raw_att') }} WHERE group by code)\n"
        "select g.id, g.active, g.w, l.last_day from {{ ref('raw_groups') }} g "
        'left join last_days l on l.code = g.code collate nocase\n',
        True,
    ),
    'cast_alike_to_text': (
        _ALIKE,
        _PLAIN_HEAD.replace('l.parent_id = g.id', 'l.parent_id::varchar = g.id::varchar'),
        _PLAIN_HEAD.replace('l.parent_id = g.id', 'l.parent_id::varchar = g.id::varchar'),
        False,
    ),
    'base_union_all': (
        _ALIKE,
        f'with last_days as ({LAST_DAYS} union all {LAST_DAYS})\nselect g.id, g.active, g.w, l.last_day {_JOINED}\n',
        _PLAIN_HEAD,
        True,
    ),
    'base_union_all_of_a_row': (
        _ALIKE,
        _PLAIN_HEAD.replace('group by parent_id', "group by parent_id union all select 1, date '2026-01-09'"),
        _PLAIN_HEAD,
        True,
    ),
    'base_unnested': (
        _ALIKE,
        _PLAIN_HEAD.replace('max(day) as last_day', 'max(day) as last_day, unnest([1, 2]) as n'),
        _PLAIN_HEAD,
        True,
    ),
    'base_unnested_aggregate': (
        _TWICE_DAILY,
        _PLAIN_HEAD.replace('max(day) as last_day', 'max(day) as last_day, unnest(list(present)) as p'),
        _PLAIN_HEAD,
        True,
    ),
    'base_unnested_outside': (
        _ALIKE,
        _PLAIN_HEAD.replace('l.last_day from', 'l.last_day, unnest([1, 2]) as k from'),
        _PLAIN_HEAD,
        True,
    ),
    'base_more_keys': (
        _TWICE_DAILY,
        _PLAIN_HEAD.replace('group by parent_id', 'group by parent_id, present'),
        _PLAIN_HEAD,
        True,
    ),
    'base_rollup': (
        _TWICE_DAILY,
        _PLAIN_HEAD.replace('group by parent_id', 'group by rollup (parent_id, present)'),
        _PLAIN_HEAD,
        True,
    ),
    'base_first_rows': (
        _TWICE_DAILY,
        _PLAIN_HEAD.replace(
            "select parent_id, max(day) as last_day from {{ ref('raw_att') }} WHERE group by parent_id",
            "select distinct on (parent_id, present) parent_id, day as last_day from {{ ref('raw_att') }} "
            'order by parent_id, present, day',
        ),
        _PLAIN_HEAD,
        True,
    ),
    'base_joined_raw': (
        _TWICE_DAILY,
        _PLAIN_HEAD.replace(
            _JOINED, f"{_JOINED} left join {{{{ ref('raw_att') }}}} a2 on a2.parent_id = g.id"
        ),
        _PLAIN_HEAD,
        True,
    ),
}


@pytest.mark.parametrize('case', list(UNKEYED_JOINS))
def test_a_left_joined_grouping_keeps_the_rows_only_when_nothing_merges_them(
    tmp_path: Path, case: str
) -> None:
    """A filter added in a query a model left joins, grouped by the columns the join reads of it,
    changes the numbers that read none of its columns when the rows the join keeps are merged or
    matched after it, by a UNION that removes duplicates (in the model, in a CTE that reads the
    join or after a subquery it is in), an EXCEPT or an INTERSECT, ALL or not: the join's values
    decide which rows are alike. A UNION ALL keeps each (``union_all``). So it does when the ON
    compares the key under a collation, which can match two keys of the grouping; a cast to text on
    both sides keeps each key apart (``cast_alike_to_text``). And so it does when the join may have
    repeated rows at the base, whatever the text of its grouping and ON: a UNION ALL or an UNNEST in
    the query, an UNNEST beside it, a grouping by more or by a ROLLUP, a first row kept by more, or
    another join to the raw rows."""
    seeds, base, head, moves = UNKEYED_JOINS[case]
    base, head = base.replace('WHERE ', ''), head.replace('WHERE', 'where present = 1')
    fct = GROUP_COUNTS + 'group by active\n'
    before = _duck(tmp_path, seeds, {'base_groups': base}, fct)
    after = _duck(tmp_path, seeds, {'base_groups': head}, fct)
    moved = {
        name
        for i, name in COUNTED
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert bool(moved) == moves, moved
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {'models/base_groups.sql': base, 'models/fct.sql': fct}
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


def test_a_join_kept_once_at_the_base_is_one_the_base_sql_records() -> None:
    """A left join that keeps each row once at the head kept them at the base only when the base's
    SQL recorded the same join, grouped and joined by the same conditions, and selected no
    set-returning function: a grouping and ON that read alike can be of a query that repeats its
    keys. A model the change does not alter was written as it is."""
    from konstruct.analysis.review import _Head, _keyed_before
    from konstruct.core.graph import Node
    from konstruct.core.sql import analyse

    def statement(cte: str, tail: str = '') -> Any:
        sql = f'with t as ({cte}) select c.id, t.total{tail} from c left join t on t.customer_id = c.id'
        schema = {'o': {'customer_id': 'int', 'amount': 'int'}, 'c': {'id': 'int'}}
        return analyse(sql, dialect='duckdb', schema=schema)[0]

    grouped = 'select customer_id, sum(amount) as total from o group by customer_id'
    now = statement(grouped.replace(' group', ' where amount > 0 group'))
    [join] = now.keyed_joins
    owner = Node('model.shop.m', 'model', 'm', attrs={'conditions': now.conditions})
    pinner: Any = None

    def kept(before: Any, changed: bool = True) -> bool:
        return _keyed_before(owner, join, _Head(pinner, frozenset(), {owner.id: before} if changed else {}))

    assert kept(statement(grouped))
    assert kept(None, changed=False)
    assert not kept(None)
    assert not kept(statement(f'{grouped} union all {grouped}'))
    assert not kept(statement(grouped.replace('by customer_id', 'by customer_id, amount')))
    assert not kept(statement(grouped, ', unnest([1, 2]) as k'))
    assert not _keyed_before(
        owner, None, _Head(pinner, frozenset(), {owner.id: statement(grouped, ', unnest([1, 2]) as k')})
    )


CUSTOMERS = 'id,region\n1,north\n2,north\n3,south\n'
CUSTOMER_ORDERS = 'id,customer_id,amount,latest\n1,1,10,0\n2,1,20,1\n3,2,30,1\n4,3,40,1\n'
BY_REGION = (
    "select c.region, count(*) as n_customers, sum(c.id) as id_sum from {{ ref('raw_customers') }} c "
    'JOIN group by c.region\n'
)
ORDERS_JOINED = "left join {{ ref('raw_orders') }} o on o.customer_id = c.id "
REGION_COUNTED = ((1, 'n customers by region (fct)'), (2, 'id sum by region (fct)'))


def _tested(kind: str, name: str, column: str) -> str:
    return f'version: 2\n{kind}:\n  - name: {name}\n    columns:\n      - name: {column}\n        data_tests: [unique]\n'


# Each case: a model, its SQL and the unique test on it (or on a seed), and the relation the
# head's left join reads: uniqueness of a column says nothing of the columns it was computed from,
# nor of the other side of a join.
UNIQUE_JOINS: dict[str, tuple[dict[str, str], str, bool]] = {
    'untested': ({}, "{{ ref('raw_orders') }}", True),
    'grouped_downstream': (
        {
            'models/cust_ltv.sql': "select customer_id, sum(amount) as ltv from {{ ref('raw_orders') }} group by 1",
            'models/schema.yml': _tested('models', 'cust_ltv', 'customer_id'),
        },
        "{{ ref('raw_orders') }}",
        True,
    ),
    'filtered_downstream': (
        {
            'models/latest.sql': "select customer_id, amount from {{ ref('raw_orders') }} where latest = 1",
            'models/schema.yml': _tested('models', 'latest', 'customer_id'),
        },
        "{{ ref('raw_orders') }}",
        True,
    ),
    'distinct_downstream': (
        {
            'models/buyers.sql': "select distinct customer_id from {{ ref('raw_orders') }}",
            'models/schema.yml': _tested('models', 'buyers', 'customer_id'),
        },
        "{{ ref('raw_orders') }}",
        True,
    ),
    'inner_joined_downstream': (
        {
            'models/joined.sql': "select o.customer_id, o.amount from {{ ref('raw_orders') }} o "
            "join {{ ref('raw_customers') }} c on c.id = o.customer_id and o.latest = 1",
            'models/schema.yml': _tested('models', 'joined', 'customer_id'),
        },
        "{{ ref('raw_orders') }}",
        True,
    ),
    'other_side': (
        {'seeds/schema.yml': _tested('seeds', 'raw_customers', 'id')},
        "{{ ref('raw_orders') }}",
        True,
    ),
    'joined_side': (
        {
            'models/cust_ltv.sql': "select customer_id, sum(amount) as ltv from {{ ref('raw_orders') }} group by 1",
            'models/schema.yml': _tested('models', 'cust_ltv', 'customer_id'),
        },
        "{{ ref('cust_ltv') }}",
        False,
    ),
    'joined_side_passed_on': (
        {
            'models/cust_ltv.sql': "select customer_id, sum(amount) as ltv from {{ ref('raw_orders') }} group by 1",
            'models/stg_ltv.sql': "select customer_id, ltv as amount from {{ ref('cust_ltv') }} where ltv > 0",
            'models/schema.yml': _tested('models', 'cust_ltv', 'customer_id'),
        },
        "{{ ref('stg_ltv') }}",
        False,
    ),
}


@pytest.mark.parametrize('case', list(UNIQUE_JOINS))
def test_a_left_join_keeps_the_rows_only_when_the_joined_side_is_unique(tmp_path: Path, case: str) -> None:
    """A left join the change adds keeps each row once only when each column the ON sets equal of
    the joined relation is unique: tested so, or passed on unchanged from such a column through
    models that keep each of their rows at most once (``joined_side_passed_on``). A unique test on
    a model downstream of the joined relation, grouped, filtered, made distinct or inner joined,
    says nothing of the relation it reads, and one on the other side of the ON says nothing of the
    rows the join repeats: those numbers move."""
    extra, joined, moves = UNIQUE_JOINS[case]
    seeds = {'raw_customers': CUSTOMERS, 'raw_orders': CUSTOMER_ORDERS}
    base, head = (
        BY_REGION.replace('JOIN ', ''),
        BY_REGION.replace('JOIN ', ORDERS_JOINED.replace("{{ ref('raw_orders') }}", joined)),
    )
    models = {
        name.removeprefix('models/').removesuffix('.sql'): sql
        for name, sql in extra.items()
        if name.endswith('.sql')
    }
    before = _duck(tmp_path, seeds, models, base)
    after = _duck(tmp_path, seeds, models, head)
    moved = {
        name
        for i, name in REGION_COUNTED
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert moved == ({name for _, name in REGION_COUNTED} if moves else set())
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()} | extra | {'models/fct.sql': base}
    result = _shop(tmp_path / 'shop', files, {'models/fct.sql': head}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


# Each case: the ON of a left join the change adds to a model unique on customer_id, and whether
# it changes the rows of the model that joins it in DuckDB.
CASE_JOINED: dict[str, tuple[str, bool]] = {
    'a key and a filter': ('c.id = o.customer_id and o.ltv > 25', False),
    # Filters SQL other than DuckDB's does not read: the key is still the ON's own.
    'an integer division': ('c.id = o.customer_id and o.ltv // 1 > 25', False),
    'a list that contains': ('c.id = o.customer_id and [o.ltv] @> [30]', False),
    'lists that overlap': ('c.id = o.customer_id and [o.ltv] && [30, 40]', False),
    # Every row of cust_ltv but the customer's own, where its ltv is over 25: each customer twice.
    'a case holding and': ('case when c.id = o.customer_id and o.ltv > 25 then 0 else 1 end = 1', True),
    # An OR outside brackets binds less tightly than the AND: the key is no longer the ON's own.
    'an or after the and': ("c.id = o.customer_id and o.ltv > 25 or c.region = 'south'", True),
    # A string holding ': ', which is no label, beside an OR that joins every row.
    'a colon in a string': ("'tier: x' = 'tier: x' or c.id = o.customer_id", True),
}


@pytest.mark.parametrize('case', list(CASE_JOINED))
def test_a_left_join_on_a_case_holding_and_is_not_read_as_its_parts(tmp_path: Path, case: str) -> None:
    """The AND inside a CASE is part of one condition: a left join on a CASE that compares the
    columns of a unique key is not a join by that key, and can repeat rows. The ON was split at
    each AND of its text, so ``CASE WHEN c.id = o.customer_id`` read as the key the join sets
    equal, and the review said the join kept every row and changed no row logic, while DuckDB
    returns each customer twice."""
    on, moves = CASE_JOINED[case]
    seeds = {'raw_customers': CUSTOMERS, 'raw_orders': CUSTOMER_ORDERS}
    ltv = "select customer_id, sum(amount) as ltv from {{ ref('raw_orders') }} group by 1"
    base = "select c.id, c.region from {{ ref('raw_customers') }} c\n"
    head = (
        "select c.id, c.region, o.ltv from {{ ref('raw_customers') }} c\n"
        f"left join {{{{ ref('cust_ltv') }}}} o on {on}\n"
    )
    before = _duck(tmp_path, seeds, {'cust_ltv': ltv}, base)
    after = _duck(tmp_path, seeds, {'cust_ltv': ltv}, head)
    assert ([r[:2] for r in after] != before) is moves
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()} | {
        'models/cust_ltv.sql': ltv,
        'models/schema.yml': _tested('models', 'cust_ltv', 'customer_id'),
        'models/report.sql': base,
    }
    result = _shop(tmp_path / 'shop', files, {'models/report.sql': head}).review('main')
    assert [r['relation'] for r in result.rows] == (['report'] if moves else []), result.rows
    assert result.quiet is not moves


# Each case: a dialect, and a filter on the joined side written as only that dialect reads it.
DIALECT_FILTERS = {
    'postgres': "o.name ~ '^a.b'",
    'bigquery': 'o.`ltv value` > 25',
    'duckdb': '[o.customer_id] && [1, 2]',
}


@pytest.mark.parametrize('dialect', list(DIALECT_FILTERS))
def test_the_on_of_a_join_is_read_in_the_dialect_it_is_printed_in(dialect: str) -> None:
    """An ON is printed in its model's dialect, and read in it: a filter beside the key that only
    that dialect reads (PostgreSQL's ``~``, a name BigQuery quotes in backticks, DuckDB's ``&&``
    on lists) leaves the key the ON sets equal, as a split at each AND of its text did. Read in
    sqlglot's own dialect, the ON could not be read and was one condition, which set nothing equal.
    A CASE holding AND in that dialect is one condition."""
    from konstruct.analysis.review import _condition_key, _conjuncts, _pairs
    from konstruct.core.sql import analyse

    schema = {
        'db.main.customers': {'id': 'int'},
        'db.main.cust_ltv': {'customer_id': 'int', 'name': 'text', 'ltv value': 'int'},
    }

    def on(condition: str) -> str:
        [statement] = analyse(
            f'select c.id from customers c left join cust_ltv o on {condition}',
            dialect=dialect,
            schema=schema,
            default_catalog='db',
            default_db='main',
        )
        return next(c for c in statement.conditions if c.startswith('LEFT JOIN ON: ')).partition(': ')[2]

    filtered = DIALECT_FILTERS[dialect]
    plain = on(f'o.customer_id = c.id and {filtered}')
    assert _conjuncts(plain) == tuple(plain.split(' AND ')) and len(plain.split(' AND ')) == 2
    assert _pairs(plain) == [['db.main.cust_ltv.customer_id', 'db.main.customers.id']]
    # The same join with its conditions, and the sides of its key, the other way round.
    key, other = plain.split(' AND ')
    turned = ' = '.join(reversed(key.split(' = ')))
    assert _condition_key(f'LEFT JOIN ON: {plain}') == _condition_key(f'LEFT JOIN ON: {other} AND {turned}')
    cased = on(f'case when c.id = o.customer_id and {filtered} then 0 else 1 end = 1')
    assert _conjuncts(cased) == (cased,) and _pairs(cased) == []


def test_an_on_holding_a_colon_or_an_or_sets_only_what_it_sets_equal() -> None:
    """The text of an ON is read whole: a ``': '`` in a string is no label. An OR outside brackets
    makes the whole ON one condition, ``a AND b OR c`` being ``(a AND b) OR c``, which sets nothing
    equal: DuckDB returns 5 rows from 3 for such a left join."""
    from konstruct.analysis.review import _collated_on, _conjuncts, _pairs

    assert _pairs("a.id = b.cid AND b.t = 'tier: x'") == [['a.id', 'b.cid'], ['b.t', "'tier: x'"]]
    assert _pairs("b.t = 'tier: x' OR a.id = b.cid") == []
    assert _pairs('a.id = b.cid AND b.v BETWEEN 0 AND 25 OR TRUE') == []
    assert _pairs("a.id = b.cid AND b.k = {'k': 1}") == [['a.id', 'b.cid'], ['b.k', "{'k': 1}"]]
    assert _conjuncts("LEFT JOIN ON: a.id = b.cid AND b.t = 'p: q'") == ('a.id = b.cid', "b.t = 'p: q'")
    assert _collated_on(
        {0: {"LEFT JOIN ON: a.code COLLATE NOCASE = b.code AND b.t = 'p: q'"}}, ['LEFT JOIN ON: x']
    )


PLAIN_GROUPS = "select id, active, w from {{ ref('raw_groups') }}"
UNNESTED_GROUPS = "select id, active, w, unnest([1, 2]) as k from {{ ref('raw_groups') }}"
# Each case: the models as they were and as they are, and the number model. A set-returning
# function a query selects makes rows as a join does, at the model that selects it or one a
# number reads through.
ROWS_MADE: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    'removed_downstream': (
        {'base_groups': PLAIN_GROUPS, 'mid': "select *, unnest([1, 2]) as k from {{ ref('base_groups') }}"},
        {'mid': "select * from {{ ref('base_groups') }}"},
    ),
    'removed_at_the_model': (
        {'base_groups': PLAIN_GROUPS + ', unnest([1, 2]) as k', 'mid': ''},
        {'base_groups': PLAIN_GROUPS},
    ),
    'added_downstream': (
        {'base_groups': PLAIN_GROUPS, 'mid': "select * from {{ ref('base_groups') }}"},
        {'mid': "select *, unnest(range(id)) as k from {{ ref('base_groups') }}"},
    ),
    'unchanged': (
        {'base_groups': PLAIN_GROUPS, 'mid': "select *, unnest([1, 2]) as k from {{ ref('base_groups') }}"},
        {'base_groups': PLAIN_GROUPS.replace(' w ', ' w, w * 2 as w2 ')},
    ),
}


@pytest.mark.parametrize('case', list(ROWS_MADE))
def test_a_set_returning_function_selected_or_not_changes_the_rows(tmp_path: Path, case: str) -> None:
    """A set-returning function in a SELECT (``unnest``) makes several rows of each it reads: added
    or taken away, at the model or at one a number reads through, it changes how many rows every
    number over it is computed from, as a join does (``removed_downstream``, ``removed_at_the_model``,
    ``added_downstream``). One that stays, beside a column added upstream, changes nothing."""
    models, change = ROWS_MADE[case]
    models = {name: sql for name, sql in models.items() if sql}
    reads = 'mid' if 'mid' in models else 'base_groups'
    fct = f"select active, count(*) as group_count, sum(w) as total_w from {{{{ ref('{reads}') }}}} group by active\n"
    seeds = {'raw_groups': GROUPS}
    before = _duck(tmp_path, seeds, models, fct)
    after = _duck(tmp_path, seeds, models | change, fct)
    moved = {
        name
        for i, name in COUNTED
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert moved == (set() if case == 'unchanged' else {name for _, name in COUNTED})
    files = {'seeds/raw_groups.csv': GROUPS, 'models/fct.sql': fct}
    files |= {f'models/{name}.sql': sql for name, sql in models.items()}
    result = _shop(tmp_path / 'shop', files, {f'models/{n}.sql': s for n, s in change.items()}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


CODED = 'code,day,present\na,2026-01-01,1\nA,2026-01-02,0\nb,2026-01-02,1\n1,2026-01-03,1\n01,2026-01-04,1\n'
NUMBERED_GROUPS = 'id,code,active,w\n1,a,yes,10\n2,b,yes,20\n3,c,no,30\n'
# Each case: the ON of a left join the change adds to a query grouped by ``code``, and whether the
# numbers over it move in DuckDB.
JOINED_BY: dict[str, tuple[str, bool]] = {
    'as_they_are': ('l.code = g.code', False),
    'both_as_text': ('cast(l.code as varchar) = cast(g.code as varchar)', False),
    'collated': ('l.code = g.code collate nocase', True),
    'cast_to_a_number': ("cast(l.code as int) = g.id and l.code not in ('a', 'A', 'b')", True),
}


@pytest.mark.parametrize('case', list(JOINED_BY))
def test_a_left_join_to_a_grouping_compared_otherwise_can_repeat_rows(tmp_path: Path, case: str) -> None:
    """A left join the change adds to a query grouped by the column its ON reads keeps every row
    when the ON compares that column as it is, or cast to text on both sides; under a collation
    (``a`` and ``A``) or cast to a number (``1`` and ``01``) two keys of the grouping can match one
    row, and every number over the join moves."""
    on, moves = JOINED_BY[case]
    base = "select g.id, g.code, g.active, g.w from {{ ref('raw_groups') }} g\n"
    head = (
        "with last_days as (select code, max(day) as last_day from {{ ref('raw_att') }} group by code)\n"
        "select g.id, g.code, g.active, g.w, l.last_day from {{ ref('raw_groups') }} g "
        f'left join last_days l on {on}\n'
    )
    seeds = {'raw_groups': NUMBERED_GROUPS, 'raw_att': CODED}
    fct = GROUP_COUNTS + 'group by active\n'
    before = _duck(tmp_path, seeds, {'base_groups': base}, fct)
    after = _duck(tmp_path, seeds, {'base_groups': head}, fct)
    moved = {
        name
        for i, name in COUNTED
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert bool(moved) == moves, moved
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {'models/base_groups.sql': base, 'models/fct.sql': fct}
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


STAGED_NOCASE = "select id, code collate nocase as code, active, w from {{ ref('raw_groups') }}\n"
CODE_DAYS = "select code, max(day) as last_day from {{ ref('raw_att') }} WHERE group by code"


@pytest.mark.parametrize('inside', [False, True])
def test_a_left_join_on_a_key_collated_upstream_can_repeat_rows(tmp_path: Path, inside: bool) -> None:
    """A model upstream that selects its key under a collation (``code collate nocase``) makes a
    join on it, written plainly, match ``a`` and ``A`` of a grouping by code: a left join to the
    grouping the change adds, or a filter it adds inside one, moves every number over the join."""
    joined = (
        f'with last_days as ({CODE_DAYS})\n'
        "select g.id, g.code, g.active, g.w, l.last_day from {{ ref('stg_groups') }} g "
        'left join last_days l on l.code = g.code\n'
    )
    base = (
        joined.replace('WHERE', '')
        if inside
        else "select g.id, g.code, g.active, g.w from {{ ref('stg_groups') }} g\n"
    )
    head = joined.replace('WHERE', 'where present = 1' if inside else '')
    seeds = {'raw_groups': NUMBERED_GROUPS, 'raw_att': CODED}
    fct = GROUP_COUNTS + 'group by active\n'
    before = _duck(tmp_path, seeds, {'stg_groups': STAGED_NOCASE, 'base_groups': base}, fct)
    after = _duck(tmp_path, seeds, {'stg_groups': STAGED_NOCASE, 'base_groups': head}, fct)
    moved = {
        name
        for i, name in COUNTED
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert moved == {name for _, name in COUNTED}, moved
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {'models/stg_groups.sql': STAGED_NOCASE, 'models/base_groups.sql': base, 'models/fct.sql': fct}
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


_MID_COUNTS = (
    "select active, count(*) as group_count, sum(w) as total_w from {{ ref('mid') }} group by active\n"
)
# Each case: the seeds, the models after base_groups (the counts last, reading ``mid``), and whether
# the counts move in DuckDB when base_groups leaves rows out of a query it left joins (``joined``),
# or out of its own rows (``filtered``).
THROUGH_A_MODEL: dict[str, tuple[dict[str, str], str, str, str, bool]] = {
    'passed_on': (_ALIKE, 'joined', "select * from {{ ref('base_groups') }}", _MID_COUNTS, False),
    'filtered_passed_on': (_ALIKE, 'filtered', "select * from {{ ref('base_groups') }}", _MID_COUNTS, True),
    'distinct': (
        _ALIKE,
        'joined',
        "select distinct active, w, last_day from {{ ref('base_groups') }}",
        _MID_COUNTS,
        True,
    ),
    'grouped': (
        _ALIKE,
        'joined',
        "select active, last_day, max(w) as w from {{ ref('base_groups') }} group by active, last_day",
        _MID_COUNTS,
        True,
    ),
    'union': (
        _ALIKE,
        'joined',
        "select active, w, last_day from {{ ref('base_groups') }} union select 'zz' as active, 0 as w, null",
        _MID_COUNTS,
        True,
    ),
    'limited': (
        _ALIKE,
        'joined',
        "select * from {{ ref('base_groups') }} order by last_day nulls last limit 2",
        _MID_COUNTS,
        True,
    ),
    'exists': (
        _ALIKE,
        'joined',
        "select * from {{ ref('base_groups') }} b where exists "
        "(select 1 from {{ ref('raw_att') }} a where a.parent_id = b.id and a.day = b.last_day)",
        _MID_COUNTS,
        True,
    ),
}


@pytest.mark.parametrize('case', list(THROUGH_A_MODEL))
def test_a_count_of_rows_moves_with_the_rows_of_every_model_on_its_way(tmp_path: Path, case: str) -> None:
    """A count of rows (``count(*)``) reads no column, so its rows are all that decide it, and they
    are the rows of every model on its way to source, not only the one it reads: a filter added two
    models up moves it (``filtered_passed_on``). A filter inside a query that model left joins by
    its key leaves the rows as they were while nothing after the join reads its values
    (``passed_on``); a model on the way that merges, keeps or matches rows by them, with a DISTINCT,
    a GROUP BY, a UNION, an ORDER BY with a LIMIT or a correlated EXISTS, moves the count and every
    number over those rows."""
    seeds, where, mid, fct, moves = THROUGH_A_MODEL[case]
    base = _PLAIN_HEAD.replace('WHERE ', '')
    head = (
        _PLAIN_HEAD.replace('WHERE', 'where present = 1') if where == 'joined' else base + 'where g.w > 10\n'
    )
    before = _duck(tmp_path, seeds, {'base_groups': base, 'mid': mid}, fct)
    after = _duck(tmp_path, seeds, {'base_groups': head, 'mid': mid}, fct)
    moved = {
        name
        for i, name in COUNTED
        if sorted((r[0], r[i]) for r in before) != sorted((r[0], r[i]) for r in after)
    }
    assert moved == ({name for _, name in COUNTED} if moves else set()), moved
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {'models/base_groups.sql': base, 'models/mid.sql': mid, 'models/fct.sql': fct}
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert {c.name for c in result.changes if c.name.endswith('(fct)')} == moved, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


LATER_ABSENT = 'parent_id,day,present\n1,2026-01-01,1\n1,2026-01-03,0\n2,2026-01-02,1\n'


@pytest.mark.parametrize(
    ('pick', 'moves'),
    [
        ('first(w order by last_day desc nulls last)', True),
        ('arg_max(w, last_day)', True),
        ('max(w)', False),
    ],
)
def test_a_value_picked_by_a_joined_order_moves_with_the_rows_behind_that_order(
    tmp_path: Path, pick: str, moves: bool
) -> None:
    """A value an aggregate picks by an order (``FIRST(w ORDER BY last_day)``, ``ARG_MAX(w,
    last_day)``) reads the column it is ordered by: a filter inside the left-joined grouping that
    column comes from changes which row is picked, and the total over the picks moves. A maximum of
    the value alone reads none of the grouping, and keeps its rows."""
    base = _PLAIN_HEAD.replace('WHERE ', '')
    head = _PLAIN_HEAD.replace('WHERE', 'where present = 1')
    seeds = {'raw_groups': GROUPS, 'raw_att': LATER_ABSENT}
    picks = f"select active, {pick} as top_w from {{{{ ref('base_groups') }}}} group by active\n"
    totals = "select sum(top_w) as total_top_amount from {{ ref('picks') }}\n"
    before = _duck(tmp_path, seeds, {'base_groups': base, 'picks': picks}, totals)
    after = _duck(tmp_path, seeds, {'base_groups': head, 'picks': picks}, totals)
    assert (before != after) == moves, (before, after)
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {'models/base_groups.sql': base, 'models/picks.sql': picks, 'models/totals.sql': totals}
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert [c.name for c in result.changes if not c.name.endswith('(base_groups)')] == (
        ['total top amount (totals)'] if moves else []
    ), [(c.name, c.rows_removed, c.rows_added) for c in result.changes]


LATEST_ORDER = 'qualify row_number() over (partition by customer_id order by id desc) = 1'
TOP_COUNTED = "select count(*) as order_count, sum(amount) as revenue from {{ ref('top') }}"


@pytest.mark.parametrize(
    ('top', 'counted', 'named'),
    [
        # Out of the model with a QUALIFY into the one that reads it: the latest order of each
        # customer that is paid, then the latest order of each customer, if it is paid.
        (
            ("select * from {{ ref('raw_orders') }} where status = 'paid' " + LATEST_ORDER, None),
            ("select * from {{ ref('raw_orders') }} " + LATEST_ORDER, TOP_COUNTED + " where status = 'paid'"),
            ['order count (fct)', 'revenue (fct)'],
        ),
        # Past a LIMIT in the same model: the two largest paid orders, then the paid ones of the two
        # largest.
        (
            (
                "with t as (select * from {{ ref('raw_orders') }} where status = 'paid' "
                'order by amount desc limit 2) select * from t',
                None,
            ),
            (
                "with t as (select * from {{ ref('raw_orders') }} order by amount desc limit 2) "
                "select * from t where status = 'paid'",
                None,
            ),
            ['order count (fct)', 'revenue (fct)'],
        ),
        # Past the window that computes the value summed: each customer's total over paid orders,
        # then over all of them, summed over the paid ones.
        (
            (
                "select *, sum(amount) over (partition by customer_id) as customer_total from {{ ref('raw_orders') }} "
                "where status = 'paid'",
                "select sum(customer_total) as total from {{ ref('top') }}",
            ),
            (
                "select *, sum(amount) over (partition by customer_id) as customer_total from {{ ref('raw_orders') }}",
                "select sum(customer_total) as total from {{ ref('top') }} where status = 'paid'",
            ),
            ['total (fct)'],
        ),
    ],
)
def test_a_filter_moved_across_a_window_or_a_limit_is_said(
    tmp_path: Path, top: tuple[str, str | None], counted: tuple[str, str | None], named: list[str]
) -> None:
    """A filter before a window, a QUALIFY or a LIMIT decides which rows it ranks, counts or keeps,
    and after it only which of those are kept: moved across one, it keeps other rows, so each
    number it decides is named, never a quiet review."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/top.sql': top[0] + '\n',
        'models/fct.sql': (top[1] or TOP_COUNTED) + '\n',
    }
    change = {'models/top.sql': counted[0] + '\n'}
    if counted[1] is not None:
        change['models/fct.sql'] = counted[1] + '\n'
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert sorted(c.name for c in result.changes) == named, [c.name for c in result.changes]
    assert not result.quiet


def test_where_a_filter_stands_against_a_window_counts_only_with_one_at_both_sides() -> None:
    from konstruct.analysis.review import _kept

    ranked = 'QUALIFY: ROW_NUMBER() OVER (PARTITION BY t.c ORDER BY t.d DESC) = 1'
    before = {'rows': ['WHERE BEFORE WINDOW: t.s = 1', ranked], 'formula': 'SUM(t.a)'}
    after = {'rows': ['WHERE: t.s = 1', ranked], 'formula': 'SUM(t.a)'}
    assert not _kept('rows', before, after, 'duckdb', True)
    # A window added to the query keeps the rows the filter before it keeps.
    plain = {'rows': ['WHERE: t.s = 1'], 'formula': 'SUM(t.a)'}
    windowed = {'rows': ['WHERE BEFORE WINDOW: t.s = 1'], 'formula': 'SUM(SUM(t.a) OVER (PARTITION BY t.c))'}
    assert _kept('rows', plain, windowed, 'duckdb', True)
    # A window or a limit the number does not read leaves where the filter stands out of it: a
    # column computed over a window beside the rows, one more window before the one it reads, or a
    # limit in a query that reads other rows.
    lagged = 'WHERE BEFORE WINDOW, WINDOW: t.s = 1'
    assert _kept('rows', before, {**before, 'rows': [lagged, ranked]}, 'duckdb', True)
    assert _kept(
        'rows',
        {'rows': ['WHERE BEFORE LIMIT: t.s = 1', 'LIMIT: 2'], 'formula': 'SUM(t.a)'},
        {'rows': ['WHERE BEFORE WINDOW, LIMIT: t.s = 1', 'LIMIT: 2'], 'formula': 'SUM(t.a)'},
        'duckdb',
        True,
    )
    assert _kept(
        'rows',
        {'rows': ['WHERE: t.s = 1', 'LIMIT: 1'], 'formula': 'SUM(t.a)'},
        {'rows': ['WHERE BEFORE WINDOW: t.s = 1', 'LIMIT: 1'], 'formula': 'SUM(t.a)'},
        'duckdb',
        True,
    )


LAGGED = 'lag(order_date) over (partition by customer_id order by id) as prev_day, '
PAID = "select * from {{ ref('raw_orders') }} where status = 'paid'"
LAGGED_PAID = PAID.replace('select *', 'select ' + LAGGED + '*')
LATEST_OF = 'select * from {{{{ ref({!r}) }}}} ' + LATEST_ORDER
# Each case: the models before the counts (``fct``, last) as they were and the one the change adds
# a column computed over a window to, which moves no number.
WINDOW_COLUMN_ADDED: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    'upstream_of_a_qualify': (
        {'stg': PAID, 'latest': LATEST_OF.format('stg'), 'fct': TOP_COUNTED.replace("'top'", "'latest'")},
        {'stg': LAGGED_PAID},
    ),
    'in_a_cte_before_a_qualify': (
        {
            'latest': f'with s as ({PAID}) select * from s {LATEST_ORDER}',
            'fct': TOP_COUNTED.replace("'top'", "'latest'"),
        },
        {'latest': f'with s as ({LAGGED_PAID}) select * from s {LATEST_ORDER}'},
    ),
    'beside_a_limit_read_elsewhere': (
        {
            'stg': PAID,
            'fct': "with top as (select amount from {{ ref('raw_orders') }} order by amount desc limit 1)\n"
            'select count(*) as order_count, sum(amount) as revenue, (select max(amount) from top) as top_amount '
            "from {{ ref('stg') }}",
        },
        {'stg': LAGGED_PAID},
    ),
    'before_a_limit': (
        {'top': PAID + ' order by amount desc limit 2', 'fct': TOP_COUNTED},
        {'top': LAGGED_PAID + ' order by amount desc limit 2'},
    ),
}


@pytest.mark.parametrize('case', list(WINDOW_COLUMN_ADDED))
def test_a_column_computed_over_a_window_moves_no_filter_across_what_decides_the_rows(
    tmp_path: Path, case: str
) -> None:
    """A filter stands before a window that only computes a column the numbers do not read, which
    decides none of their rows: added beside a QUALIFY or a LIMIT they do read, it moves none of
    them."""
    models, change = WINDOW_COLUMN_ADDED[case]
    seeds = {'raw_orders': ORDERS}
    fct = models['fct']
    views = {name: sql for name, sql in models.items() if name != 'fct'}
    assert _duck(tmp_path, seeds, views, fct) == _duck(tmp_path, seeds, views | change, fct)
    files = {'seeds/raw_orders.csv': ORDERS} | {f'models/{n}.sql': s + '\n' for n, s in models.items()}
    result = _shop(tmp_path / 'shop', files, {f'models/{n}.sql': s + '\n' for n, s in change.items()}).review(
        'main'
    )
    assert [c.name for c in result.changes if c.name.endswith('(fct)')] == [], [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


COLLATED_ATTENDANCE = "select code collate nocase as code, day, present from {{ ref('raw_att') }}\n"


@pytest.mark.parametrize('inside', [False, True])
def test_a_grouping_unique_under_its_own_collation_keeps_every_row(tmp_path: Path, inside: bool) -> None:
    """A grouping by a key a model upstream of it collates (``code collate nocase``) has one row per
    key under that collation, which the join compares by: a left join to it, or a filter inside one,
    keeps every row of the numbers over the join."""
    joined = (
        "with last_days as (select code, max(day) as last_day from {{ ref('stg_att') }} WHERE group by code)\n"
        "select g.id, g.code, g.active, g.w, l.last_day from {{ ref('raw_groups') }} g "
        'left join last_days l on l.code = g.code\n'
    )
    base = (
        joined.replace('WHERE', '')
        if inside
        else "select g.id, g.code, g.active, g.w from {{ ref('raw_groups') }} g\n"
    )
    head = joined.replace('WHERE', 'where present = 1' if inside else '')
    seeds = {'raw_groups': NUMBERED_GROUPS, 'raw_att': CODED}
    fct = GROUP_COUNTS + 'group by active\n'
    staged = {'stg_att': COLLATED_ATTENDANCE}
    assert _duck(tmp_path, seeds, staged | {'base_groups': base}, fct) == _duck(
        tmp_path, seeds, staged | {'base_groups': head}, fct
    )
    files = {f'seeds/{name}.csv': text for name, text in seeds.items()}
    files |= {
        'models/stg_att.sql': COLLATED_ATTENDANCE,
        'models/base_groups.sql': base,
        'models/fct.sql': fct,
    }
    result = _shop(tmp_path / 'shop', files, {'models/base_groups.sql': head}).review('main')
    assert [c.name for c in result.changes if c.name.endswith('(fct)')] == [], [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


RANKED = 'row_number() over (partition by customer_id order by id desc) as rn'
# Each case: the models before the counts as they were and the change, which moves a filter out of
# the query of the window that decides the counts' rows into a later one that adds a window they do
# not read: the window that decides them sees other rows.
PAST_THE_DECIDING_WINDOW: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    'read_by_a_later_filter': (
        {
            'ranked': f"select *, {RANKED} from {{{{ ref('raw_orders') }}}} where status = 'paid'",
            'totals': "select *, sum(amount) over () as grand from {{ ref('ranked') }}",
            'fct': TOP_COUNTED.replace("'top'", "'totals'") + ' where rn = 1',
        },
        {
            'ranked': f"select *, {RANKED} from {{{{ ref('raw_orders') }}}}",
            'totals': "select *, sum(amount) over () as grand from {{ ref('ranked') }} where status = 'paid'",
        },
    ),
    'a_qualify': (
        {
            'latest': PAID + ' ' + LATEST_ORDER,
            'w': "select *, avg(amount) over () as average from {{ ref('latest') }}",
            'fct': TOP_COUNTED.replace("'top'", "'w'"),
        },
        {
            'latest': "select * from {{ ref('raw_orders') }} " + LATEST_ORDER,
            'w': "select *, avg(amount) over () as average from {{ ref('latest') }} where status = 'paid'",
        },
    ),
}


@pytest.mark.parametrize('case', list(PAST_THE_DECIDING_WINDOW))
def test_a_filter_moved_past_the_window_that_decides_the_rows_is_said_beside_another(
    tmp_path: Path, case: str
) -> None:
    """A window the counts do not read, after the one that decides their rows, does not hide a
    filter moved from before the deciding window to after it: both numbers are named."""
    models, change = PAST_THE_DECIDING_WINDOW[case]
    seeds = {'raw_orders': ORDERS}
    fct = models['fct']
    views = {name: sql for name, sql in models.items() if name != 'fct'}
    assert _duck(tmp_path, seeds, views, fct) != _duck(tmp_path, seeds, views | change, fct)
    files = {'seeds/raw_orders.csv': ORDERS} | {f'models/{n}.sql': s + '\n' for n, s in models.items()}
    result = _shop(tmp_path / 'shop', files, {f'models/{n}.sql': s + '\n' for n, s in change.items()}).review(
        'main'
    )
    assert sorted(c.name for c in result.changes if c.name.endswith('(fct)')) == [
        'order count (fct)',
        'revenue (fct)',
    ], [(c.name, c.rows_removed, c.rows_added) for c in result.changes]


NAMED_WINDOW = 'window w as (partition by customer_id order by id desc)'
# Each case: the models before the number as they were, the change, which moves a filter out of
# the query of a window named in a WINDOW clause (printed ``OVER w``, with no parenthesis) into the
# number's own query, and the numbers it moves.
PAST_A_NAMED_WINDOW: dict[str, tuple[dict[str, str], dict[str, str], list[str]]] = {
    'read_by_its_formula': (
        {
            'ranked': f"select *, lag(amount) over w as prev from {{{{ ref('raw_orders') }}}} "
            f"where status = 'paid' {NAMED_WINDOW}",
            'fct': "select sum(prev) as prev_total from {{ ref('ranked') }}",
        },
        {
            'ranked': f"select *, lag(amount) over w as prev from {{{{ ref('raw_orders') }}}} {NAMED_WINDOW}",
            'fct': "select sum(prev) as prev_total from {{ ref('ranked') }} where status = 'paid'",
        },
        ['prev total (fct)'],
    ),
    'read_by_its_filter': (
        {
            'ranked': f"select *, row_number() over w as rn from {{{{ ref('raw_orders') }}}} "
            f"where status = 'paid' {NAMED_WINDOW}",
            'fct': TOP_COUNTED.replace("'top'", "'ranked'") + ' where rn = 1',
        },
        {
            'ranked': f"select *, row_number() over w as rn from {{{{ ref('raw_orders') }}}} {NAMED_WINDOW}",
            'fct': TOP_COUNTED.replace("'top'", "'ranked'") + " where rn = 1 and status = 'paid'",
        },
        ['order count (fct)', 'revenue (fct)'],
    ),
}


@pytest.mark.parametrize('case', list(PAST_A_NAMED_WINDOW))
def test_a_filter_moved_past_a_named_window_is_said(tmp_path: Path, case: str) -> None:
    """A window named in a WINDOW clause decides the rows as one written in place does: a filter
    moved from before it to after it changes the number."""
    models, change, named = PAST_A_NAMED_WINDOW[case]
    seeds = {'raw_orders': ORDERS}
    views = {name: sql for name, sql in models.items() if name != 'fct'}
    moved = {name: sql for name, sql in change.items() if name != 'fct'}
    assert _duck(tmp_path, seeds, views, models['fct']) != _duck(
        tmp_path, seeds, views | moved, change['fct']
    )
    files = {'seeds/raw_orders.csv': ORDERS} | {f'models/{n}.sql': s + '\n' for n, s in models.items()}
    result = _shop(tmp_path / 'shop', files, {f'models/{n}.sql': s + '\n' for n, s in change.items()}).review(
        'main'
    )
    assert sorted(c.name for c in result.changes if c.name.endswith('(fct)')) == named, [
        (c.name, c.rows_removed, c.rows_added) for c in result.changes
    ]


def test_a_window_is_known_by_what_the_sql_is_not_by_its_text() -> None:
    from konstruct.analysis.review import _windowed

    assert _windowed({'formula': 'SUM(LAG(orders.amount) OVER w)'}, 'duckdb')
    assert _windowed({'rows': ['WHERE: (ROW_NUMBER() OVER w) = 1']}, 'duckdb')
    assert not _windowed({'rows': ["WHERE: orders.note = 'OVER (x'"]}, 'duckdb')
    assert not _windowed({'formula': 'SUM(orders.amount)', 'rows': ['WHERE: orders.status = 1']}, 'duckdb')


def test_many_numbers_past_a_model_unread_leave_the_declared_number_in_the_comment(tmp_path: Path) -> None:
    """Every number computed past a model that could not be read is named, by model, after the
    declared numbers, so a pull request comment still shows the declared number that changes."""
    files = {
        'seeds/raw_orders.csv': ORDERS,
        'models/stg.sql': "select * from {{ ref('raw_orders') }}\n",
        'models/fct_revenue.sql': "select customer_id, sum(amount) as revenue from {{ ref('raw_orders') }} "
        'group by customer_id\n',
        'definitions.yml': 'version: 1\nterms:\n  - name: Revenue\n    definition: Total of order amounts.\n'
        '    status: approved\n    approved: 2026-10-30\n    columns: [fct_revenue.revenue]\n',
    }
    for i in range(60):
        files[f'models/m{i}.sql'] = (
            f'select customer_id, sum(amount) as rev_{i}, count(*) as cnt_{i} '
            f"from {{{{ ref('stg') }}}} where status = 's{i}' group by customer_id\n"
        )
    change = {
        'models/stg.sql': "select * from {{ ref('raw_orders') }} where (\n",
        'models/fct_revenue.sql': files['models/fct_revenue.sql'].replace('sum(amount)', 'sum(amount * 2)'),
    }
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert len(result.unchecked) == 120, len(result.unchecked)
    comment = result.comment()
    assert '**Revenue**' in comment and 'The rest is in the job summary' not in comment, comment[-600:]
    assert comment.index('**Revenue**') < comment.index('120 numbers computed from stg at the head'), comment
    assert comment.count('**Not checked:**') == 2, comment
    assert '120 numbers computed past a model that could not be read were not checked' in result.title()


def test_a_number_set_aside_is_known_by_its_relation_named_in_full() -> None:
    from konstruct.analysis.review import _names_past
    from konstruct.semantics.world_facts import WorldChange

    def change(formula: str) -> WorldChange:
        return WorldChange('metric', 'm', 'changed', {'formula': 'SUM(raw.amount)'}, {'formula': formula})

    past = {'shop.main.mid'}
    assert _names_past(change('SUM(mid.amount)'), past, 'duckdb')
    assert _names_past(change('SUM(main.mid.amount)'), past, 'duckdb')
    assert not _names_past(change('SUM(other.mid.amount)'), past, 'duckdb')
    assert not _names_past(change('SUM(raw.amount)'), past, 'duckdb')


def test_a_condition_before_two_windows_says_them_once() -> None:
    from konstruct.analysis.explain import clause_words

    assert clause_words('WHERE BEFORE WINDOW, WINDOW')[1] == 'before the window functions'
    assert (
        clause_words('WHERE BEFORE WINDOW, LIMIT, WINDOW')[1] == 'before the window functions and the limit'
    )


def test_what_the_review_holds_keeps_its_order() -> None:
    """A field added to the review comes last, so a review built by position is built alike."""
    import dataclasses

    names = [f.name for f in dataclasses.fields(Review)]
    assert names[: names.index('head_commit') + 1] == [
        'base',
        'head',
        'changes',
        'breaking',
        'unread',
        'notes',
        'unreadable',
        'unchecked',
        'rows',
        'warehouse',
        'command',
        'base_commit',
        'head_commit',
    ], names


def test_numbers_past_many_unread_models_leave_a_changed_number_in_the_comment(tmp_path: Path) -> None:
    """Twenty changed models that cannot be read, each read by numbers with a pair of them: the
    numbers past them are collapsed after every number that changes and the engineers' details, so
    a pull request comment cut to its length keeps the number a readable model changes."""
    count = 20
    stg = "select * from {{ ref('raw_orders') }}\n"
    files = {'seeds/raw_orders.csv': ORDERS}
    change = {}
    for i in range(count):
        files[f'models/stg_orders_region_{i}.sql'] = stg
        change[f'models/stg_orders_region_{i}.sql'] = "select * from {{ ref('raw_orders') }} where (\n"
        files[f'models/fct_daily_revenue_by_region_{i}.sql'] = (
            'select a.status, sum(a.amount) as gross_revenue_total, count(*) as order_count_total, '
            'max(b.amount) as largest_order_amount, sum(b.amount) as other_revenue_total, '
            'min(a.amount) as smallest_order, avg(a.amount) as average_order_value '
            f"from {{{{ ref('stg_orders_region_{i}') }}}} a "
            f"join {{{{ ref('stg_orders_region_{(i + 1) % count}') }}}} b on a.id = b.id group by a.status\n"
        )
    files['models/fx.sql'] = (
        "select status, sum(amount) as fx_revenue from {{ ref('raw_orders') }} group by status\n"
    )
    change['models/fx.sql'] = (
        "select status, sum(amount * 2) as fx_revenue from {{ ref('raw_orders') }} "
        "where status = 'paid' group by status\n"
    )
    result = _shop(tmp_path / 'shop', files, change).review('main')
    assert len(result.past_unread) == 120, len(result.past_unread)
    comment = result.comment()
    assert '- **fx revenue** (`fx`): ' in comment, comment[-1500:]
    assert 'For engineers' in comment, comment[-1500:]
    # One line says what was not checked; the numbers by model are collapsed beneath it.
    said = '**Not checked:** 120 numbers computed past a model that could not be read were not checked'
    assert said in result.markdown(), result.markdown()[-3000:]
    assert result.markdown().index('- **fx revenue**') < result.markdown().index(said)
    folded = result.markdown().split(said, 1)[1]
    assert folded.lstrip('.\n').startswith('<details><summary>'), folded[:300]


def test_a_number_past_many_unread_models_names_five_of_them() -> None:
    """The models a number is computed past are named up to five, then counted, so the line that
    says it was not checked stays short enough for a comment to keep."""
    from konstruct.analysis.review import _set_aside, _sides

    unread = [{'relation': f'stg_{i}', 'side': 'head'} for i in range(3000)]
    assert _sides(unread) == (
        'stg_0 at the head, stg_1 at the head, stg_2 at the head, stg_3 at the head, stg_4 at the head '
        'and 2995 more'
    )
    assert _sides(unread[:2]) == 'stg_0 at the head and stg_1 at the head'
    sides = _sides(unread)
    review = Review(
        'main',
        'working tree',
        unchecked=[_set_aside('revenue (fct)', sides)],
        command='c',
        past_unread=[('revenue (fct)', sides, False)],
    )
    assert 'stg_4 at the head and 2995 more' in review.comment(), review.comment()


def _trips(name: str, column: str) -> MeaningChange:
    """A number of the green trips whose rows change as sean-mas/nyc-taxi-congestion-pricing-pipeline#8
    changes them: a date filter moved and two filters on the source file added."""
    return _change(
        name,
        proposed=True,
        fields=['rows'],
        columns=[column],
        headline='is computed over other rows',
        rows_removed=["WHERE: green_trips.lpep_pickup_datetime >= '2025-01-01'"],
        rows_added=[
            "WHERE: TO_DATE(green_trips.source_file, 'YYYY-MM') < '2025-04-01'",
            "WHERE: TO_DATE(green_trips.source_file, 'YYYY-MM') >= '2023-10-01'",
            "WHERE: green_trips.lpep_pickup_datetime >= '2023-10-01'",
        ],
    )


def test_numbers_that_change_for_one_reason_are_listed_under_it_once() -> None:
    """Numbers whose rows change alike are said once, with every condition that changes on a line
    of its own, a condition whose value changed as one line: not one sentence repeated for each
    number with a count of conditions it does not name."""
    changes = [
        _trips('net revenue', 'fct_daily_revenue.net_revenue'),
        _trips('total amount', 'stg_green_trips.total_amount'),
        _trips('is refund', 'stg_green_trips.is_refund'),
    ]
    text = Review('main', 'working tree', changes=changes, command='c').markdown()
    assert (
        '**3 numbers computed in the SQL may change meaning (proposed by Konstruct, check each):**\n\n'
        '- **net revenue** (`fct_daily_revenue`); **total amount** and **is refund** (`stg_green_trips`): '
        'the conditions on their rows change:\n'
        "  - rows now need `green_trips.lpep_pickup_datetime >= '2023-10-01'` "
        "(was `green_trips.lpep_pickup_datetime >= '2025-01-01'`)\n"
        "  - rows now need `TO_DATE(green_trips.source_file, 'YYYY-MM') < '2025-04-01'`\n"
        "  - rows now need `TO_DATE(green_trips.source_file, 'YYYY-MM') >= '2023-10-01'`\n\n"
    ) in text
    assert 'more condition' not in text
    alone = Review('main', 'working tree', changes=changes[:1], command='c').markdown()
    assert (
        '- **net revenue** (`fct_daily_revenue`): the conditions on its rows change:\n  - rows now' in alone
    )
    # What the change does is the same in the JSON, number by number.
    assert changes[0].brief().endswith(', and 2 more conditions on its rows change')


def test_numbers_alike_in_one_change_share_one_line() -> None:
    changes = [
        _likely('cost price', 'join'),
        _likely('unit price', 'join'),
        _likely('margin', 'filter'),
    ]
    changes[1].columns = ['dim.unit_price']
    text = Review('main', 'working tree', changes=changes, command='c').markdown()
    assert (
        '- **cost price** (`mart`); **unit price** (`dim`): for each, a join condition changes.\n'
        "- **margin** (`mart`): rows now need `orders.status = 'completed'`.\n"
    ) in text


def _engineers_diff() -> Diff:
    added = [ColumnChange(name, 'added') for name in ('winter', 'trips', 'days')]
    read = ColumnChange('fare_revenue', 'added', impact={'total': 1, 'summary': '1 test downstream.'})
    return Diff(
        'main',
        'working tree',
        files={'models/fct.sql': 'modified', 'models/stg.sql': 'modified'},
        relations=[
            RelationChange('models/fct.sql', 'fct', 'model', 'modified', columns=[*added, read]),
            RelationChange(
                'models/stg.sql',
                'stg',
                'model',
                'modified',
                columns=[ColumnChange('fee', 'added')],
                conditions_added=["WHERE: taxi.raw.green_trips.source_file < '2025-04-01'"],
            ),
        ],
    )


def test_the_engineers_details_collapse_added_columns_and_use_the_models_names() -> None:
    """Columns added with nothing downstream are one line for each relation, every name listed;
    a column with something downstream keeps its row; a relation the warehouse qualifies is named
    as the project names it, the same composed sentences are said once for every number they
    compose, and code in them is shown as code."""
    english = [
        "now: rows are kept only where `TO_DATE(taxi.raw.green_trips.source_file, '\\d{4}')` is less than '2025-04-01'"
    ]
    changes = [
        _change('net revenue', proposed=True, columns=['fct.net_revenue'], english=english),
        _change('total amount', proposed=True, columns=['stg.total_amount'], english=english),
    ]
    review = Review('main', 'working tree', changes=changes, command='c', diff=_engineers_diff())
    review.tables = {'taxi.raw.green_trips'}
    text = review.markdown()
    assert '- 3 columns added to `fct`: `winter`, `trips`, `days`\n- 1 column added to `stg`: `fee`\n' in text
    assert '| `fct.fare_revenue` | added |  | 1 test downstream |' in text
    assert '| added |  |  |' not in text and '`fct.winter`' not in text
    assert "| `stg` rows | condition added | `WHERE: green_trips.source_file < '2025-04-01'` |" in text
    assert (
        '**net revenue** and **total amount**, each composed down to its sources:\n'
        "- now: rows are kept only where `TO_DATE(green_trips.source_file, '\\d{4}')` is less than '2025-04-01'\n"
    ) in text
    assert 'taxi.raw' not in text and text.count('composed down') == 1


_REMOVED = [
    'WHERE: orders.amount >= 1',
    'WHERE: orders.qty >= 1',
    "WHERE: orders.customer_segment_name = 'enterprise_customers'",
]
_ADDED = [
    'WHERE: orders.amount >= 2',
    'WHERE: orders.qty >= 5',
    "WHERE: orders.region_code_identifier IN ('north', 'south', 'east')",
]
_LINES = (
    '  - rows now need `orders.amount >= 2` (was `orders.amount >= 1`)\n'
    '  - rows now need `orders.qty >= 5` (was `orders.qty >= 1`)\n'
    "  - rows now need `orders.region_code_identifier IN ('north', 'south', 'east')`\n"
    "  - rows no longer need `orders.customer_segment_name = 'enterprise_customers'`\n"
)


def _filtered(name: str, removed: list[str], added: list[str]) -> MeaningChange:
    return _change(
        name,
        proposed=True,
        fields=['rows'],
        columns=[f'orders.{name}'],
        headline='is computed over other rows',
        rows_removed=removed,
        rows_added=added,
    )


def test_every_changed_condition_is_listed_or_counted() -> None:
    """Two filters whose values changed are one line each; the filters left, which compare other
    columns, are listed as added and removed, never paired into one that is too long to show and
    then dropped from a list that reads as complete."""
    one = Review('main', 'working tree', changes=[_filtered('revenue', _REMOVED, _ADDED)], command='c')
    assert f'- **revenue** (`orders`): the conditions on its rows change:\n{_LINES}' in one.markdown()
    two = [_filtered('revenue', _REMOVED, _ADDED), _filtered('margin', _REMOVED, _ADDED)]
    text = Review('main', 'working tree', changes=two, command='c').markdown()
    assert f'- **revenue** and **margin** (`orders`): the conditions on their rows change:\n{_LINES}' in text
    row = {
        'relation': 'orders',
        'path': 'models/orders.sql',
        'columns': 3,
        'removed': _REMOVED,
        'added': _ADDED,
    }
    rows = Review('main', 'working tree', rows=[row], command='c').markdown()
    assert (
        '- **Rows:** in `orders` (`models/orders.sql`), the conditions on its rows change; they reach '
        f'3 columns, and no number listed here shows them:\n{_LINES}'
    ) in rows


def test_a_condition_too_long_to_show_is_counted() -> None:
    """A condition too long to show is counted, and the count points to where it is shown whole
    only where the comment holds that: the engineers' details of a number that has them, the
    column-level changes of a review that has them."""
    long = f'WHERE: orders.region_code_identifier IN ({", ".join(repr(f"region_{i}") for i in range(12))})'
    added = [*_ADDED[:2], long]
    change = _filtered('revenue', _REMOVED, added)
    counted = (
        "  - rows no longer need `orders.customer_segment_name = 'enterprise_customers'`\n"
        '  - 1 more condition on its rows changes, too long to show here'
    )
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert f'{counted}\n' in text
    # Composed words that say nothing of its rows do not hold the filter.
    change.english = ['revenue is the sum of orders.amount']
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert f'{counted}\n' in text
    change.english += ['no longer: rows are kept only where x is 1', 'now: rows are kept only where y is 2']
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert f"{counted}; the engineers' details compose it down to its sources\n" in text
    row = {
        'relation': 'orders',
        'path': 'models/orders.sql',
        'columns': 3,
        'removed': _REMOVED,
        'added': added,
    }
    rows = Review('main', 'working tree', rows=[row], command='c').markdown()
    assert f'{counted}\n' in rows
    diff = Diff('main', 'working tree', files={'models/orders.sql': 'modified'})
    rows = Review('main', 'working tree', rows=[row], command='c', diff=diff).markdown()
    assert f'{counted}; the column-level changes show it\n' in rows


def test_numbers_alike_in_a_join_are_said_in_the_plural() -> None:
    removed = ["LEFT JOIN WHERE: o.status = 'x'", 'LEFT JOIN WHERE: o.qty >= 1']
    added = ["LEFT JOIN WHERE: o.status = 'y'", 'LEFT JOIN WHERE: o.qty >= 2']
    two = [_filtered('revenue', removed, added), _filtered('margin', removed, added)]
    text = Review('main', 'working tree', changes=two, command='c').markdown()
    assert "  - the rows they join now need `o.status = 'y'` (was `o.status = 'x'`)\n" in text
    assert 'it joins' not in text
    one = Review('main', 'working tree', changes=two[:1], command='c').markdown()
    assert "  - the rows it joins now need `o.status = 'y'` (was `o.status = 'x'`)\n" in one


def test_numbers_alike_are_grouped_before_the_list_is_cut() -> None:
    """The list holds five lines; numbers that share one take one of them, never split between the
    list and the rest collapsed under it."""
    distinct = [
        _change(f'd{i}', proposed=True, columns=[f'm.d{i}'], headline=f'is now {i}') for i in range(3)
    ]
    alike = [_change(f'a{i}', proposed=True, columns=[f'm.a{i}']) for i in range(4)]
    text = Review('main', 'working tree', changes=[*distinct, *alike], command='c').markdown()
    assert '- **a0**, **a1**, **a2** and **a3** (`m`): each is now b.' in text
    assert 'more, in' not in text


def test_numbers_said_only_vaguely_are_merged_only_when_their_formulas_are_the_same() -> None:
    """``has a new formula`` says nothing of what changed: numbers it is said of share a line only
    when the change does the very same thing to them."""
    nested = 'is now ' + '(' * 5 + 'a' + ')' * 5

    def vague(name: str, after: str) -> MeaningChange:
        return _change(
            name,
            proposed=True,
            columns=[f'm.{name}'],
            headline=nested,
            formula_before='x' * 200,
            formula_after=after * 200,
        )

    text = Review('main', 'working tree', changes=[vague('p', 'y'), vague('q', 'z')], command='c').markdown()
    assert '- **p** (`m`): has a new formula.\n- **q** (`m`): has a new formula.\n' in text
    text = Review('main', 'working tree', changes=[vague('p', 'y'), vague('q', 'y')], command='c').markdown()
    assert '- **p** and **q** (`m`): each has a new formula.\n' in text


def test_relations_are_renamed_only_in_code_outside_its_quoted_strings() -> None:
    """A relation is named as the model names it in code, never inside a quoted string there, and
    an apostrophe in the words before it changes nothing."""
    from konstruct.analysis.review import _local

    tables = {'shop.main.orders'}
    line = (
        "- **customer's total** (`shop.main.orders`): rows now need "
        "`shop.main.orders.code = 'shop.main.orders.x'`"
    )
    assert _local(line, tables) == (
        "- **customer's total** (`orders`): rows now need `orders.code = 'shop.main.orders.x'`"
    )
    words = "- the customer's rows are kept where status is 'shop.main.orders.x'"
    assert _local(words, tables) == words


def test_a_file_path_is_never_renamed() -> None:
    """A file is named by its path, which may hold a relation's qualified name: only the relation
    is named as the model names it."""
    change = _change(
        'revenue', proposed=True, columns=['analytics.daily.revenue'], files=['sql/analytics.daily.sql']
    )
    row = {
        'relation': 'analytics.daily',
        'path': 'analytics.daily.sql',
        'columns': 1,
        'removed': ["WHERE: analytics.daily.status = 'done'"],
        'added': ["WHERE: analytics.daily.status = 'open'"],
    }
    review = Review('main', 'working tree', changes=[change], rows=[row], command='c')
    review.tables = {'analytics.daily'}
    text = review.markdown() + review._full(change)[0] + change.change()
    assert '- **Rows:** in `daily` (`analytics.daily.sql`), rows now need `daily.status' in text
    assert 'sql/daily.sql' not in text and '`daily.sql`' not in text
    assert _named_line('see sql/analytics.daily.sql and analytics.daily/x.sql', review) == (
        'see sql/analytics.daily.sql and analytics.daily/x.sql'
    )


def _named_line(line: str, review: Review) -> str:
    from konstruct.analysis.review import _named

    return _named([line], review.tables, review._paths())[0]


def _sql_repo(root: Path, path: str, before: str, after: str) -> Project:
    """A plain-SQL project in git with ``path`` written ``before`` on main and ``after`` on a
    branch, built."""
    root.mkdir(parents=True)
    (root / '.gitignore').write_text('konstruct-out/\n')
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(before)
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the model', 'Ada', '2026-01-05T10:00:00+00:00')
    git(root, 'checkout', '-q', '-b', 'change')
    (root / path).write_text(after)
    commit(root, 'Change the model', 'Sam', '2026-02-01T10:00:00+00:00')
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


def test_a_relation_is_not_shortened_to_another_tables_name(tmp_path: Path) -> None:
    """``raw.orders`` shortened would read as the model ``orders``: a relation is named by its
    last part only where no other relation, qualified or not, has that name."""
    sql = (
        'CREATE TABLE orders AS SELECT o.id, SUM(o.amount) AS revenue FROM raw.orders AS o '
        "WHERE o.status = '{}' GROUP BY o.id\n"
    )
    project = _sql_repo(tmp_path / 'shop', 'sql/orders.sql', sql.format('done'), sql.format('open'))
    result = project.review('main')
    assert 'raw.orders' not in result.tables
    text = result.markdown()
    assert "`WHERE: raw.orders.status = 'open'`" in text and '`WHERE: orders.status' not in text


_JOIN_BESIDE_FILTERS = (
    ['WHERE: orders.amount >= 1', 'LEFT JOIN ON: orders.id = p.order_id'],
    [
        'WHERE: orders.amount >= 2',
        'WHERE: orders.qty > 3',
    ],
)


def test_a_join_or_grouping_that_changes_beside_filters_is_counted() -> None:
    """Every condition that changes is shown or counted, a join or a grouping too."""
    removed, added = _JOIN_BESIDE_FILTERS
    lines = (
        '  - rows now need `orders.amount >= 2` (was `orders.amount >= 1`)\n'
        '  - rows now need `orders.qty > 3`\n'
        '  - a join condition changes\n'
    )
    one = Review('main', 'working tree', changes=[_filtered('revenue', removed, added)], command='c')
    assert f'- **revenue** (`orders`): the conditions on its rows change:\n{lines}' in one.markdown()
    row = {
        'relation': 'orders',
        'path': 'models/orders.sql',
        'columns': 3,
        'removed': removed,
        'added': added,
    }
    rows = Review('main', 'working tree', rows=[row], command='c').markdown()
    assert f'and no number listed here shows them:\n{lines}' in rows
    grouped = _filtered('revenue', ['GROUP BY: orders.id'], ['GROUP BY: orders.day', 'WHERE: orders.qty > 3'])
    text = Review('main', 'working tree', changes=[grouped], command='c').markdown()
    assert (
        '- **revenue** (`orders`): the conditions on its rows change:\n'
        '  - rows now need `orders.qty > 3`\n  - what its rows are grouped by changes\n'
    ) in text
    two = [grouped, _filtered('margin', grouped.rows_removed, grouped.rows_added)]
    text = Review('main', 'working tree', changes=two, command='c').markdown()
    assert '  - what their rows are grouped by changes\n' in text


def test_numbers_whose_change_is_only_partly_shown_are_not_merged() -> None:
    """Numbers that share what a line shows but differ in what it holds back are not one change."""
    long = 'WHERE: orders.region_code_identifier IN ({})'
    held = [
        _filtered(
            name,
            ['WHERE: orders.amount >= 1'],
            ['WHERE: orders.amount >= 2', long.format(', '.join(f"'{name}_{i}'" for i in range(12)))],
        )
        for name in ('revenue', 'margin')
    ]
    text = Review('main', 'working tree', changes=held, command='c').markdown()
    assert '**revenue** and **margin**' not in text and text.count('1 more condition') == 2
    formula = _filtered('revenue', ['WHERE: orders.amount >= 1'], ['WHERE: orders.amount >= 2'])
    formula.fields = ['rows', 'formula']
    formula.formula_before, formula.formula_after = 'SUM(orders.amount)', 'SUM(orders.net)'
    plain = _filtered('margin', ['WHERE: orders.amount >= 1'], ['WHERE: orders.amount >= 2'])
    text = Review('main', 'working tree', changes=[formula, plain], command='c').markdown()
    assert '**revenue** and **margin**' not in text
    same = [plain, _filtered('cost', plain.rows_removed, plain.rows_added)]
    text = Review('main', 'working tree', changes=same, command='c').markdown()
    assert '- **margin** and **cost** (`orders`): for each, rows now need' in text


def test_a_backtick_in_a_string_is_not_code_and_a_relation_is_named_one_way() -> None:
    """Composed words quote a value whole, backticks and all; a relation is named one way in a
    comment, so where its name cannot be told from a quoted string, it keeps it everywhere."""
    from konstruct.analysis.review import _named, _spans

    assert _spans("rows are kept only where [c] is 'a`shop.main.orders.c`'") == (
        "rows are kept only where \\[c\\] is 'a\\`shop.main.orders.c\\`'"
    )
    tables = {'shop.main.orders', 'shop.main.items'}
    markdown = (
        "- the customer's rows are kept where the note is 'see shop.main.orders.status'\n"
        '- `shop.main.orders.status = 1` and `shop.main.items.qty > 2`\n'
    )
    assert _named([markdown], tables, set()) == [
        "- the customer's rows are kept where the note is 'see shop.main.orders.status'\n"
        '- `shop.main.orders.status = 1` and `items.qty > 2`\n'
    ]


def test_a_change_to_many_numbers_names_a_few_and_keeps_the_comment() -> None:
    """One filter a staging model adds reaches many numbers: their line names the first few and
    counts the rest, which are listed by model, so the comment keeps its list and its part for
    engineers."""
    many = [
        _change(
            f'n{i}',
            proposed=True,
            fields=['rows'],
            columns=[f'm{i % 9}.n{i}'],
            headline='is computed over other rows',
            rows_added=["WHERE: o.status = 'completed'"],
        )
        for i in range(600)
    ]
    review = Review('main', 'working tree', changes=many, command='c', notes=['a note'])
    body = review.comment()
    listed = [line for line in body.splitlines() if line.startswith('- **')]
    assert len(listed) == 1 and len(listed[0]) < 300
    assert listed[0].endswith(
        ", and 595 more listed below: for each, rows now need `o.status = 'completed'`."
    )
    assert '<details><summary>595 more, in 9 models</summary>' in body
    assert '<summary>For engineers' in body and len(body) > 3000


@pytest.mark.parametrize(
    ('removed', 'added', 'lines'),
    [
        (
            ['GROUP BY: o.e'],
            ['LEFT JOIN ON: o.id = p.id', 'INNER JOIN ON: o.x = q.x', 'GROUP BY: o.d'],
            ['2 join conditions change', 'what its rows are grouped by changes'],
        ),
        (
            [],
            [f'HAVING: SUM(o.amount) > {" + ".join(["1"] * 60)}', 'LEFT JOIN ON: o.id = p.id'],
            ['a condition on its rows changes, too long to show here', 'a join condition changes'],
        ),
    ],
)
def test_every_condition_is_counted_when_no_filter_is_shown(
    removed: list[str], added: list[str], lines: list[str]
) -> None:
    text = Review(
        'main', 'working tree', changes=[_filtered('revenue', removed, added)], command='c'
    ).markdown()
    listed = ''.join(f'  - {line}\n' for line in lines)
    assert f'- **revenue** (`orders`): the conditions on its rows change:\n{listed}' in text


def test_a_formula_and_the_joins_beside_it_are_both_said() -> None:
    change = _filtered('revenue', [], ['LEFT JOIN ON: o.id = p.id', 'LEFT JOIN ON: o.k = p.k'])
    change.fields = ['formula', 'rows']
    change.formula_before, change.formula_after, change.headline = 'SUM(a)', 'SUM(b)', 'is now the sum of b'
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert '- **revenue** (`orders`): is now the sum of b; 2 join conditions change.\n' in text


def test_the_rows_line_counts_joins_and_groupings() -> None:
    def rows(removed: list[str], added: list[str]) -> str:
        row = {'relation': 'o', 'path': 'models/o.sql', 'columns': 2, 'removed': removed, 'added': added}
        return Review('main', 'working tree', rows=[row], command='c').markdown()

    assert '- **Rows:** in `o` (`models/o.sql`), what its rows are grouped by changes; it reaches' in rows(
        ['GROUP BY: o.e'], ['GROUP BY: o.d']
    )
    assert '- **Rows:** in `o` (`models/o.sql`), 2 join conditions change; it reaches' in rows(
        [], ['LEFT JOIN ON: o.id = p.id', 'LEFT JOIN ON: o.k = p.k']
    )


def test_many_numbers_with_many_conditions_are_reviewed_quickly() -> None:
    """Each condition is parsed once and each number's change worked out once, however many
    numbers share it or how many filters change on their rows."""
    from .conftest import cpu_seconds

    removed = [f'WHERE: o.c{i} >= {i}' for i in range(30)]
    added = [f'WHERE: o.c{i} >= {i + 1}' for i in range(30)]
    shared = [_filtered(f'n{i}', removed, added) for i in range(200)]
    own = [
        _filtered(
            f'k{n}',
            [f'WHERE: o.c{i} >= {n}' for i in range(15)],
            [f'WHERE: o.c{i} >= {n + 1}' for i in range(15)],
        )
        for n in range(400)
    ]
    for changes in (shared, own):
        started = cpu_seconds()
        Review('main', 'working tree', changes=changes, command='c').comment()
        assert cpu_seconds() - started < 5


def test_a_filter_whose_sides_read_alike_shortened_is_said_by_what_differs() -> None:
    change = _filtered(
        'revenue',
        ['WHERE: o.x = (SELECT MAX(y) FROM t)'],
        ['WHERE: o.x = (SELECT MIN(y) FROM t)', 'WHERE: o.z = 1'],
    )
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert '(SELECT ...)` (was `o.x = (SELECT ...)' not in text
    assert '  - rows now need `o.x = (SELECT MIN(y) FROM t)` (was `o.x = (SELECT MAX(y) FROM t)`)\n' in text


def test_numbers_whose_changes_differ_in_kind_are_not_merged() -> None:
    a = _change('a', proposed=True, columns=['m.a'], fields=['formula', 'grain'])
    b = _change('b', proposed=True, columns=['m.b'], fields=['formula'])
    text = Review('main', 'working tree', changes=[a, b], command='c').markdown()
    assert '**a** and **b**' not in text


def test_the_quiet_comment_names_a_relation_one_way() -> None:
    from konstruct.plugins.api import Finding

    diff = Diff(
        'main',
        'working tree',
        files={'models/fct.sql': 'modified'},
        relations=[
            RelationChange(
                'models/fct.sql', 'shop.main.fct', 'model', 'modified', columns=[ColumnChange('a', 'added')]
            )
        ],
    )
    review = Review('main', 'working tree', command='c', diff=diff)
    review.tables = {'shop.main.fct'}
    assert review.quiet
    finding = Finding('missing-test', 'shop.main.fct.a has no test', 'models/fct.sql', 'Add one.')
    body = review.comment(Gate(base='main', findings=[finding]))
    assert '`fct.a`' in body and 'shop.main' not in body


def test_a_name_escaped_or_quoted_in_words_keeps_its_relation_qualified() -> None:
    """Where a relation's name cannot be renamed for certain in words, as an underscore at its
    edge escaped or a quoted string leaves it, it is qualified everywhere; an apostrophe in a word
    quotes nothing."""
    from konstruct.analysis.review import _named

    # The tables a review renames have names no other relation has (shop.main.items is not one).
    tables = {'raw.main._airbyte_raw_users', 'shop.main.orders', 'db.s.items'}
    markdown = (
        f'- rows of {prose("raw.main._airbyte_raw_users")} are read\n'
        "- the customers' rows of shop.main.orders.id, as the dealer's\n"
        "- the team's x 'db.s.items.c3' the team's\n"
        '- `raw.main._airbyte_raw_users.id = shop.main.orders.id + shop.main.items.id + db.s.items.c3`\n'
    )
    assert _named([markdown], tables, set()) == [
        f'- rows of {prose("raw.main._airbyte_raw_users")} are read\n'
        "- the customers' rows of orders.id, as the dealer's\n"
        "- the team's x 'db.s.items.c3' the team's\n"
        '- `raw.main._airbyte_raw_users.id = orders.id + shop.main.items.id + db.s.items.c3`\n'
    ]


def test_a_backtick_in_a_string_in_code_keeps_the_code_whole() -> None:
    from konstruct.analysis.review import _spans

    assert _spans("now: rows where `x = '`'` holds") == "now: rows where `` x = '`' `` holds"


_MARKDOWN_CHARS = [*"`'<>@[]()x ~#:_1&;", 'www.', 'https://', '&#64;', 'GH-']


def _inert(markdown: str) -> list[str]:
    """What in ``markdown`` would read as markdown a repository or the data wrote: HTML, a link or
    image, or a mention, outside code."""
    from markdown_it import MarkdownIt

    parser = MarkdownIt('commonmark').enable('strikethrough').disable('text_join')
    found = []
    for token in parser.parse(markdown):
        if token.type in ('html_block', 'html_inline'):
            found.append(token.type)
        children = token.children or []
        # GitHub joins text and the characters entities and escapes write before it links any.
        joined = ''.join(c.content if c.type in ('text', 'text_special') else '\0' for c in children)
        for child in children:
            if child.type in ('html_inline', 'link_open', 'image', 's_open'):
                found.append(f'{child.type}: {child.content!r}')
            # cmark-gfm strikes through between single tildes too, where no backslash escapes them.
            if child.type == 'text' and '~' in child.content:
                found.append(f'strikethrough: {child.content!r}')
        for name, pattern in _LINKED.items():
            found += [f'{name}: {m[0]!r}' for m in re.finditer(pattern, joined)]
    return found


_LINKED = {
    'mention': r'(?<![\w@])@[A-Za-z0-9]',
    'address': r'[\w.+-]@[A-Za-z0-9]',
    'host': r'www\.',
    'url': r'(?i)(?:https?|ftp)://',
    'reference': r'#\d|\b[Gg][Hh]-\d',
    'emoji': r':[\w+-]+:',
}
"""What GitHub links or marks in the text of a comment (cmark-gfm's autolinks and
strikethrough, and its mentions, references and emoji), once entities and escapes are read."""


def test_composed_words_never_read_as_markdown() -> None:
    """Whatever backticks, quotes, brackets, ``<`` or ``@`` the SQL and the data put in a composed
    sentence, it reads as text and code: never HTML, a link or a mention."""
    import random

    from konstruct.analysis.review import _said, _spans

    model = 'WHERE o.customer_id IN (SELECT "` ``@octocat <img src=x>`" FROM customers WHERE region = \'eu\')'
    shown = [
        _spans(f'now: rows where `{model}` holds'),
        _spans('rows where ` ``<img src=x>` is set'),
        _spans('a ` ` b `@x` c'),
    ]
    picked = random.Random(5)
    for _ in range(3000):
        text = ''.join(picked.choice(_MARKDOWN_CHARS) for _ in range(picked.randint(1, 24)))
        shown.append(_spans(f'now: rows where {text} holds'))
        shown.append(_said(_change('n', plain=[f'was {text}; it is now `{text}`'])))
    for markdown in shown:
        assert _inert(markdown) == [], markdown


def test_a_condition_on_a_subquery_or_moved_is_said_by_what_differs() -> None:
    """Filters that read alike shortened, two clauses with one condition, and one moved to another
    clause are each said for what changed, as the first line says it too, but for the one moved."""

    def listed(removed: list[str], added: list[str]) -> tuple[str, str]:
        review = Review('main', 'working tree', changes=[_filtered('revenue', removed, added)], command='c')
        text = review.markdown()
        return text, text.split('\n', 1)[0]

    sub = "WHERE: orders.customer_id IN (SELECT id FROM customers WHERE region = '{}')"
    text, title = listed([sub.format('eu')], [sub.format('us')])
    said = "rows now need `orders.customer_id IN (SELECT id FROM customers WHERE region = 'us')`"
    assert f'- **revenue** (`orders`): {said}' in text and said in title
    long = (
        "WHERE: orders.customer_id IN (SELECT id FROM customers WHERE region = '{}' AND tier IN (1, 2, 3, 4))"
    )
    text, title = listed([long.format('eu')], [long.format('us')])
    assert "- **revenue** (`orders`): the condition on its rows has `'us'` where it had `'eu'`." in text
    exists = 'WHERE: EXISTS(SELECT 1 FROM p WHERE p.id = o.id AND p.kind = {})'
    text, _ = listed([exists.format(1)], [exists.format(2)])
    assert 'no longer need' not in text and '(SELECT ...)' not in text
    text, _ = listed(['WHERE: NOT o.x IN (1, 2)'], ['WHERE: NOT o.x IN (1, 3)'])
    assert '- **revenue** (`orders`): rows now need `NOT o.x IN (1, 3)` (was `NOT o.x IN (1, 2)`).' in text
    text, _ = listed([], ['WHERE: o.x = 1', 'QUALIFY: o.x = 1'])
    lines = [line for line in text.splitlines() if line.startswith('  - ')]
    assert len(lines) == len(set(lines)) == 2
    before = 'WHERE BEFORE WINDOW: o.x = 1'
    text, title = listed([before], ['QUALIFY: o.x = 1'])
    moved = (
        '`o.x = 1` now applies after the window functions, not to the rows read before the window functions'
    )
    # A filter applied at another step of its model is as often no change as a join is: the
    # first line names it no more than it names a join.
    assert f'- **revenue** (`orders`): {moved}.' in text and moved not in title
    assert listed([before], ['QUALIFY: o.x = 1'])[0] == text
    change = _filtered('revenue', [before], ['QUALIFY: o.x = 1'])
    assert change.certainty() == 2 and _filtered('revenue', [], ['WHERE: o.x = 1']).certainty() == 0
    # A WHERE before no window may read a subquery with window functions, after which it applies
    # already, as a QUALIFY does.
    text, _ = listed(['WHERE: o.x = 1'], ['QUALIFY: o.x = 1'])
    assert '- **revenue** (`orders`): a condition on its rows changes.' in text, text
    # A WHERE with no step after it may stand after a window in a subquery: where it now applies
    # cannot be told, so it is a condition that changes.
    text, _ = listed(['WHERE BEFORE WINDOW: o.x = 1'], ['WHERE: o.x = 1'])
    assert 'too long' not in text and 'now applies' not in text
    assert '- **revenue** (`orders`): a condition on its rows changes.' in text, text


def test_the_engineers_name_a_few_numbers_that_compose_alike() -> None:
    many = [
        _change(
            f'n{i}',
            proposed=True,
            columns=[f'm{i % 9}.n{i}'],
            english=['now: rows are kept only where x is 1'],
        )
        for i in range(600)
    ]
    body = Review('main', 'working tree', changes=many, command='c').comment()
    assert '<summary>For engineers' in body
    composed = next(line for line in body.splitlines() if 'composed down' in line)
    assert len(composed) < 200 and composed.endswith(', and 595 more, each composed down to its sources:')


def test_many_paths_and_long_filters_are_reviewed_quickly() -> None:
    from .conftest import cpu_seconds

    tables = {f'wh.main.t{i}' for i in range(300)}
    paths = [f'models/area{i % 50}/t{i}.sql' for i in range(10000)]
    named = [
        _change(
            f'n{i}',
            proposed=True,
            columns=[f'wh.main.t{i % 300}.n{i}'],
            files=paths[i * 20 : i * 20 + 20],
            english=[f'now: rows of wh.main.t{i % 300} are kept'],
        )
        for i in range(400)
    ]
    long = [
        _filtered(
            f'k{n}',
            [],
            [f'WHERE: o.c{i} IN ({", ".join(repr(f"v{n}_{j}") for j in range(30))})' for i in range(10)],
        )
        for n in range(400)
    ]
    diff = Diff('main', 'working tree', files=dict.fromkeys(paths, 'modified'))
    for changes in (named, long):
        review = Review('main', 'working tree', changes=changes, command='c', diff=diff)
        review.tables = tables
        started = cpu_seconds()
        review.comment()
        assert cpu_seconds() - started < 1.5


def test_what_a_line_counts_is_said_truly() -> None:
    """A count says "more" only beside what is shown, the engineers' details only where they hold
    the sentences, a condition moved to another model is counted, a new grain always said, and no
    SQL longer than the list shows."""
    alone = _filtered('revenue', [], [f'HAVING: SUM(o.amount) > {" + ".join(["1"] * 60)}'])
    text = Review('main', 'working tree', changes=[alone], command='c').markdown()
    assert '- **revenue** (`orders`): a condition on its rows changes, too long to show here.' in text
    alone.english = ['now: groups are kept only where the sum of amount is large']
    text = Review('main', 'working tree', changes=[alone], command='c').markdown()
    assert "too long to show here; the engineers' details compose it down to its sources." in text
    moved = _filtered('revenue', [], ['WHERE: o.x = 1'])
    moved.rows_moved = ['WHERE: o.y = 2']
    text = Review('main', 'working tree', changes=[moved], command='c').markdown()
    assert '  - a condition moves to another model\n' in text
    grain = _change('g', proposed=True, columns=['m.g'], fields=['formula', 'grain'])
    text = Review('main', 'working tree', changes=[grain], command='c').markdown()
    assert '- **g** (`m`): is now b; has a new grain.' in text
    sub = "WHERE: o.x IN (SELECT y FROM t WHERE t.kind = 'alpha' AND t.region IN ('north', 'south', 'east'))"
    text = Review(
        'main',
        'working tree',
        changes=[_filtered('revenue', [sub], [sub.replace('alpha', 'beta')])],
        command='c',
    ).markdown()
    listed = [line for line in text.splitlines() if line.startswith('- **revenue**')]
    assert listed and all(len(span) <= 92 for span in re.findall(r'`[^`]+`', listed[0])), listed


def test_words_with_quotes_that_never_close_are_read_in_linear_time() -> None:
    """Composed words are read once through: however many quotes follow a code span a quote
    leaves open, or an apostrophe in code, reading them takes no longer than their length."""
    from konstruct.analysis.review import _spans

    from .conftest import cpu_seconds

    quotes = "'" * 200
    texts = [
        f'now: rows where `MY_FN(o."o\'clock") = {quotes}` holds',
        f'now: rows where MY_FN(o."o\'clock") = {quotes}',
        f"now: the `o'x` status is one of ({', '.join([chr(39) * 2] * 200)})",
        f'now: rows where `x` is {quotes} and `{quotes}',
    ]
    start = cpu_seconds()
    for text in texts:
        _spans(text)
        Review(
            'main', 'working tree', changes=[_change('n', plain=[text], english=[text])], command='c'
        ).comment()
    assert cpu_seconds() - start < 1.0


def test_an_apostrophe_in_words_leaves_the_code_after_it_code() -> None:
    """An apostrophe inside a word opens no quoted string, so code after it is still code."""
    from konstruct.analysis.review import _spans

    assert _spans("the customer's status is `f(x) = 'a'`") == "the customer's status is `f(x) = 'a'`"
    assert _spans("the customer's `x` and the team's `y`") == "the customer's `x` and the team's `y`"


def test_a_name_quoted_in_backticks_inside_code_keeps_the_code_one_span() -> None:
    """BigQuery quotes a name in backticks (`` orders.`odd col` ``): inside composed code it is
    part of the code, shown in one span with a wider fence."""
    from konstruct.analysis.review import _spans

    assert _spans('rows where `MY_FN(orders.`odd col`)` holds') == (
        'rows where `` MY_FN(orders.`odd col`) `` holds'
    )
    assert _spans('rows where `MY_FN(`odd col`)` and `x` hold') == (
        'rows where `` MY_FN(`odd col`) `` and `x` hold'
    )


def test_an_address_a_strikethrough_or_a_reference_in_prose_does_nothing() -> None:
    """GitHub links an address, a host or a URL after any word character, strikes through text
    between tildes, and links ``#123`` and ``:name:``: none of these, written by a repository or
    the data, does anything in the comment."""
    from konstruct.analysis.review import _unmark

    for value in ['a@b.co', '~x~', '~~x~~', '#123', ':emoji:', 'x_www.evil.com', 'o_https://evil.com']:
        shown = prose(value)
        assert _inert(shown) == [], (value, shown)
        # The words read as they were written, but for a link, which reads as one no longer.
        assert _unmark(shown) == value or '[' in _unmark(shown), (value, shown)


def test_numbers_share_a_line_only_where_their_changed_sql_is_the_same() -> None:
    """A line that shortens a subquery, or says only the part of a filter that changed, leaves
    out what tells two numbers' changes apart: they share a line only where that SQL is the same."""
    sub = "WHERE: o.customer_id IN (SELECT c.id FROM crm.{} AS c WHERE c.region = 'north' AND c.tier IN (1, 2, 3))"
    revenue = _filtered('revenue', [], [sub.format('customers')])
    margin = _filtered('margin', [], [sub.format('prospects')])
    text = Review('main', 'working tree', changes=[revenue, margin], command='c').markdown()
    assert '- **revenue** (`orders`)' in text and '- **margin** (`orders`)' in text, text
    tail = " OR o.region IN ('north', 'south', 'east', 'west', 'centre', 'islands', 'overseas', 'online')"
    amount = _filtered('amount', [f'WHERE: o.amount > 1{tail}'], [f'WHERE: o.amount > 2{tail}'])
    discount = _filtered('discount', [f'WHERE: o.discount > 1{tail}'], [f'WHERE: o.discount > 2{tail}'])
    text = Review('main', 'working tree', changes=[amount, discount], command='c').markdown()
    assert '- **amount** (`orders`)' in text and '- **discount** (`orders`)' in text, text
    same = [_filtered(n, [], [sub.format('customers')]) for n in ('revenue', 'margin')]
    text = Review('main', 'working tree', changes=same, command='c').markdown()
    assert '- **revenue** and **margin** (`orders`): ' in text, text


def test_a_join_that_changes_kind_is_said_once_by_the_rows_it_keeps() -> None:
    """An inner join made a left join keeps its ON: it is one change, said by the rows of no match
    it now keeps, not counted as two join conditions and another condition."""
    on = 'orders.id = payments.order_id'
    inner = (['JOIN ON: ' + on], ['LEFT JOIN ON: ' + on, 'LEFT JOIN: main.raw_payments'])
    text = Review('main', 'working tree', changes=[_filtered('revenue', *inner)], command='c').markdown()
    assert '- **revenue** (`orders`): rows with no match in `raw_payments` are now kept.' in text, text
    left = Review(
        'main', 'working tree', changes=[_filtered('revenue', *inner[::-1])], command='c'
    ).markdown()
    assert 'rows with no match in `raw_payments` are no longer kept.' in left, left
    # A join added beside the one that changed kind is still counted.
    added = (inner[0], [*inner[1], 'JOIN ON: orders.id = refunds.order_id'])
    text = Review('main', 'working tree', changes=[_filtered('revenue', *added)], command='c').markdown()
    assert '  - rows with no match in `raw_payments` are now kept\n  - a join condition changes' in text


def test_an_inner_join_made_a_left_join_is_said_by_the_rows_it_keeps(tmp_path: Path) -> None:
    files = {
        'seeds/raw_orders.csv': 'id,amount\n1,10\n2,20\n',
        'seeds/raw_payments.csv': 'order_id,paid\n1,5\n',
        'models/fct.sql': (
            'select o.id, sum(o.amount) as revenue, sum(p.paid) as paid_total '
            "from {{ ref('raw_orders') }} o inner join {{ ref('raw_payments') }} p on o.id = p.order_id "
            'group by o.id\n'
        ),
    }
    change = {'models/fct.sql': files['models/fct.sql'].replace('inner join', 'left join')}
    text = _shop(tmp_path / 'shop', files, change).review('main').markdown()
    assert 'rows with no match in `raw_payments` are now kept' in text and 'join condition' not in text, text


def test_the_columns_added_are_named_five_at_most() -> None:
    """A new model's columns are one line, five named and the rest counted, so its engineers'
    details stay in the comment."""
    columns = [ColumnChange(f'column_{i}', 'added') for i in range(600)]
    wide = Diff(
        'main',
        'working tree',
        files={'models/wide.sql': 'added'},
        relations=[RelationChange('models/wide.sql', 'wide', 'model', 'added', columns=columns)],
    )
    review = Review(
        'main', 'working tree', changes=[_change('n', proposed=True, columns=['wide.n'])], command='c'
    )
    review.diff = wide
    comment = review.comment()
    names = ', '.join(f'`column_{i}`' for i in range(5))
    assert f'- 600 columns added to `wide`: {names} and 595 more\n' in comment
    assert 'For engineers' in comment and len(comment) < 2000, comment


_LONG = 'WHERE: o.note IN (' + ', '.join(f"'note number {i}'" for i in range(12)) + ')'


def _pointed(columns: int) -> Review:
    """A review whose filters are too long to show, beside column-level changes with ``columns``
    rows."""
    read = [
        ColumnChange(f'column_{i}', 'modified', impact={'total': 1, 'summary': '1 test downstream.'})
        for i in range(columns)
    ]
    diff = Diff(
        'main',
        'working tree',
        files={'models/orders.sql': 'modified'},
        relations=[
            RelationChange(
                'models/orders.sql', 'orders', 'model', 'modified', columns=read, conditions_added=[_LONG]
            )
        ],
    )
    change = _filtered('revenue', [], [_LONG])
    change.english = ["now: rows are kept only where the note is one of 'note number 0', ..."]
    review = Review('main', 'working tree', changes=[change], command='c', diff=diff)
    review.rows = [
        {'relation': 'orders', 'path': 'models/orders.sql', 'columns': 2, 'removed': [], 'added': [_LONG]}
    ]
    return review


def test_a_pointer_to_the_engineers_details_is_said_only_where_the_comment_holds_them() -> None:
    """A filter too long to show points to where a reader finds it only where the comment holds
    that place whole; a comment cut inside the engineers' details points nowhere."""
    whole = _pointed(3).comment()
    assert "the engineers' details compose it down to its sources" in whole, whole
    assert 'the column-level changes show it' in whole, whole
    cut = _pointed(400).comment()
    assert 'The rest is in the job summary' in cut
    assert "the engineers' details compose" not in cut and 'the column-level changes show' not in cut, cut
    assert 'too long to show here' in cut
    # Composed words that hold no condition on its rows do not hold the filter either.
    change = _pointed(3)
    change.changes[0].english = ['it was x; it is now y']
    assert "the engineers' details compose" not in change.comment()


def _many(numbers: int, filters: int, subqueries: bool) -> list[MeaningChange]:
    """``numbers`` numbers, each with ``filters`` filters of its own whose values change, in one
    clause or, with ``subqueries``, across three, each testing a subquery."""
    labels = ('WHERE', 'HAVING', 'QUALIFY') if subqueries else ('WHERE',)

    def condition(i: int, j: int, value: str) -> str:
        tested = f"IN (SELECT id FROM t{j} WHERE t{j}.kind = '{value}')" if subqueries else f'= {value!r}'
        return f'{labels[j % len(labels)]}: o.c{i}_{j} {tested}'

    return [
        _filtered(
            f'n{i}',
            [condition(i, j, 'a') for j in range(filters)],
            [condition(i, j, 'b') for j in range(filters)],
        )
        for i in range(numbers)
    ]


@pytest.mark.parametrize('subqueries', [False, True])
def test_the_comment_takes_time_in_proportion_to_its_numbers(subqueries: bool) -> None:
    """What a change does to each number's rows is worked out once for it, however many numbers
    there are: ten times the numbers take about ten times as long, not more. CPU time of
    Review.comment() for 120 and 1,200 numbers with 30 filters of their own each, the best of
    several runs of each, as a collection of garbage or another process can slow any one run. The
    bound leaves room for a shared runner's noise (15 times was measured once); a cost that grows
    with the square of the numbers takes a hundred times as long."""
    import gc

    from .conftest import cpu_seconds

    def cpu(numbers: int) -> float:
        changes = _many(numbers, 30, subqueries)
        gc.collect()
        start = cpu_seconds()
        Review('main', 'working tree', changes=changes, command='c').comment()
        return cpu_seconds() - start

    small = min(cpu(120) for _ in range(5))
    large = min(cpu(1200) for _ in range(3))
    assert large / small < 25, (large, small)


def test_a_column_compared_with_a_value_is_read_as_its_parse_reads_it() -> None:
    """A filter that compares a column with a value is read from its words, as parsing it reads
    it; anything else is parsed."""
    from konstruct.analysis.review import _COMPARISON, _compares, _tree

    conditions = [
        'WHERE: o.x = 1',
        'WHERE: NOT o.x IN (1, 2)',
        'HAVING: "Order"."Total Amount" >= 10.5',
        "WHERE: o.code LIKE 'a%'",
        "WHERE: o.code ILIKE 'a%'",
        'WHERE: o.x <> 1 + 2',
        "QUALIFY: o.x IN (SELECT id FROM t WHERE t.kind = 'a' AND t.n > 1)",
        "WHERE: o.note = 'a = b AND c'",
        'WHERE: o.x = 1 AND o.y = 2',
        'WHERE: o.x = 1 OR o.y = 2',
        'WHERE: o.x BETWEEN 1 AND 2',
        'WHERE: o.x IS NULL',
        'WHERE: o.x = CASE WHEN o.y = 1 THEN 2 END',
        'WHERE: f(o.x) = 1',
        'WHERE: EXISTS(SELECT 1 FROM t)',
        'WHERE: (o.x = 1)',
    ]
    read = 0
    for condition in conditions:
        found = _compares(condition)
        _tree.cache_clear()
        tree = _tree(condition)
        if _COMPARISON.fullmatch(condition.partition(': ')[2]) is None or found is None:
            continue
        negated = type(tree).__name__ == 'Not'
        tree = tree.this if negated else tree
        assert type(tree).__name__ not in ('And', 'Or'), condition
        read += 1
        assert found == (condition.partition(':')[0], negated, type(tree).__name__, tree.this.sql()), (
            condition
        )
    assert read >= 7


def test_a_filter_before_two_windows_is_said_before_the_window_functions_once() -> None:
    change = _filtered('revenue', ['WHERE BEFORE WINDOW, WINDOW: o.x = 1'], ['QUALIFY: o.x = 1'])
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    said = (
        '`o.x = 1` now applies after the window functions, not to the rows read before the window functions.'
    )
    assert said in text, text


def test_a_number_whose_rows_were_not_checked_never_shares_a_line_with_one_checked_whole() -> None:
    """A number past a model that could not be read is compared by its formula alone: a line it
    shared with a number compared whole would say of both what holds only of the formula."""
    changes = [_change(f'{n} by id (m)', proposed=True, columns=[f'm.{n}']) for n in ('a', 'b', 'c')]
    rows = 'the rows of a by id (m) come through `stg` at the head, which could not be read, so they were not checked'
    review = Review(
        'main',
        'working tree',
        changes=changes,
        unchecked=[rows],
        command='c',
        past_unread=[('a by id (m)', '`stg` at the head', True)],
    )
    text = review.markdown()
    assert '- **b** and **c** (`m`): ' in text, text
    assert not any('**a**' in line and '**b**' in line for line in text.splitlines()), text


_ON = 'orders.id = payments.order_id'
_KINDS = {
    'LEFT': ['LEFT JOIN ON: ' + _ON, 'LEFT JOIN: main.raw_payments'],
    # A pin reads ``a RIGHT JOIN b`` as ``b LEFT JOIN a``: the relation that may find no row.
    'RIGHT': ['RIGHT JOIN ON: ' + _ON, 'LEFT JOIN: main.raw_orders'],
    'FULL': ['FULL JOIN ON: ' + _ON, 'FULL JOIN: main.raw_orders', 'FULL JOIN: main.raw_payments'],
    'INNER': ['JOIN ON: ' + _ON],
}


@pytest.mark.parametrize(
    ('was', 'now', 'kept', 'dropped'),
    [
        ('LEFT', 'FULL', ['raw_orders'], []),
        ('FULL', 'LEFT', [], ['raw_orders']),
        ('RIGHT', 'FULL', ['raw_payments'], []),
        ('FULL', 'INNER', [], ['raw_orders', 'raw_payments']),
        ('INNER', 'FULL', ['raw_orders', 'raw_payments'], []),
        ('LEFT', 'RIGHT', ['raw_orders'], ['raw_payments']),
    ],
)
def test_a_join_that_changes_kind_says_the_rows_of_each_side_once(
    was: str, now: str, kept: list[str], dropped: list[str]
) -> None:
    """A relation that may find no match at both sides keeps its unmatched rows at both: only the
    side whose rows the change keeps or drops is said, and each once."""
    before, after = _KINDS[was], _KINDS[now]
    removed = [c for c in before if c not in after]
    added = [c for c in after if c not in before]
    text = Review(
        'main', 'working tree', changes=[_filtered('revenue', removed, added)], command='c'
    ).markdown()
    said = [line for line in text.splitlines() if 'no match' in line]
    expected = [f'rows with no match in `{r}` are now kept' for r in kept]
    expected += [f'rows with no match in `{r}` are no longer kept' for r in dropped]
    assert sorted(re.findall(r'rows with no match in `\w+` are (?:now|no longer) kept', text)) == sorted(
        expected
    ), text
    assert said and 'join condition' not in text and 'other condition' not in text, text


def test_a_left_join_made_full_is_said_by_the_side_it_now_keeps(tmp_path: Path) -> None:
    files = {
        'seeds/raw_orders.csv': 'id,amount\n1,10\n2,20\n',
        'seeds/raw_payments.csv': 'order_id,paid\n1,5\n3,7\n',
        'models/fct.sql': (
            'select o.id, sum(o.amount) as revenue, sum(p.paid) as paid_total '
            "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p on p.order_id = o.id "
            'group by o.id\n'
        ),
    }
    change = {'models/fct.sql': files['models/fct.sql'].replace('left join', 'full join')}
    text = _shop(tmp_path / 'shop', files, change).review('main').markdown()
    assert 'rows with no match in `raw_orders` are now kept' in text, text
    assert '`raw_payments` are' not in text, text


def test_a_relation_joined_twice_is_said_by_the_join_that_changed(tmp_path: Path) -> None:
    """Two joins of one table are told apart by their ON, never by the reading Konstruct names
    each: the one made an inner join is said, and the other, unchanged, is not."""
    files = {
        'seeds/raw_orders.csv': 'id,amount\n1,10\n2,20\n',
        'seeds/raw_payments.csv': 'order_id,paid,k\n1,5,1\n',
        'models/fct.sql': (
            'select o.id, sum(o.amount) as revenue, sum(p.paid) as paid_total, sum(q.paid) as other '
            "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p on p.order_id = o.id "
            "left join {{ ref('raw_payments') }} q on q.order_id = o.id and q.k = 1 group by o.id\n"
        ),
    }
    change = {'models/fct.sql': files['models/fct.sql'].replace('left join', 'join', 1)}
    text = _shop(tmp_path / 'shop', files, change).review('main').markdown()
    assert not re.search(r'\w#', text), text
    assert 'another model' not in text and 'are now kept' not in text, text
    assert 'the join on `payments.order_id = orders.id` is now an inner join (was a left join)' in text, text


@pytest.mark.timing
def test_a_long_name_in_a_note_is_renamed_in_linear_time() -> None:
    import time

    review = Review(
        'main',
        'working tree',
        changes=[_change('revenue', proposed=True)],
        notes=['a.' * 50_000 + 'b'],
        command='c',
    )
    review.tables = {'shop.main.orders', 'a.a.b'}
    start = time.process_time()
    review.comment()
    assert time.process_time() - start < 1


def test_a_filter_shortened_is_shortened_alike_at_both_sides() -> None:
    """A filter that fits at one side and not the other is shown shortened at both, and a line
    that hides a part that changed is never ranked as one said exactly."""
    sub = 'EXISTS(SELECT 1 AS "1" FROM "payments" WHERE orders.id = payments.order_id AND p.k = {})'
    change = _filtered('revenue', ['WHERE: ' + sub.format(1)], ['WHERE: NOT ' + sub.format(22)])
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert '(was `EXISTS(SELECT 1' not in text, text
    assert '22' in text or change.certainty() != 0, (text, change.certainty())
    assert 'a subquery in it changes too' in text or '22' in text, text


@pytest.mark.parametrize(
    ('entry', 'name'),
    [
        ('LEFT JOIN: `my-proj`.raw.payments', 'payments'),
        ('LEFT JOIN: "Raw"."Pay.ments"', 'Pay.ments'),
        ('LEFT JOIN: main.raw_payments', 'raw_payments'),
    ],
)
def test_a_relation_is_named_by_its_last_part_as_sql_quotes_it(entry: str, name: str) -> None:
    from konstruct.analysis.review import _unique_tables

    inner = (['JOIN ON: ' + _ON], ['LEFT JOIN ON: ' + _ON, entry])
    text = Review('main', 'working tree', changes=[_filtered('revenue', *inner)], command='c').markdown()
    assert f'rows with no match in `{name}` are now kept' in text, text
    assert _unique_tables(['"raw"."pay.ments"', 'shop.main.orders', 'other."pay.ments"']) == {
        'shop.main.orders'
    }
    assert _unique_tables(['`my-proj`.raw.payments', 'shop.main.orders']) == {
        '`my-proj`.raw.payments',
        'shop.main.orders',
    }


def test_a_name_renamed_after_a_colon_reads_as_no_emoji() -> None:
    review = Review(
        'main',
        'working tree',
        changes=[_change('revenue', proposed=True)],
        notes=['see x:shop.main.fire: now', 'GH-123 and gh-7 are fixed'],
        command='c',
    )
    review.tables = {'shop.main.fire'}
    text = review.comment()
    notes = '\n'.join(line for line in text.splitlines() if 'x:' in line or 'GH-' in line)
    assert 'fire:' in notes and 'main' not in notes and _inert(notes) == [], text
    assert _inert(prose('see GH-123')) == []


@pytest.mark.parametrize(
    'words',
    [
        "rows are kept only where `x = 'it\\'s'` holds and `y = 'b'` is 1",
        "rows are kept only where `x = 'a\\'` holds and `y = 'b'` is 1",
        "rows are kept only where `x = 'abc` holds and `y` is 1",
        "rows are kept only where `x = 'a\\\\'` holds and `y` is 1",
    ],
)
def test_a_quote_escaped_or_left_open_keeps_code_and_words_apart(words: str) -> None:
    from konstruct.analysis.review import _spans

    assert _spans(words) == words


_CARD = (
    'select o.id, sum(p.amount) as card_paid '
    "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p "
    "on p.order_id = o.id and p.method = 'card' group by o.id\n"
)
_PAID = {
    'seeds/raw_orders.csv': 'id,amount,status,customer_id\n1,10,paid,1\n2,20,open,1\n',
    'seeds/raw_payments.csv': 'order_id,amount,method,k\n1,5,card,1\n',
}


@pytest.mark.parametrize(
    ('before', 'after', 'said'), [('left join', 'join', 'no longer'), ('join', 'left join', 'now')]
)
def test_a_join_on_several_conditions_that_changes_kind_is_said_once(
    tmp_path: Path, before: str, after: str, said: str
) -> None:
    """An inner join's ON is recorded a condition at a time and an outer join's whole: one join of
    several conditions that changes only its kind is said by the rows it keeps, never counted as
    three join conditions."""
    sql = _CARD.replace('left join', before)
    files = {**_PAID, 'models/fct.sql': sql}
    text = (
        _shop(tmp_path / 'shop', files, {'models/fct.sql': sql.replace(before, after)})
        .review('main')
        .markdown()
    )
    assert f'- **card paid** (`fct`): rows with no match in `raw_payments` are {said} kept.' in text, text
    assert 'join condition' not in text and 'other condition' not in text, text


_JOINED_TWICE = (
    'select o.id, sum(p.amount) as a, sum(q.amount) as b '
    "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p on p.order_id = o.id and p.k = 1 "
    "left join {{ ref('raw_payments') }} q on q.order_id = o.id and q.method = 'card' group by o.id\n"
)


@pytest.mark.parametrize(
    ('before', 'after', 'on', 'kinds'),
    [
        (
            _JOINED_TWICE,
            _JOINED_TWICE.replace('left join', 'join', 1),
            'payments.k = 1',
            ('an inner', 'a left'),
        ),
        (
            _JOINED_TWICE,
            _JOINED_TWICE.replace(
                "left join {{ ref('raw_payments') }} q", "join {{ ref('raw_payments') }} q"
            ),
            "payments.method = 'card'",
            ('an inner', 'a left'),
        ),
        (
            _JOINED_TWICE.replace('left join', 'join', 1),
            _JOINED_TWICE,
            'payments.k = 1',
            ('a left', 'an inner'),
        ),
    ],
)
def test_one_of_two_joins_of_a_relation_on_several_conditions_that_changes_kind_is_said_by_its_on(
    tmp_path: Path, before: str, after: str, on: str, kinds: tuple[str, str]
) -> None:
    files = {**_PAID, 'models/fct.sql': before}
    text = _shop(tmp_path / 'shop', files, {'models/fct.sql': after}).review('main').markdown()
    said = (
        f'the join on `{on} AND payments.order_id = orders.id` is now {kinds[0]} join (was {kinds[1]} join)'
    )
    listed = '\n'.join(line for line in text.splitlines() if line.startswith(('- **', '  - ')))
    assert f'- **a** and **b** (`fct`): for each, {said}.' in listed, text
    assert 'join condition' not in listed and 'other condition' not in listed and 'no match' not in listed, (
        text
    )


def test_a_join_that_changes_kind_and_a_condition_is_counted_once() -> None:
    """The conditions of an inner join that stand in an outer join's ON at the other side are of
    that join: a join that changes its kind is counted once, beside the conditions it gains."""
    removed = ["LEFT JOIN ON: orders.id = payments.order_id AND payments.method = 'card'"]
    added = ['JOIN ON: orders.id = payments.order_id', "JOIN ON: payments.method = 'cash'"]
    text = Review(
        'main', 'working tree', changes=[_filtered('revenue', removed, added)], command='c'
    ).markdown()
    assert '- **revenue** (`orders`): 2 join conditions change.' in text, text
    added.append('JOIN ON: orders.id = refunds.order_id')
    text = Review(
        'main', 'working tree', changes=[_filtered('revenue', removed, added)], command='c'
    ).markdown()
    assert '- **revenue** (`orders`): 3 join conditions change.' in text, text
    either = "(payments.k = 1 OR payments.method = 'card')"
    kind = (
        [f'LEFT JOIN ON: orders.id = payments.order_id AND {either}', 'LEFT JOIN: main.raw_payments'],
        ['JOIN ON: orders.id = payments.order_id', f'JOIN ON: {either[1:-1]}'],
    )
    text = Review('main', 'working tree', changes=[_filtered('revenue', *kind)], command='c').markdown()
    assert '- **revenue** (`orders`): rows with no match in `raw_payments` are no longer kept.' in text, text
    # Its ON alike at both sides, with no relation recorded that may find no match, the join is
    # said by its ON.
    alike = (removed, [*added[:1], "JOIN ON: payments.method = 'card'"])
    text = Review('main', 'working tree', changes=[_filtered('revenue', *alike)], command='c').markdown()
    said = "the join on `orders.id = payments.order_id AND payments.method = 'card'` is now an inner join"
    assert f'- **revenue** (`orders`): {said} (was a left join).' in text, text


_WINDOWED = (
    'select customer_id, sum(running) as running_total from (select customer_id, status, '
    'sum(amount) over (partition by customer_id order by id) as running '
    "from {{ ref('raw_orders') }}{inner}) t{outer} group by customer_id\n"
)
_LIMITED = (
    'select customer_id, sum(amount) as total from (select customer_id, status, amount '
    "from {{ ref('raw_orders') }}{inner} order by id limit 10) t{outer} group by customer_id\n"
)


@pytest.mark.parametrize('model', [_WINDOWED, _LIMITED])
@pytest.mark.parametrize('outward', [True, False])
def test_a_filter_moved_past_a_window_or_a_limit_in_a_subquery_is_never_said_to_be_read_first(
    tmp_path: Path, model: str, outward: bool
) -> None:
    """A WHERE over a subquery stands after the subquery's window functions and limit, which its
    clause does not record: a filter moved there, or back, is a condition that changes, never one
    said to apply to the rows read."""
    where = " where status = 'paid'"
    inside, outside = (
        model.replace('{inner}', where).replace('{outer}', ''),
        model.replace('{inner}', '').replace('{outer}', where),
    )
    before, after = (inside, outside) if outward else (outside, inside)
    files = {**_PAID, 'models/fct.sql': before}
    text = _shop(tmp_path / 'shop', files, {'models/fct.sql': after}).review('main').markdown()
    assert 'now applies' not in text and 'a condition on its rows changes' in text, text


def test_a_name_that_ends_in_a_colon_and_a_word_reads_as_no_emoji() -> None:
    """Konstruct writes a colon after a name: one that ends in ``:fire`` is not read as an emoji."""
    text = Review(
        'main', 'working tree', changes=[_filtered('net:fire', [], ['WHERE: o.x = 1'])], command='c'
    ).comment()
    title = text.split('\n', 1)[0]
    assert title.startswith('### Konstruct: Net:') and _inert(title) == [], text


def test_a_name_holds_no_character_that_reorders_the_text_around_it() -> None:
    """A bidirectional control character in a name (an override or an isolate) would show the
    comment's words in another order than they are."""
    controls = '؜‎‏‪‫‬‭‮⁦⁧⁨⁩'
    name = f'net{controls}revenue'
    change = _filtered(name, [], [f"WHERE: o.status = 'p{controls}aid'"])
    review = Review('main', 'working tree', changes=[change], notes=[f'see {name}'], command='c')
    for text in (review.comment(), review.markdown()):
        assert not set(controls) & set(text) and 'netrevenue' in text, text


@pytest.mark.timing
def test_a_long_name_is_shown_without_its_reading_in_linear_time() -> None:
    import time

    from konstruct.analysis.review import _unlabelled

    start = time.process_time()
    assert _unlabelled('a' * 100_000 + ' x.orders#2.id') == 'a' * 100_000 + ' x.orders.id'
    assert _unlabelled('a$' * 50_000) == 'a$' * 50_000
    assert time.process_time() - start < 1


_RANGED = (
    'select o.id, sum(p.amount) as paid_revenue '
    "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p on o.id = p.order_id and {on} "
    'group by o.id\n'
)


@pytest.mark.parametrize(
    'on',
    [
        'o.amount between p.amount and p.amount + 10',
        "case when p.method = 'card' and p.k = 1 then true else false end",
    ],
)
def test_a_join_whose_on_holds_an_and_of_one_condition_that_changes_kind_is_said_once(
    tmp_path: Path, on: str
) -> None:
    """The AND of a BETWEEN, or one inside a CASE, is part of one condition: a join whose ON holds
    one and that changes only its kind is said by the rows it keeps, never counted as three join
    conditions and another."""
    from konstruct.analysis.review import _conjuncts

    sql = _RANGED.replace('{on}', on)
    files = {**_PAID, 'models/fct.sql': sql}
    text = (
        _shop(tmp_path / 'shop', files, {'models/fct.sql': sql.replace('left join', 'inner join')})
        .review('main')
        .markdown()
    )
    said = '- **paid revenue** (`fct`): rows with no match in `raw_payments` are no longer kept.'
    assert said in text, text
    assert 'join condition' not in text and 'other condition' not in text, text
    assert _conjuncts('JOIN ON: a BETWEEN 1 AND 2 AND b = 1 AND c NOT BETWEEN d AND (e AND f)') == (
        'a BETWEEN 1 AND 2',
        'b = 1',
        'c NOT BETWEEN d AND (e AND f)',
    )
    assert _conjuncts("JOIN ON: CASE WHEN a AND b THEN 1 END = 1 AND c = 'x AND y'") == (
        'CASE WHEN a AND b THEN 1 END = 1',
        "c = 'x AND y'",
    )


def test_a_join_of_a_model_that_changes_only_its_kind_is_said_by_its_on(tmp_path: Path) -> None:
    """A model's rows record an inner join's ON whole, as an outer join's: one that changes only
    its kind is said so, never counted as two join conditions; ONs are compared as the conditions
    they join with AND, in any order."""
    sql = (
        'select o.id, p.amount as paid '
        "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p "
        "on o.id = p.order_id and p.method = 'card'\n"
    )
    files = {**_PAID, 'models/fct.sql': sql}
    text = (
        _shop(tmp_path / 'shop', files, {'models/fct.sql': sql.replace('left join', 'inner join')})
        .review('main')
        .markdown()
    )
    said = (
        '- **Rows:** in `fct` (`models/fct.sql`), the join on `orders.id = payments.order_id AND '
        "payments.method = 'card'` is now an inner join (was a left join); it reaches 2 columns"
    )
    assert said in text and 'join condition' not in text, text
    on = "orders.id = payments.order_id AND payments.method = 'card'"
    swapped = "payments.method = 'card' AND orders.id = payments.order_id"
    change = _filtered('revenue', [f'LEFT JOIN ON: {on}'], [f'INNER JOIN ON: {swapped}'])
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert 'is now an inner join (was a left join)' in text and 'join condition' not in text, text


def test_a_filter_moved_into_a_grouped_or_windowed_subquery_is_never_said_to_apply_elsewhere(
    tmp_path: Path,
) -> None:
    """A WHERE over a grouped subquery already applies to its groups, and one over a subquery
    with window functions already applies after them: a filter moved from there into the
    subquery's HAVING or QUALIFY, or back, is a condition that changes."""
    grouped = (
        "with t as (select customer_id, sum(amount) total from {{ ref('raw_orders') }} group by 1{inner}) "
        'select sum(total) as revenue from t{outer}\n'
    )
    windowed = (
        'select customer_id, sum(running) as running_total from (select customer_id, status, '
        "sum(amount) over (partition by customer_id order by id) as running from {{ ref('raw_orders') }}"
        '{inner}) t{outer} group by customer_id\n'
    )
    cases = [
        (grouped, ' having sum(amount) > 30', ' where total > 30'),
        (windowed, " qualify status = 'paid'", " where status = 'paid'"),
    ]
    for at, (model, inner, outer) in enumerate(cases):
        where = model.replace('{inner}', '').replace('{outer}', outer)
        moved = model.replace('{inner}', inner).replace('{outer}', '')
        for step, (before, after) in enumerate([(where, moved), (moved, where)]):
            files = {**_PAID, 'models/fct.sql': before}
            project = _shop(tmp_path / f'shop{at}{step}', files, {'models/fct.sql': after})
            text = project.review('main').markdown()
            assert 'now applies' not in text and 'a condition on its rows changes' in text, text
    # The two read the same rows: the filter applied to the groups before the change too.
    rows = '(values (1, 50), (1, 70), (2, 10), (2, 5)) o(customer_id, amount)'
    found = [
        duckdb.connect()
        .execute(
            sql.replace('{inner}', inner).replace('{outer}', outer).replace("{{ ref('raw_orders') }}", rows)
        )
        .fetchall()
        for sql, inner, outer in [
            (grouped, '', ' where total > 30'),
            (grouped, ' having sum(amount) > 30', ''),
        ]
    ]
    assert found[0] == found[1] == [(120,)], found


def test_a_left_join_added_beside_a_join_that_changes_kind_is_not_said_to_keep_rows(tmp_path: Path) -> None:
    """Only a join at both sides keeps, or no longer keeps, the rows of no match: a left join the
    change adds is a join condition that changes."""
    files = {**_PAID, 'seeds/raw_customers.csv': 'id,name\n1,a\n'}
    before = (
        'select o.id, sum(p.amount) as paid_revenue '
        "from {{ ref('raw_orders') }} o left join {{ ref('raw_payments') }} p on o.id = p.order_id "
        'group by o.id\n'
    )
    after = before.replace('left join', 'inner join').replace(
        ' group by', " left join {{ ref('raw_customers') }} c on o.customer_id = c.id group by"
    )
    for step, (was, now) in enumerate([(before, after), (after, before)]):
        project = _shop(tmp_path / f'shop{step}', {**files, 'models/fct.sql': was}, {'models/fct.sql': now})
        text = project.review('main').markdown()
        assert '`raw_customers` are' not in text and 'a join condition changes' in text, text
    kind = ('an inner join (was a left join)', 'a left join (was an inner join)')
    assert f'the join on `orders.id = payments.order_id` is now {kind[1]}' in text, text


def test_a_filter_named_by_its_digest_is_counted_as_too_long_to_show(tmp_path: Path) -> None:
    """A filter too long for Konstruct to keep its text is named by a digest of it, which the
    comment never shows."""
    values = ', '.join(f"'v{i}'" for i in range(1500))
    sql = (
        'select o.id, sum(o.amount) as revenue '
        f"from {{{{ ref('raw_orders') }}}} o where o.status in ({values}) group by o.id\n"
    )
    files = {**_PAID, 'models/fct.sql': sql}
    review = _shop(tmp_path / 'shop', files, {'models/fct.sql': sql.replace("'v7'", "'w7'")}).review('main')
    for text in (review.markdown(), review.comment()):
        # The engineers' details compose the filter down to its sources as far as Konstruct keeps it.
        listed = text.partition('<details>')[0]
        said = '- **revenue** (`fct`): 2 conditions on its rows change, too long to show here.'
        assert 'KONSTRUCT_DIGEST' not in listed and said in listed, listed


def test_distinct_over_several_columns_is_one_change() -> None:
    change = _filtered('revenue', [], ['DISTINCT: orders.amount', 'DISTINCT: orders.customer_id'])
    text = Review('main', 'working tree', changes=[change], command='c').markdown()
    assert '- **revenue** (`orders`): what its rows are made distinct on changes.' in text, text


@pytest.mark.timing
def test_a_long_word_is_read_for_a_reading_in_linear_time() -> None:
    import time

    from konstruct.analysis.review import _READ_AS

    start = time.process_time()
    assert not list(_READ_AS.finditer('a' * 100_000))
    assert [m[2] for m in _READ_AS.finditer('a' * 100_000 + ' orders#2')] == ['orders']
    assert time.process_time() - start < 1


_REJECTED = {
    'seeds/raw_orders.csv': 'id,amount,customer_id\n1,10,1\n2,20,1\n3,30,2\n4,40,2\n5,50,3\n',
    'seeds/raw_payments.csv': 'order_id,paid,method,k\n1,5,card,1\n2,0,cash,2\n3,7,cash,1\n6,9,card,2\n',
    'seeds/raw_tiers.csv': 'tier,name\n1,a\n2,b\n',
}
_JOINED = "{{ ref('raw_orders') }} o {kind} join {{ ref('raw_payments') }} p on p.order_id = o.id"


@pytest.mark.parametrize(
    ('model', 'before', 'after'),
    [
        (
            f'select o.customer_id, sum(o.amount) as revenue from {_JOINED} where p.paid > 0 group by 1',
            '',
            'left',
        ),
        (
            f"select o.customer_id, sum(o.amount) as revenue from {_JOINED} where p.method = 'card' group by 1",
            '',
            'left',
        ),
        (
            f'select o.customer_id, sum(o.amount) as revenue from {_JOINED} where p.paid > 0 group by 1',
            'left',
            '',
        ),
        (
            f'with j as (select o.customer_id, o.amount, p.paid from {_JOINED}) '
            'select customer_id, sum(amount) as revenue from j where paid > 0 group by 1',
            'left',
            '',
        ),
        (
            f'select o.customer_id, sum(o.amount) as revenue from {_JOINED} '
            "join {{ ref('raw_tiers') }} t on t.tier = p.k group by 1",
            'left',
            '',
        ),
    ],
)
def test_a_join_whose_unmatched_rows_something_else_rejects_is_said_by_its_on(
    tmp_path: Path, model: str, before: str, after: str
) -> None:
    """A filter or another inner join that reads the relation a join may find no match in drops
    its rows with no match at both sides: the join that changes its kind is said by its ON, never
    as keeping, or no longer keeping, rows it never kept."""
    sides = [model.replace('{kind}', kind) + '\n' for kind in (before, after)]
    con = duckdb.connect()
    for path, text in _REJECTED.items():
        name = Path(path).stem
        header, *rows = text.strip().split('\n')
        values = ', '.join(
            '(' + ', '.join(f"'{v}'" if not v.isdigit() else v for v in row.split(',')) + ')' for row in rows
        )
        con.execute(f'create table {name} as select * from (values {values}) t({header})')
    found = [
        sorted(con.execute(re.sub(r"\{\{ ref\('(\w+)'\) \}\}", r'\1', side)).fetchall()) for side in sides
    ]
    assert found[0] == found[1], found
    project = _shop(
        tmp_path / 'shop', {**_REJECTED, 'models/fct.sql': sides[0]}, {'models/fct.sql': sides[1]}
    )
    said = project.review('main').markdown().partition('<details>')[0]
    kinds = ('an inner join', 'a left join') if after == '' else ('a left join', 'an inner join')
    assert 'no match in' not in said, said
    assert f'is now {kinds[0]} (was {kinds[1]})' in said, said


def test_a_filter_on_the_other_side_of_a_join_leaves_its_rows_of_no_match_said(tmp_path: Path) -> None:
    """A filter that reads only the side every row of which a left join keeps drops none of the
    rows it finds no match for: the join is still said by the rows it now keeps."""
    sql = (
        "select o.customer_id, sum(o.amount) as revenue from {{ ref('raw_orders') }} o join "
        "{{ ref('raw_payments') }} p on p.order_id = o.id where o.amount > 15 group by 1\n"
    )
    files = {**_REJECTED, 'models/fct.sql': sql}
    project = _shop(tmp_path / 'shop', files, {'models/fct.sql': sql.replace(' join ', ' left join ', 1)})
    said = project.review('main').markdown()
    assert '- **revenue** (`fct`): rows with no match in `raw_payments` are now kept.' in said, said


_CUSTOMERS = {**_REJECTED, 'seeds/raw_customers.csv': 'id,tier,name\n1,1,a\n2,2,b\n3,1,b\n'}
_THROUGH = (
    "select o.customer_id, sum(o.amount) as revenue from {{ ref('raw_orders') }} o {kind} join "
    "{{ ref('raw_payments') }} p on p.order_id = o.id left join {{ ref('raw_customers') }} c on c.tier = p.k"
)


@pytest.mark.parametrize(
    ('model', 'before', 'after'),
    [
        (_THROUGH + " where c.name = 'a' group by 1", 'left', ''),
        (_THROUGH + " where c.name = 'a' group by 1", '', 'left'),
        (_THROUGH + ' where c.id is not null group by 1', 'left', ''),
        (_THROUGH + " join {{ ref('raw_customers') }} c2 on c2.id = c.id group by 1", 'left', ''),
    ],
)
def test_a_join_whose_unmatched_rows_a_join_through_them_drops_is_said_by_its_on(
    tmp_path: Path, model: str, before: str, after: str
) -> None:
    """An outer join on the relation a join may find no match in, filtered or inner joined after,
    drops its rows with no match at both sides: any condition that reads that relation, but for
    the join's own ON, says the join by its ON."""
    sides = [model.replace('{kind}', kind) + '\n' for kind in (before, after)]
    con = duckdb.connect()
    for path, text in _CUSTOMERS.items():
        header, *rows = text.strip().split('\n')
        values = ', '.join(
            '(' + ', '.join(v if v.isdigit() else f"'{v}'" for v in row.split(',')) + ')' for row in rows
        )
        con.execute(f'create table {Path(path).stem} as select * from (values {values}) t({header})')
    found = [
        sorted(con.execute(re.sub(r"\{\{ ref\('(\w+)'\) \}\}", r'\1', side)).fetchall()) for side in sides
    ]
    assert found[0] == found[1], found
    project = _shop(
        tmp_path / 'shop', {**_CUSTOMERS, 'models/fct.sql': sides[0]}, {'models/fct.sql': sides[1]}
    )
    said = project.review('main').markdown().partition('<details>')[0]
    kinds = ('an inner join', 'a left join') if after == '' else ('a left join', 'an inner join')
    assert 'no match in' not in said and f'is now {kinds[0]} (was {kinds[1]})' in said, said
