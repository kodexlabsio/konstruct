"""``konstruct simulate``: a decision stated as a change to the raw data, run through the project's
own models on a twin before and after, and what moved and why."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, _core
from konstruct.analysis.query import QueryError
from konstruct.analysis.simulate import FORMAT_VERSION, MAX_RUNS, Metric, Simulation
from tests.conftest import copy_example

FIXTURE = Path(__file__).parent / 'fixtures' / 'simulate_shop'

RISE = "raw.orders.amount *= 1.05 where status = 'completed'"


@pytest.fixture(scope='module')
def shop(tmp_path_factory: pytest.TempPathFactory) -> Project:
    root = tmp_path_factory.mktemp('simulate_shop') / 'simulate_shop'
    shutil.copytree(FIXTURE, root)
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


@pytest.fixture(scope='module')
def jaffle(tmp_path_factory: pytest.TempPathFactory) -> Project:
    project = Project(copy_example(tmp_path_factory.mktemp('simulate_jaffle')))
    project.build(run_dbt=False, warehouses=False)
    return project


@pytest.fixture(scope='module')
def rise(shop: Project, tmp_path_factory: pytest.TempPathFactory) -> Simulation:
    return shop.simulate(RISE, runs=4, out=tmp_path_factory.mktemp('rise') / 'sim')


def number(value: float | None) -> float:
    assert value is not None
    return value


def find(result: Simulation, text: str) -> Metric:
    found = [m for m in result.metrics if m.label.endswith(text) or m.label == text]
    assert len(found) == 1, (text, [m.label for m in result.metrics])
    return found[0]


# The grammar, in Rust


def test_the_grammar_reads_every_kind_of_statement() -> None:
    kinds = [
        s['kind']
        for s in json.loads(
            _core.simulate_parse(
                "drop 10% of raw.customers where segment = 'smb'; "
                "raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%; "
                'shift raw.orders.order_date +7 days; '
                "add 20% rows to raw.orders like status = 'completed'; raw.orders.amount *= 1.05"
            )
        )
    ]
    assert kinds == ['drop', 'recode', 'shift', 'grow', 'scale']


@pytest.mark.parametrize(
    'text',
    ['', 'raw.orders.amount', 'drop 120% of raw.customers', 'raw.orders.amount *= 1.05 where', 'x' * 5000],
)
def test_text_that_is_not_the_grammar_is_refused(shop: Project, text: str) -> None:
    with pytest.raises(QueryError):
        shop.simulate(text, runs=1)


# The analytic case


def test_a_rise_on_every_completed_order_moves_their_sum_by_exactly_that_share(rise: Simulation) -> None:
    revenue = find(rise, 'completed_orders.amount')
    assert revenue.aggregate == 'sum'
    assert revenue.moved and revenue.significant
    # Each order's amount is rounded to a cent, and the same seed draws the same twin on both sides,
    # so the change is 5% to within that rounding, not within sampling noise.
    assert revenue.relative == pytest.approx(0.05, abs=2e-4)
    assert revenue.relative_low is not None and revenue.relative_high is not None
    assert revenue.relative_low == pytest.approx(0.05, abs=2e-4)
    assert revenue.relative_high == pytest.approx(0.05, abs=2e-4)
    assert revenue.simulated == pytest.approx(number(revenue.baseline) * 1.05, rel=2e-4)
    assert revenue.runs == 4
    assert revenue.via == 'value'


def test_every_run_is_its_own_twin(rise: Simulation) -> None:
    revenue = find(rise, 'completed_orders.amount')
    assert revenue.baseline_low is not None and revenue.baseline_high is not None
    assert revenue.baseline_low < number(revenue.baseline) < revenue.baseline_high


def test_a_metric_with_no_lineage_path_from_the_column_does_not_move(rise: Simulation) -> None:
    for text in ('payment_mix.paid', 'traffic.sessions', 'traffic.pages'):
        metric = find(rise, text)
        assert not metric.moved and metric.change == 0.0, metric
        assert metric.via == 'none'
        assert metric.reason and 'no lineage path' in metric.reason
    assert find(rise, 'payment_mix.paid') in rise.unmoved
    assert not rise.findings


def test_a_threshold_is_crossed_by_the_rise_and_the_effect_is_second_order(rise: Simulation) -> None:
    large = find(rise, 'count(analytics.large_orders)')
    assert number(large.change) > 0 and large.significant
    assert large.via == 'filter'
    assert large in rise.second_order
    assert any('amount > 100' in step for step in large.path), large.path
    # The rows that crossed it are a share of the completed orders, and ranked by the size of the change.
    sizes = [abs(m.relative or 0.0) for m in rise.second_order]
    assert sizes == sorted(sizes, reverse=True)
    # Revenue moves through the column's own arithmetic, so it is not second order.
    assert find(rise, 'completed_orders.amount') not in rise.second_order


def test_the_path_names_the_models_and_the_filter_the_change_flowed_through(rise: Simulation) -> None:
    revenue = find(rise, 'completed_orders.amount')
    assert any('completed_orders' in step for step in revenue.path)
    assert any("status = 'completed'" in step for step in revenue.path), revenue.path


def test_the_same_inputs_give_the_same_report(shop: Project, tmp_path: Path) -> None:
    first = shop.simulate(RISE, runs=2, out=tmp_path / 'a').to_dict()
    second = shop.simulate(RISE, runs=2, out=tmp_path / 'b').to_dict()
    for document in (first, second):
        document.pop('seconds', None)
        document.pop('out', None)
        document.pop('twin', None)
    assert _alike(first, second)


def _alike(a: Any, b: Any) -> bool:
    """Equal, with floats allowed the last bits DuckDB's threads may add a sum in another order."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_alike(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_alike(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, float) and isinstance(b, float):
        return a == pytest.approx(b, rel=1e-9, abs=1e-12)
    return bool(a == b)


