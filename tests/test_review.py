"""The pull request review: which business numbers a change gives a new meaning, what it does on
the data, who reads them, and whether it departs from an approved definition; ranked, short, and
one line when nothing changes meaning."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import duckdb
import pytest

from konstruct import Project, QueryError
from konstruct.analysis.diff import DiffError
from konstruct.analysis.effect import ColumnEffect, Effect, compare
from konstruct.analysis.release_notes import Change
from konstruct.analysis.review import Definition, MeaningChange, Reader, Review, _example
from konstruct.analysis.seeds import _inside, seed_warehouse
from konstruct.interfaces.cli import main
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
    first = result.changes[0]
    assert first.name == 'Customer lifetime value' and first.fields == ['rows']
    assert first.rows_removed == ["LEFT JOIN WHERE: NOT raw_orders.status IN ('return_pending', 'returned')"]
    assert first.rows_added == [] and first.formula_after == 'SUM(raw_payments.amount / 100)'
    assert first.english == [
        'no longer: on the side a left join may find no match in, rows are joined only where [status] has '
        "a value that is not one of ('return_pending', 'returned')"
    ]
    definition = first.definition
    assert definition is not None and definition.departs and not definition.reapproved
    assert (definition.status, definition.approved) == ('approved', '2026-10-30')
    assert definition.exceptions == 'Returned orders, and orders waiting to be returned, are left out.'
    assert [r.text() for r in first.readers] == ['Customer dashboard (dbt dashboard, owner Analytics)']
    assert first.measured_at == 'customers.customer_lifetime_value' and first.effect is None
    # A proposal of Konstruct's is ranked below the approved term, and nothing in the SQL computes
    # customers.total_order_amount, so it is no metric of the review.
    assert [c.name for c in result.changes] == ['Customer lifetime value', 'number of orders']
    assert result.command == 'konstruct verify --effect --base main --seeds'
    text = result.markdown()
    assert text.startswith(
        '### Konstruct: 2 business numbers change meaning, 1 departing from an approved definition.\n'
    )
    assert 'For the data effect, run `konstruct verify --effect --base main --seeds`.' in text
    assert '- Data: Not worked out here; it would run customers.customer_lifetime_value as it is' in text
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
    assert data['format_version'] == 1 and data['warehouse'] == "the project's seeds"
    effect = data['changes'][0]['effect']
    before, after = _by_hand(root)
    (column,) = effect['columns']
    assert column['total_before'] == pytest.approx(sum(v for v in before.values() if v is not None))
    assert column['total_after'] == pytest.approx(sum(v for v in after.values() if v is not None))
    assert column['changed'] == sum(1 for k in before if before[k] != after[k])
    assert (effect['rows_before'], effect['rows_after'], effect['gained'], effect['lost']) == (100, 100, 0, 0)
    example = effect['example']
    customer = example['key']['customer_id']
    assert (example['before'], example['after']) == (before[customer], after[customer])
    # The data shows the proposal moving no value: ranked lower, and collapsed.
    assert (
        data['changes'][1]['name'] == 'number of orders'
        and data['changes'][1]['effect']['columns'][0]['changed'] == 0
    )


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
    assert result.markdown() == '**Konstruct:** no business number changes meaning. 1 column added.\n'


@pytest.mark.dbt
def test_the_review_as_text_and_json(planted: Project, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(planted.root)
    assert main(['--no-color', '-q', '-C', root, 'review', '--base', 'main']) == 0
    text = capsys.readouterr().out
    assert text.startswith('2 business numbers change meaning, 1 departing from an approved definition.\n')
    assert '  - read by: Customer dashboard (dbt dashboard, owner Analytics)' in text
    assert 'For the data effect: konstruct verify --effect --base main --seeds' in text
    assert main(['-q', '-C', root, 'review', '--base', 'main', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['quiet'] is False and data['changes'][0]['departs'] is True
    assert data['diff']['summary'] and data['changes'][0]['effect'] is None


@pytest.mark.dbt
def test_a_seed_that_is_a_link_is_not_loaded(planted: Project, tmp_path: Path) -> None:
    root = tmp_path / 'shop'
    shutil.copytree(planted.root, root, ignore=shutil.ignore_patterns('.git'))
    secret = tmp_path / 'secret.csv'
    secret.write_text('id,first_name,last_name\n1,token,abc\n')
    seed = root / 'seeds' / 'raw_customers.csv'
    seed.unlink()
    seed.symlink_to(secret)
    project = Project(root)
    out = tmp_path / 'data'
    out.mkdir()
    path, notes = seed_warehouse(project.graph, root, out)
    assert notes[0] == (
        'the seed raw_customers is not a file inside the project reached through no link, so it is not loaded'
    )
    assert any(n.startswith('stg_customers could not be built from the seeds: ') for n in notes)
    con = duckdb.connect(str(path), read_only=True)
    tables = {r[0] for r in con.execute('select table_name from information_schema.tables').fetchall()}
    assert 'raw_customers' not in tables and {'raw_orders', 'stg_payments'} <= tables


def test_only_a_regular_file_inside_the_project_is_a_seed(tmp_path: Path) -> None:
    root = tmp_path / 'project'
    (root / 'seeds').mkdir(parents=True)
    (root / 'seeds' / 'a.csv').write_text('x\n1\n')
    (root / '.git').mkdir()
    (root / '.git' / 'config.csv').write_text('x\n1\n')
    (tmp_path / 'outside.csv').write_text('x\n1\n')
    (root / 'seeds' / 'link.csv').symlink_to(tmp_path / 'outside.csv')
    (root / 'linked').symlink_to(root / 'seeds')
    assert _inside(root, 'seeds/a.csv') == (root / 'seeds' / 'a.csv').resolve()
    for refused in (
        'seeds/link.csv',
        'linked/a.csv',
        '../outside.csv',
        '.git/config.csv',
        'seeds',
        'seeds/none.csv',
    ):
        assert _inside(root, refused) is None, refused


def test_a_project_without_seeds_has_no_seed_data(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    with pytest.raises(LookupError, match='no dbt seeds'):
        seed_warehouse(shop.graph, tmp_path, tmp_path)


# A SQL project with its own DuckDB warehouse: a formula changed, a filter added, and the term
# approved again.


def test_a_formula_and_filter_change_on_a_warehouse(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    result = shop.review('v1')
    (change,) = result.changes
    assert change.name == 'Lifetime value' and change.fields == ['formula', 'rows']
    assert (change.formula_before, change.formula_after) == (
        'SUM(orders.amount)',
        'SUM(orders.amount * 2)',
    )
    assert change.english[0] == 'it was the sum of [amount]; it is now the sum of ([amount] times 2)'
    assert change.rows_added == ["WHERE: raw.orders.status <> 'void'"]
    assert change.definition is not None and change.definition.reapproved and not change.departs
    assert change.measured_at == 'ltv.total' and change.readers == []
    assert result.command == 'konstruct verify --effect --base v1 --warehouse FILE'
    effect = shop.review_effect('v1', warehouse=tmp_path / 'shop.duckdb')
    measured = effect.changes[0].effect
    assert measured is not None and measured.skipped is None
    assert measured.columns[0].total_before == 10100 and measured.columns[0].total_after == 17458
    assert effect.warehouse == 'shop.duckdb'
    assert (
        '- Data: On shop.duckdb: 20 rows in both; the sum of total rises from 10,100 to 17,458'
        in effect.markdown()
    )
    assert 'the data effect ran on shop.duckdb, read only' in effect.markdown()


def test_a_change_before_its_new_approval_departs_from_the_definition(tmp_path: Path) -> None:
    shop = make_shop(tmp_path)
    result = shop.review('v1', 'HEAD~3')
    (change,) = result.changes
    assert change.departs and change.definition is not None
    assert change.definition.sentence() == (
        '"What a customer has paid." Approved on 2026-01-05. **The change departs from it**: Grace needs '
        'to approve it again.'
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


# Ranking, and the rows that show a change


def _change(name: str, **facts: object) -> MeaningChange:
    change = MeaningChange(name, 'changed', ['formula'])
    for key, value in facts.items():
        setattr(change, key, value)
    return change


def _moved(changed: int, matched: int = 10) -> Effect:
    return Effect(
        rows_before=matched, rows_after=matched, columns=[ColumnEffect('x', 5, 5, matched, changed)]
    )


def test_changes_are_ranked_by_consequence() -> None:
    approved = Definition('A', 'approved', 'Priya', '2026-01-01', departs=True)
    agreed = Definition('C', 'agreed', None, None)
    changes = [
        _change('proposal', proposed=True),
        _change('still', effect=_moved(0), readers=[Reader('Dash', 'dbt')], definition=agreed),
        _change('big', effect=_moved(8)),
        _change('small', effect=_moved(1)),
        _change('read', readers=[Reader('Dash', 'dbt')]),
        _change('agreed', definition=agreed),
        _change('approved', definition=approved, effect=_moved(0)),
    ]
    ranked = sorted(changes, key=MeaningChange.rank)
    assert [c.name for c in ranked] == ['approved', 'big', 'small', 'read', 'agreed', 'proposal', 'still']
    review = Review('main', 'HEAD', changes=ranked, command='konstruct verify --effect --base main --seeds')
    text = review.markdown()
    # The approved definition, departed from, is shown whatever the data says; changes the data
    # shows moving nothing are collapsed with the rest.
    assert [line.split('**')[1] for line in text.splitlines() if line.startswith('**')] == [
        'approved',
        'big',
        'small',
    ]
    assert '<details><summary>4 more, ranked lower: read, agreed, proposal, still</summary>' in text


def test_the_rows_that_show_a_change() -> None:
    change = Change(commit=None, path='m.sql', kind='formula', status='changed', column='m.v')  # type: ignore[arg-type]
    before = (['id', 'v'], [(1, 10), (2, 20), (3, 30)])
    after = (['id', 'v'], [(1, 10), (2, 25), (4, 40)])
    keyed = compare(change, before, after, ['id'], False)
    assert keyed.example == {'key': {'id': 2}, 'column': 'v', 'before': 20, 'after': 25}
    unkeyed = compare(change, before, after, [], False)
    assert unkeyed.example == {'row': {'id': 2, 'v': 25}, 'side': 'after'}
    gained = compare(change, before, (['id', 'v'], [*before[1], (5, 50)]), ['id'], False)
    assert gained.example == {'key': {'id': 5}, 'column': 'v', 'before': None, 'after': 50}
    lost = compare(change, before, (['id', 'v'], before[1][:2]), ['id'], False)
    assert lost.example == {'key': {'id': 3}, 'column': 'v', 'before': 30, 'after': None}
    removed = compare(change, before, (['id', 'v'], before[1][1:]), [], False)
    assert removed.example == {'row': {'id': 1, 'v': 10}, 'side': 'before'}
    assert compare(change, before, before, ['id'], False).example is None
    assert _example(keyed.example) == 'id 2: v 20 before, 25 after'
    assert _example(unkeyed.example) == 'a row only after the change: id 2, v 25'
    assert _example(gained.example) == 'id 5: v null before, 50 after'
    assert _example(None) is None


def _generated(root: Path, models: int) -> tuple[Project, str]:
    """The generated project (tests/test_scale.py) with a measure defined on main, and a change
    that triples the formula under it."""
    from tests.test_scale import make_project

    make_project(root, models)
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
    """Both worlds of the generated project built as CI builds them, with no cache."""
    from tests.test_scale import MODELS

    from .conftest import cpu_seconds

    project, middle = _generated(tmp_path, MODELS)
    monkeypatch.setenv('CI', 'true')
    started = cpu_seconds()
    result = project.review('HEAD~1')
    spent = cpu_seconds() - started
    assert [(c.name, c.fields, c.measured_at) for c in result.changes] == [
        ('Middle value', ['formula'], f'{middle}.c01')
    ]
    assert result.changes[0].formula_after is not None and '3' in result.changes[0].formula_after
    print(f'\n{MODELS} models, two worlds and the diff: {spent:.1f} s of CPU')
