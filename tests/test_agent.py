"""``konstruct agent``: a change made in a copy of the project with a recorded conversation, and
the verification gate that keeps it or sends it back, offline and deterministic."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from konstruct import Project, QueryError
from konstruct.interfaces import agent as agent_module
from konstruct.interfaces.agent import Workspace, agent
from konstruct.interfaces.claude import Limits, Replay
from konstruct.interfaces.cli import main
from tests.test_ask import files_of, said, turn, use

FAILED = ("where status = 'settled'", "where status in ('settled', 'failed')")
REGION = (
    'count(o.order_id) as orders',
    'count(o.order_id) as orders,\n    count(distinct o.order_id) as distinct_orders',
)


def edit(id: str, path: str, old: str, new: str) -> dict[str, Any]:
    return use(id, 'edit_file', {'path': path, 'old_text': old, 'new_text': new})


def gate(id: str) -> dict[str, Any]:
    return use(id, 'run_gate', {})


def test_a_change_that_moves_an_unrelated_metric_is_caught_and_a_passing_one_is_emitted(shop: Path) -> None:
    before = files_of(shop)
    client = Replay(
        [
            turn(edit('t1', 'sql/stg_payments.sql', *FAILED), gate('t2')),
            said('Counts failed payments too.'),
            turn(
                edit('t3', 'sql/stg_payments.sql', FAILED[1], FAILED[0]),
                edit('t4', 'sql/region_customers.sql', *REGION),
                gate('t5'),
            ),
            said('Adds distinct_orders to region_customers; no governed metric moves.'),
        ]
    )
    change = agent(Project(shop), 'Add a count of distinct orders per region', client=client)
    # The first change moved Order amount and Revenue, which the task did not ask to change.
    refusal = client.requests[2]['messages'][-1]['content']
    assert refusal.startswith("Konstruct's checks refused the change:")
    assert '- Order amount: broken, the task did not ask to change it, and the change moves it' in refusal
    assert '- Revenue: broken, the task did not ask to change it, and the change moves it' in refusal
    assert "gate approved-definition-changed: 'Order amount' is approved" in refusal
    # The second passed: one file, every metric proved unchanged by its formula.
    assert change.passed and change.rounds == 1
    assert sorted(change.files) == ['sql/region_customers.sql']
    assert '+    count(distinct o.order_id) as distinct_orders' in change.patch
    assert change.patch.startswith('--- a/sql/region_customers.sql\n+++ b/sql/region_customers.sql\n')
    check = change.verification
    assert check.gate['passed'] and [c['relation'] for c in check.sql_checks] == ['main.region_customers']
    assert {m.name: m.status for m in check.metrics} == {
        'Customers': 'identical',
        'Order amount': 'identical',
        'Revenue': 'identical',
    }
    description = change.description()
    assert description.startswith('## Change\n\nAdds distinct_orders to region_customers')
    assert '- Gate: passed' in description and '- Revenue: identical' in description
    # The receipt and the patch are written for their owner alone; the project is not touched.
    out = shop / 'konstruct-out'
    for name in ('agent.json', 'agent.patch'):
        assert stat.S_IMODE((out / name).stat().st_mode) == 0o600
    record = json.loads((out / 'agent.json').read_text())
    assert (
        record['format_version'] == 1 and record['passed'] and record['files'] == ['sql/region_customers.sql']
    )
    assert (out / 'agent.patch').read_text() == change.patch
    assert files_of(shop) == before
    # Applying writes the files, and nothing else; the copy is gone.
    assert change.apply() == ['sql/region_customers.sql']
    assert 'distinct_orders' in (shop / 'sql' / 'region_customers.sql').read_text()


def test_a_change_the_task_asks_for_shows_its_values_before_and_after(shop: Path) -> None:
    client = Replay(
        [
            turn(edit('t1', 'sql/stg_payments.sql', *FAILED), gate('t2')),
            said('Order amount and revenue count failed payments.'),
        ]
    )
    change = agent(
        Project(shop),
        'Count failed payments in order amount and revenue',
        client=client,
        intend=['Order amount', 'Revenue'],
    )
    assert change.passed
    metrics = {m.name: m for m in change.verification.metrics}
    amount = metrics['Order amount']
    assert amount.status == 'changed' and amount.intended
    assert amount.before[0][0] == pytest.approx(2339.76) and amount.after[0][0] == pytest.approx(2628.96)
    assert metrics['Customers'].status in ('identical', 'unchanged')
    # The approved definitions the change alters are waived, and said to be, first.
    assert {w['rule'] for w in change.verification.waived} == {'approved-definition-changed'}
    assert change.text().splitlines()[0] == (
        'Verified: the change passed every check Konstruct ran. It changes 2 approved metrics, as asked: '
        'Order amount, Revenue.'
    )
    assert change.description().startswith(
        '**This change changes 2 approved metrics: Order amount, Revenue.**\n\n## Change'
    )


def test_only_the_user_says_which_metrics_a_change_may_move(shop: Path) -> None:
    client = Replay(
        [
            turn(edit('t1', 'sql/stg_payments.sql', *FAILED), gate('t2')),
            said('Order amount counts failed payments.'),
            said('Order amount counts failed payments.'),
        ]
    )
    change = agent(
        Project(shop),
        'Count failed payments',
        client=client,
        intend=['Order amount'],
        limits=Limits(rounds=1),
    )
    refusal = client.requests[2]['messages'][-1]['content']
    assert '- Revenue: broken, the task did not ask to change it' in refusal
    assert 'Order amount: changed' not in refusal and not change.passed
    # The model cannot widen what it may move.
    declared = Replay(
        [
            turn(
                edit('t1', 'sql/stg_payments.sql', *FAILED),
                use('t2', 'run_gate', {'intended': ['Order amount', 'Revenue']}),
            ),
            said('x'),
            said('x'),
        ]
    )
    change = agent(Project(shop), 'Count failed payments', client=declared, limits=Limits(rounds=1))
    assert 'no field intended' in str(change.calls[1]['error']) and not change.passed
    with pytest.raises(QueryError, match='Nope is not a governed metric'):
        agent(Project(shop), 'x', client=Replay([]), intend=['Nope'])


def test_a_metric_that_passed_only_by_its_values_is_said_so(shop: Path) -> None:
    same = ("where status = 'settled'", "where status = 'settled' and amount_cents >= 0")
    client = Replay([turn(edit('t1', 'sql/stg_payments.sql', *same), gate('t2')), said('Adds a guard.')])
    # The approved definitions' formulas change, so the gate holds the change unless the user
    # allows them to move; their values on the copy's data do not.
    change = agent(
        Project(shop), 'Ignore negative payments', client=client, intend=['Order amount', 'Revenue']
    )
    assert change.passed and change.moved() == ([], [])
    shown = "passed only by their values on the copy's data: Customers, Order amount, Revenue"
    assert change.text().splitlines()[1].startswith('Formulas changed, and ' + shown)
    assert shown in change.description()
    # A sum of floating-point values differs in its last bits with the order of its rows.
    assert agent_module._same([[2339.7599999999998, 4]], [[2339.76, 4]])
    assert not agent_module._same([[2339.76, 4]], [[2339.77, 4]]) and not agent_module._same([[1]], [[1, 2]])


def test_the_read_tools_see_the_copy_as_edited(shop: Path) -> None:
    daily = 'create table main.daily as\nselect ordered_at, count(*) as n from main.orders group by 1\n'
    client = Replay(
        [
            turn(use('t0', 'describe', {'ref': 'main.orders'})),
            turn(use('t1', 'edit_file', {'path': 'sql/daily.sql', 'new_text': daily})),
            turn(use('t2', 'describe', {'ref': 'main.daily'})),
            said('Adds a daily count.'),
        ]
    )
    change = agent(Project(shop), 'Add a daily count of orders', client=client)
    assert [c['error'] for c in change.calls] == [None, None, None]


def test_a_check_that_fails_to_run_is_a_refusal_with_a_receipt(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Any, intended: Any) -> Any:
        raise RuntimeError('the gate broke')

    monkeypatch.setattr(agent_module.Verifier, '_run', broken)
    client = Replay([turn(edit('t1', 'sql/region_customers.sql', *REGION)), said('x'), said('x')])
    change = agent(Project(shop), 'Add distinct orders', client=client, limits=Limits(rounds=1))
    assert change.status == 'failed'
    assert any('the gate broke' in p for p in change.verification.problems)
    assert json.loads((shop / 'konstruct-out' / 'agent.json').read_text())['status'] == 'failed'


def test_the_copy_is_bounded_and_its_paths_are_hidden(shop: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = Workspace(Project(shop))
    try:
        scrub = agent_module._scrubber(Project(shop), workspace)
        shown = scrub(f'{workspace.before}/sql/a.sql and {workspace.after}/sql/b.sql')
        assert str(workspace.directory) not in shown and 'sql/a.sql' in shown
    finally:
        workspace.close()
    monkeypatch.setattr(agent_module, 'MAX_COPY_BYTES', 10)
    with pytest.raises(QueryError, match='larger than'):
        Workspace(Project(shop))


def test_a_change_that_never_passes_emits_no_patch(shop: Path) -> None:
    client = Replay(
        [
            turn(edit('t1', 'sql/stg_payments.sql', *FAILED), gate('t2')),
            said('Counts failed payments.'),
            said('Counts failed payments.'),
        ]
    )
    change = agent(Project(shop), 'Count failed payments', client=client, limits=Limits(rounds=1))
    assert change.status == 'failed' and not change.passed
    assert change.patch == '' and change.files == {}
    assert not (shop / 'konstruct-out' / 'agent.patch').exists()
    assert change.text().startswith('NOT VERIFIED: the change did not pass, so no patch is emitted.')
    with pytest.raises(QueryError, match='only a change that passed is applied'):
        change.apply()


def test_a_model_that_edits_nothing_changes_nothing(shop: Path) -> None:
    change = agent(Project(shop), 'Nothing', client=Replay([said('Nothing needs to change.')]))
    assert change.status == 'unchanged' and change.reason == 'the model made no edit'


def test_edits_stay_inside_the_copy(shop: Path, tmp_path: Path) -> None:
    (shop / 'sql' / 'linked.sql').symlink_to(tmp_path / 'outside.sql')
    workspace = Workspace(Project(shop))
    try:
        for path in (
            '../escape.sql',
            '/etc/passwd',
            '.env',
            'sql/../../escape.sql',
            'profiles.yml',
            'konstruct-out/graph.json',
            'data/customers.csv',
            'sql/linked.sql',
            'build.sh',
            'dbt_project.yml',
            'packages.yml',
            'conftest.py',
            'azure-pipelines.yml',
            '.github/workflows/x.yml',
            'data/extra.txt',
            'README.md',
        ):
            with pytest.raises(QueryError):
                workspace.edit({'path': path, 'new_text': 'x'})
        with pytest.raises(QueryError, match='occurs 0 times'):
            workspace.edit({'path': 'sql/orders.sql', 'old_text': 'no such text', 'new_text': 'x'})
        assert workspace.edit({'path': 'models/new.sql', 'new_text': 'select 1\n'}) == {
            'path': 'models/new.sql',
            'created': True,
        }
        with pytest.raises(QueryError, match='no check covers'):
            workspace.edit({'path': 'models/ci.yml', 'new_text': 'trigger: [main]\nsteps: []\n'})
        workspace.edit({'path': 'models/schema.yml', 'new_text': 'version: 2\nmodels: []\n'})
        assert workspace.changes() == {
            'models/new.sql': 'select 1\n',
            'models/schema.yml': 'version: 2\nmodels: []\n',
        }
        assert not (tmp_path / 'outside.sql').exists() and not (shop / 'models').exists()
    finally:
        workspace.close()
    assert not workspace.directory.exists()


def test_apply_refuses_a_file_changed_since_the_copy(shop: Path) -> None:
    client = Replay(
        [turn(edit('t1', 'sql/region_customers.sql', *REGION), gate('t2')), said('Adds a column.')]
    )
    change = agent(Project(shop), 'Add distinct orders per region', client=client)
    assert change.passed
    (shop / 'sql' / 'region_customers.sql').write_text('-- edited meanwhile\n')
    with pytest.raises(QueryError, match='changed since the copy was taken'):
        change.apply()


def test_the_cli_applies_only_a_passing_change(
    shop: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Replay(
        [turn(edit('t1', 'sql/region_customers.sql', *REGION), gate('t2')), said('Adds a column.')]
    )
    monkeypatch.setattr(agent_module, 'AnthropicClient', lambda: client)
    patch = shop.parent / 'change.diff'
    assert main(['-C', str(shop), 'agent', 'Add distinct orders', '--apply', '--patch', str(patch)]) == 0
    out = capsys.readouterr().out
    assert out.startswith('Verified: the change passed every check Konstruct ran.')
    assert 'Wrote 1 file(s), uncommitted: sql/region_customers.sql' in out
    assert '+    count(distinct o.order_id) as distinct_orders' in patch.read_text()
    failing = Replay([turn(edit('t1', 'sql/stg_payments.sql', *FAILED), gate('t2')), said('x'), said('x')])
    monkeypatch.setattr(agent_module, 'AnthropicClient', lambda: failing)
    before = files_of(shop)
    assert (
        main(['-C', str(shop), 'agent', 'Count failed payments', '--rounds', '1', '--apply', '--json']) == 1
    )
    assert json.loads(capsys.readouterr().out)['status'] == 'failed'
    assert files_of(shop) == before