# The other kinds of intervention


def test_churn_takes_a_share_of_a_segment_and_the_rows_that_refer_to_them(
    shop: Project, tmp_path: Path
) -> None:
    result = shop.simulate("drop 10% of raw.customers where segment = 'smb'", runs=1, out=tmp_path / 's')
    step = result.steps[0]
    assert step['changed'] == int(step['matched'] * 0.1 + 0.5)
    dropped = {d['table']: d['rows'] for d in step['dropped']}
    assert dropped['raw.customers'] == step['changed']
    assert dropped['raw.orders'] > 0 and dropped['raw.payments'] > 0
    customers = find(result, 'count(raw.customers)')
    assert customers.change == -step['changed']
    cohort = find(result, 'count(analytics.segment_value)')
    assert not cohort.moved  # the segments are still there: it is the denominators that change
    per_customer = find(result, 'segment_value.customers')
    assert number(per_customer.change) < 0
    assert per_customer in result.second_order or per_customer.via in ('value', 'both')
    traffic = find(result, 'traffic.sessions')
    assert not traffic.moved


def test_a_mix_shift_recodes_the_share_of_the_value_asked(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        "raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%", runs=1, out=tmp_path / 'm'
    )
    step = result.steps[0]
    assert step['changed'] == int(step['matched'] * 0.3 + 0.5)
    assert not find(result, 'count(raw.payments)').moved
    assert not find(result, 'payment_mix.paid').moved or find(result, 'payment_mix.paid').via != 'none'


def test_a_delay_moves_every_date_by_the_days_asked(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate('shift raw.orders.order_date +7 days', runs=2, out=tmp_path / 'd')
    step = result.steps[0]
    assert step['changed'] == step['matched'] > 0
    assert not find(result, 'completed_orders.amount').moved


def test_growth_adds_rows_like_the_ones_a_condition_selects(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate("add 20% rows to raw.orders like status = 'completed'", runs=1, out=tmp_path / 'g')
    step = result.steps[0]
    assert step['changed'] == int(step['matched'] * 0.2 + 0.5)
    orders = find(result, 'count(raw.orders)')
    assert orders.change == step['changed']
    revenue = find(result, 'completed_orders.amount')
    assert revenue.relative == pytest.approx(0.2, abs=0.05)


def test_several_statements_run_in_order(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        "raw.orders.amount *= 1.10 where status = 'completed'; drop 5% of raw.customers",
        runs=2,
        out=tmp_path / 'two',
    )
    assert [s['table'] for s in result.steps] == ['raw.orders', 'raw.customers']


# What is refused


@pytest.mark.parametrize(
    ('text', 'reason'),
    [
        ('raw.orders.amount *= 2 where status = "x"', None),
        ("raw.orders.amount *= 2 where status = 'refunded_never'", 'no row'),
        ('raw.customers.customer_id *= 2', 'key'),
        ('raw.orders.nothing *= 2', 'nothing'),
        ('raw.nothing.amount *= 2', 'nothing'),
        ('analytics.completed_orders.amount *= 2', 'raw'),
        ('raw.orders.status *= 2', 'category'),
        ('shift raw.orders.order_date +1 hours', 'whole days'),
    ],
)
def test_what_cannot_be_applied_exactly_is_refused_with_a_reason(
    shop: Project, tmp_path: Path, text: str, reason: str | None
) -> None:
    with pytest.raises(QueryError) as caught:
        shop.simulate(text, runs=1, out=tmp_path / 'r')
    if reason:
        assert reason in str(caught.value).lower()
    assert not (tmp_path / 'r').exists() or not any((tmp_path / 'r').glob('*.json'))


def test_runs_are_bounded(shop: Project, tmp_path: Path) -> None:
    for runs in (0, MAX_RUNS + 1):
        with pytest.raises(QueryError, match='runs'):
            shop.simulate(RISE, runs=runs, out=tmp_path / 'x')


# The lineage claim, checked against the run


def test_a_metric_that_moved_with_no_path_is_a_lineage_finding(shop: Project, tmp_path: Path) -> None:
    graph = shop.graph
    large = 'table.analytics.large_orders'
    # The graph forgets that the large orders are filtered on the amount: the lineage between the
    # completed orders and them goes, and the run still moves them.
    removed = [
        e
        for e in graph.edges
        if large in e.source + e.target
        and e.kind in ('derived_from', 'feeds')
        and 'task.' not in e.source + e.target
    ]
    assert len(removed) >= 3
    saved = [(e.source, e.target, e.kind, dict(e.attrs)) for e in removed]
    for edge in removed:
        graph.remove_edge(edge)
    try:
        result = shop.simulate(RISE, runs=2, out=tmp_path / 'f', metrics=['count(analytics.large_orders)'])
    finally:
        for source, target, kind, attrs in saved:
            graph.add_edge(source, target, kind, **attrs)
    large_orders = find(result, 'count(analytics.large_orders)')
    assert large_orders.moved and large_orders.via == 'none'
    assert [f.kind for f in result.findings] == ['moved_without_path']


def test_a_formula_that_reads_the_column_through_nothing_but_did_not_move_is_a_lineage_finding(
    shop: Project, tmp_path: Path
) -> None:
    # The graph is made to claim that the order amounts are read from the page counts of the web
    # sessions, by a plain projection with no filter, join or group in between. The SQL does not
    # read them, so nothing moves when the pages change: the claim is the one in error.
    graph = shop.graph
    graph.add_edge(
        'table.analytics.order_amounts#amount',
        'table.raw.web_sessions#pages',
        'derived_from',
        transform='direct',
    )
    try:
        result = shop.simulate(
            'raw.web_sessions.pages *= 2',
            runs=2,
            out=tmp_path / 'c',
            metrics=['analytics.order_amounts.amount'],
        )
    finally:
        graph.remove_edge(
            next(
                e
                for e in graph.edges
                if e.source == 'table.analytics.order_amounts#amount'
                and e.target == 'table.raw.web_sessions#pages'
            )
        )
    amounts = find(result, 'order_amounts.amount')
    assert not amounts.moved
    assert amounts.via == 'value'
    assert [f.kind for f in result.findings] == ['value_without_move']


def test_a_filter_on_the_way_makes_no_move_an_answer_not_a_finding(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        "raw.orders.amount *= 2 where status = 'cancelled'",
        runs=2,
        out=tmp_path / 'c',
        metrics=['analytics.completed_orders.amount'],
    )
    revenue = find(result, 'completed_orders.amount')
    assert not revenue.moved and revenue.via == 'value'
    assert not result.findings
    assert revenue.reason and 'rows changed do not reach it' in revenue.reason


# The twin, and where things are written


def test_a_twin_is_reused_with_the_same_baseline(shop: Project, tmp_path: Path) -> None:
    first = shop.simulate(RISE, runs=2, out=tmp_path / 'one')
    twin = Path(first.twin)
    again = shop.simulate('drop 5% of raw.customers', runs=2, twin=twin, out=tmp_path / 'two')
    for label in ('count(raw.orders)', 'completed_orders.amount'):
        assert find(again, label).baseline == pytest.approx(find(first, label).baseline)


def test_a_file_that_is_not_a_twin_is_refused(shop: Project, tmp_path: Path) -> None:
    other = tmp_path / 'mine.duckdb'
    con = duckdb.connect(str(other))
    con.execute('create table keep as select 1 as x')
    con.close()
    with pytest.raises(QueryError, match='twin'):
        shop.simulate(RISE, twin=other, out=tmp_path / 'o')


def test_a_simulation_writes_only_in_its_own_directory(shop: Project, tmp_path: Path) -> None:
    workspace = tmp_path / 'work'
    workspace.mkdir()
    (workspace / 'precious.txt').write_text('keep')
    before = set(tmp_path.rglob('*'))
    shop.simulate(RISE, runs=2, out=workspace / 'sim')
    after = set(tmp_path.rglob('*'))
    assert all(workspace / 'sim' in p.parents or p == workspace / 'sim' for p in after - before)
    assert (workspace / 'precious.txt').read_text() == 'keep'
    assert not list((workspace / 'sim').glob('.konstruct-scratch*')) and not list(
        (workspace / 'sim').glob('konstruct-twin-*')
    )


def test_a_directory_that_is_not_a_simulation_is_not_written_into(shop: Project, tmp_path: Path) -> None:
    folder = tmp_path / 'mine'
    folder.mkdir()
    (folder / 'notes.txt').write_text('keep')
    with pytest.raises(QueryError, match='not empty'):
        shop.simulate(RISE, runs=1, out=folder)
    assert (folder / 'notes.txt').read_text() == 'keep'


def test_a_link_at_the_output_is_not_written_through(shop: Project, tmp_path: Path) -> None:
    target = tmp_path / 'elsewhere'
    target.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(target)
    with pytest.raises(QueryError, match='symbolic link'):
        shop.simulate(RISE, runs=1, out=link)
    assert not any(target.iterdir())


def test_the_simulation_directory_is_replaced_by_the_next_run_and_only_that(
    shop: Project, tmp_path: Path
) -> None:
    out = tmp_path / 'sim'
    shop.simulate(RISE, runs=1, out=out)
    shop.simulate(RISE, runs=1, out=out)
    assert (out / 'simulation.json').is_file()


# The document


def test_the_document_has_a_format_version_and_what_a_reader_needs(rise: Simulation) -> None:
    document = rise.to_dict()
    assert document['format_version'] == FORMAT_VERSION == 1
    assert document['intervention'] == RISE
    assert document['runs'] == 4
    first = document['metrics'][0]
    for key in (
        'label',
        'aggregate',
        'baseline',
        'simulated',
        'change',
        'relative',
        'baseline_interval',
        'simulated_interval',
        'change_interval',
        'moved',
        'significant',
        'via',
        'path',
        'reason',
    ):
        assert key in first, key
    assert {m['label'] for m in document['second_order']} <= {m['label'] for m in document['metrics']}
    json.dumps(document)


def test_the_text_reads_as_a_report(rise: Simulation) -> None:
    text = rise.text()
    assert 'completed_orders' in text and 'did not move' in text.lower()
    assert RISE.split(' ')[0] in text


# The project without dbt is the primary case; jaffle_shop is a second project


def test_jaffle_shop_a_price_rise_flows_to_the_models_that_read_the_payments(
    jaffle: Project, tmp_path: Path
) -> None:
    result = jaffle.simulate('raw_payments.amount *= 1.10', runs=2, out=tmp_path / 'j', rows=400)
    moved = [m for m in result.metrics if m.moved]
    assert moved
    assert all(m.via != 'none' for m in moved)
    assert not result.findings


# The command


def test_the_command_prints_json_and_exits_0(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    status = main(
        ['-C', str(shop.root), 'simulate', RISE, '--runs', '5', '-o', str(tmp_path / 's'), '--json']
    )
    assert status == 0
    document = json.loads(capsys.readouterr().out)
    assert document['format_version'] == FORMAT_VERSION
    assert document['second_order']
    assert (tmp_path / 's' / 'simulation.json').is_file()


@pytest.mark.parametrize(
    'arguments',
    [
        ['not an intervention'],
        [RISE, '--runs', '0'],
        [RISE, '--twin', 'nowhere.duckdb'],
        [RISE, '--epsilon', '1'],
        [RISE, '--twin', 'x.duckdb', '--rows', '50'],
    ],
)
def test_the_command_refuses_with_status_2_and_no_traceback(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    from konstruct.interfaces.cli import main

    status = main(['-C', str(shop.root), 'simulate', *arguments, '-o', str(tmp_path / 's')])
    assert status == 2
    assert 'Traceback' not in capsys.readouterr().err


def test_the_command_prints_a_report(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    assert main(['-C', str(shop.root), 'simulate', RISE, '--runs', '5', '-o', str(tmp_path / 's')]) == 0
    out = capsys.readouterr().out
    assert 'Second-order effects' in out and 'Did not move' in out


def test_a_twin_whose_record_asks_for_more_rows_than_a_simulation_runs_on_is_refused(
    shop: Project, tmp_path: Path
) -> None:
    made = shop.simulate(RISE, runs=1, out=tmp_path / 'one')
    forged = tmp_path / 'forged.duckdb'
    shutil.copy(made.twin, forged)
    con = duckdb.connect(str(forged))
    plan = json.loads(con.execute("select value from konstruct_twin.info where key = 'plan'").fetchone()[0])  # type: ignore[index]
    plan['tables'][0]['rows'] = 900_000_000
    con.execute("update konstruct_twin.info set value = ? where key = 'plan'", [json.dumps(plan)])
    con.close()
    with pytest.raises(QueryError, match='rows'):
        shop.simulate(RISE, twin=forged, runs=1, out=tmp_path / 'two')
    con = duckdb.connect(str(forged))
    con.execute("update konstruct_twin.info set value = '[1.0]' where key = 'theta'")
    con.close()
    with pytest.raises(QueryError):
        shop.simulate(RISE, twin=forged, runs=1, out=tmp_path / 'three')


# Review: what a finding may claim, and a metric that empties


def test_a_formula_that_cancels_the_change_is_not_a_lineage_error(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        'raw.orders.amount *= 1.10', runs=2, out=tmp_path / 'r', metrics=['analytics.order_ratio.ratio']
    )
    ratio = find(result, 'order_ratio.ratio')
    assert not ratio.moved and ratio.via == 'value'
    assert not result.findings
    assert ratio.reason and 'lineage' not in ratio.reason


def test_a_change_that_changes_no_value_is_no_finding_and_says_so(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        'raw.orders.amount *= 1', runs=2, out=tmp_path / 'r', metrics=['analytics.order_amounts.amount']
    )
    step = result.steps[0]
    assert step['selected'] == step['matched'] and step['changed'] == 0
    assert 'no value changed' in step['note']
    assert not result.findings
    assert 'changed no value' in (find(result, 'order_amounts.amount').reason or '')


def test_a_recode_that_leaves_the_distinct_values_alone_is_no_finding(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        "raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%",
        runs=2,
        out=tmp_path / 'r',
        metrics=['distinct(raw.payments.payment_method)'],
    )
    assert not result.findings
    assert result.steps[0]['changed'] == result.steps[0]['selected'] > 0


def test_a_metric_that_empties_has_moved_to_zero(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        'raw.orders.amount *= 0.01',
        runs=2,
        out=tmp_path / 'r',
        metrics=['analytics.large_orders.amount', 'count(analytics.large_orders)'],
    )
    large = find(result, 'large_orders.amount')
    assert large.measured and large.moved and number(large.baseline) > 0
    assert large.simulated == 0.0 and large.relative == pytest.approx(-1.0)
    assert find(result, 'count(analytics.large_orders)').simulated == 0.0
    assert not result.findings


def test_an_average_of_no_rows_is_a_move_to_no_value_not_a_failure(shop: Project, tmp_path: Path) -> None:
    result = shop.simulate(
        'raw.orders.amount *= 0.01',
        runs=2,
        out=tmp_path / 'r',
        metrics=['avg(analytics.large_orders.amount)'],
    )
    average = find(result, 'large_orders.amount)')
    assert average.measured and average.moved and average.significant
    assert average.baseline is not None and average.simulated is None and average.change is None
    assert average in result.moved and average.reason and 'no value' in average.reason
    document = result.to_dict()['metrics'][0]
    assert document['simulated'] is None and document['moved'] is True
    assert 'no value' in result.text()


# Review: the directory, the twin file and the budgets


def test_a_twin_made_in_the_directory_can_be_used_again_there(shop: Project, tmp_path: Path) -> None:
    out = tmp_path / 'sim'
    first = shop.simulate(RISE, runs=1, out=out)
    twin = Path(first.twin)
    again = shop.simulate('drop 5% of raw.customers', runs=1, twin=twin, out=out)
    assert twin.is_file() and Path(again.out) == out
    assert find(again, 'count(raw.orders)').baseline == pytest.approx(
        find(first, 'count(raw.orders)').baseline
    )


def test_a_failed_simulation_leaves_the_last_one_as_it_was(
    shop: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / 'sim'
    shop.simulate(RISE, runs=1, out=out)
    held = {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}
    with pytest.raises(QueryError):
        shop.simulate('raw.orders.no_such_column *= 2', runs=1, out=out)
    with pytest.raises(QueryError):
        shop.simulate("raw.orders.amount *= 2 where status = 'no_such_value'", runs=1, out=out)
    assert {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()} == held

    # While a run is under way the last one is still there, and is replaced only when it is done.
    from konstruct.analysis import twin as twin_module

    real = twin_module.make_twin
    seen: list[bool] = []

    def watching(*args: Any, **kwargs: Any) -> Any:
        seen.append((out / 'simulation.json').is_file() and (out / 'twin.duckdb').is_file())
        return real(*args, **kwargs)

    monkeypatch.setattr(twin_module, 'make_twin', watching)
    shop.simulate(RISE, runs=1, out=out)
    assert seen == [True]
    assert not [p for p in out.iterdir() if p.name.startswith('konstruct-simulate-')]


def test_a_twin_file_whose_record_is_a_view_is_refused_and_never_run(shop: Project, tmp_path: Path) -> None:
    hostile = tmp_path / 'hostile.duckdb'
    secret = tmp_path / 'secret.txt'
    secret.write_text('{"tables": []} PRIVATE-CONTENT')
    con = duckdb.connect(str(hostile))
    con.execute('create schema konstruct_twin')
    con.execute(
        f"create view konstruct_twin.info as select 'plan' as key, content as value from read_text('{secret}')"
    )
    con.close()
    with pytest.raises(QueryError, match='not a twin Konstruct made') as caught:
        shop.simulate(RISE, twin=hostile, runs=1, out=tmp_path / 'o')
    assert 'PRIVATE-CONTENT' not in str(caught.value)


def test_a_twin_file_is_opened_with_no_access_to_anything_else(shop: Project, tmp_path: Path) -> None:
    from konstruct.analysis import simulate as module

    made = shop.simulate(RISE, runs=1, out=tmp_path / 'one')
    con = module._open_twin_file(Path(made.twin))
    try:
        for sql in ("select * from read_text('/etc/hostname')", 'set enable_external_access = true'):
            with pytest.raises(duckdb.Error):
                con.execute(sql)
    finally:
        con.close()


def test_the_rows_a_change_adds_are_held_to_the_rows_a_simulation_may_have(
    shop: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import simulate as module

    base = shop.simulate(RISE, runs=1, out=tmp_path / 'b')
    total = int(
        sum(
            number(m.baseline)
            for m in base.metrics
            if m.aggregate == 'count' and m.relation.startswith('raw.')
        )
    )
    monkeypatch.setattr(module, 'MAX_ROWS', total + 50)
    with pytest.raises(QueryError, match='more than a simulation'):
        shop.simulate('add 500% rows to raw.orders', runs=1, out=tmp_path / 'g', twin=Path(base.twin))
    monkeypatch.setattr(module, 'MAX_ROWS', total * 2)
    monkeypatch.setattr(module, 'MAX_CELLS', 100)
    with pytest.raises(QueryError, match=r'more than a simulation|values'):
        shop.simulate('add 5% rows to raw.orders', runs=1, out=tmp_path / 'h', twin=Path(base.twin))


def test_a_simulation_has_a_time_budget(shop: Project, tmp_path: Path) -> None:
    with pytest.raises(QueryError, match='longer than'):
        shop.simulate(RISE, runs=3, out=tmp_path / 'late', seconds=0.001)
    assert not (tmp_path / 'late' / 'simulation.json').exists()


def test_every_table_a_run_took_rows_from_is_a_table_the_rows_reach() -> None:
    from konstruct.analysis.simulate import _dropped_tables

    reports = [
        {'steps': [{'dropped': [{'table': 'raw.customers', 'rows': 3}]}]},
        {'steps': [{'dropped': [{'table': 'raw.customers', 'rows': 2}, {'table': 'raw.orders', 'rows': 4}]}]},
    ]
    assert _dropped_tables(reports) == {'raw.customers', 'raw.orders'}


def test_the_api_refuses_what_the_command_refuses_with_a_twin(shop: Project, tmp_path: Path) -> None:
    made = shop.simulate(RISE, runs=1, out=tmp_path / 'one')
    with pytest.raises(QueryError, match=r'twin'):
        shop.simulate(RISE, runs=1, twin=made.twin, rows=5, out=tmp_path / 'two')
    with pytest.raises(QueryError, match='twin'):
        shop.simulate(RISE, runs=1, twin=made.twin, targets=['orders.amount=1000'], out=tmp_path / 'two')


# Review: what the statements leave, errors in later runs, and a record that is repeated


@pytest.mark.parametrize(
    'text',
    [
        'raw.orders.amount *= 2; raw.orders.amount *= 0.5',
        'raw.orders.amount += 1; raw.orders.amount -= 1',
    ],
)
def test_statements_that_undo_each_other_change_nothing_and_are_no_finding(
    shop: Project, tmp_path: Path, text: str
) -> None:
    result = shop.simulate(
        text,
        runs=2,
        out=tmp_path / 'r',
        metrics=['raw.orders.amount', 'analytics.order_amounts.amount', 'analytics.completed_orders.amount'],
    )
    assert all(step['changed'] > 0 for step in result.steps)
    assert not result.findings
    for metric in result.metrics:
        assert not metric.moved
        assert 'changed no value' in (metric.reason or ''), metric.reason


def test_what_could_not_be_measured_in_a_later_run_is_noted(
    shop: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import simulate as module

    made: list[int] = []
    real_init = module._World.__init__
    real_value = module._World.value

    def counting(self: Any, *args: Any, **kwargs: Any) -> None:
        made.append(1)
        real_init(self, *args, **kwargs)
        self.run = (len(made) - 1) // 2

    def failing(self: Any, spec: Any) -> float | None:
        if self.run >= 1 and spec.key == 'raw.orders' and spec.column is None:
            self.errors[f'{spec.key}:{spec.label}'] = 'boom'
            return float('nan')
        return real_value(self, spec)

    monkeypatch.setattr(module._World, '__init__', counting)
    monkeypatch.setattr(module._World, 'value', failing)
    result = shop.simulate(
        RISE, runs=3, out=tmp_path / 'r', metrics=['count(raw.orders)', 'raw.orders.amount']
    )
    assert any('could not be measured in 2 of 3 runs' in note and 'boom' in note for note in result.notes)
    assert find(result, 'count(raw.orders)').runs == 1


def test_a_twin_file_that_repeats_its_record_or_holds_one_too_large_is_refused(
    shop: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import simulate as module

    made = shop.simulate(RISE, runs=1, out=tmp_path / 'one')
    repeated = tmp_path / 'repeated.duckdb'
    shutil.copy(made.twin, repeated)
    con = duckdb.connect(str(repeated))
    con.execute(
        "insert into konstruct_twin.info select key, value from konstruct_twin.info where key = 'plan'"
    )
    con.close()
    with pytest.raises(QueryError, match='not a twin Konstruct made'):
        shop.simulate(RISE, twin=repeated, runs=1, out=tmp_path / 'two')
    monkeypatch.setattr(module, 'MAX_RECORD', 10)
    with pytest.raises(QueryError, match='too large'):
        shop.simulate(RISE, twin=Path(made.twin), runs=1, out=tmp_path / 'three')


def _twin_with_nulls(shop: Project, tmp_path: Path) -> Path:
    """A twin whose order amounts are NULL in a fifth of the rows."""
    made = shop.simulate(RISE, runs=1, out=tmp_path / 'made')
    nulled = tmp_path / 'nulled.duckdb'
    shutil.copy(made.twin, nulled)
    con = duckdb.connect(str(nulled))
    plan = json.loads(con.execute("select value from konstruct_twin.info where key = 'plan'").fetchone()[0])  # type: ignore[index]
    table = next(t for t in plan['tables'] if t['name'] == 'raw.orders')
    next(c for c in table['columns'] if c['name'] == 'amount')['null_rate'] = 0.2
    con.execute("update konstruct_twin.info set value = ? where key = 'plan'", [json.dumps(plan)])
    con.close()
    return nulled


@pytest.mark.parametrize(
    'text',
    [
        'add 10% rows to raw.orders like amount is null; raw.orders.amount *= 2; raw.orders.amount *= 0.5',
        'drop 50% of raw.orders where amount is null; raw.orders.amount += 1; raw.orders.amount -= 1',
    ],
)
def test_rows_added_or_taken_out_do_not_make_cancelling_updates_a_finding(
    shop: Project, tmp_path: Path, text: str
) -> None:
    result = shop.simulate(
        text,
        runs=2,
        twin=_twin_with_nulls(shop, tmp_path),
        out=tmp_path / 'r',
        metrics=['raw.orders.amount', 'analytics.order_amounts.amount'],
    )
    assert result.steps[0]['changed'] > 0 and result.steps[1]['changed'] > 0
    assert not result.findings, [f.message for f in result.findings]
