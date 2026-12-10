"""``konstruct crew``: the roles, the audit, the memory that knows when it is wrong, the bounds and
the replay, offline and deterministic, on a project of plain SQL, CSV files and an Airflow DAG."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from konstruct import Project, QueryError
from konstruct.analysis.memory import Memory
from konstruct.interfaces.claude import FALLBACK_BETA, Replay
from konstruct.interfaces.cli import main
from konstruct.interfaces.crew import (
    CrewRunner,
    crew_ask,
    crew_memory,
    crew_watch,
    replayed,
    split_claims,
)
from konstruct.interfaces.crew_bus import Budget
from konstruct.interfaces.untrusted import UNTRUSTED_CONTENT

from .conftest import git_commit_all

MODEL = 'claude-opus-5-5'
CREW_SHOP = Path(__file__).parent / 'fixtures' / 'crew_shop'
STRICT = Budget(rounds=0)
"""Every answer goes to the Auditor as it was first written: no repair rounds."""


def use(id: str, name: str, given: dict[str, Any]) -> dict[str, Any]:
    return {'type': 'tool_use', 'id': id, 'name': name, 'input': given}


def turn(*blocks: dict[str, Any], stop: str = 'tool_use') -> dict[str, Any]:
    return {
        'content': list(blocks),
        'stop_reason': stop,
        'model': MODEL,
        'usage': {'input_tokens': 1000, 'output_tokens': 100},
    }


def text(value: str) -> dict[str, Any]:
    return {'type': 'text', 'text': value}


def said(value: str) -> dict[str, Any]:
    return turn(text(value), stop='end_turn')


def clock() -> Callable[[], float]:
    return lambda: 0.0


@pytest.fixture(scope='session')
def crew_repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    project = tmp_path_factory.mktemp('crew') / 'crew_shop'
    shutil.copytree(CREW_SHOP, project)
    git_commit_all(project)
    return project


@pytest.fixture
def crew_shop(crew_repository: Path, tmp_path: Path) -> Path:
    project = tmp_path / 'crew_shop'
    shutil.copytree(crew_repository, project, symlinks=True)
    Project(project).build(run_dbt=False, warehouses=False)
    return project


def fresh(crew_repository: Path, at: Path) -> Path:
    shutil.copytree(crew_repository, at, symlinks=True)
    Project(at).build(run_dbt=False, warehouses=False)
    return at


REVENUE = use(
    'a1',
    'run_metric_query',
    {'sql': 'select sum(revenue) as revenue from main.monthly_revenue', 'purpose': 'revenue in total'},
)


def investigation(handwritten: str = 'Revenue was 2,400 last year.') -> list[dict[str, Any]]:
    """The Lead hands the question to the Analyst, who computes revenue and writes two claims, one
    with a number typed by hand; the Auditor judges the other; the Lead briefs."""
    return [
        turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'Compute revenue and explain it.'})),
        turn(REVENUE),
        said(f'- Revenue was {{{{r1}}}} in total, read from `monthly_revenue.revenue`.\n- {handwritten}'),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'r1 is the governed metric'})),
        said('Checked.'),
        said('# Revenue\n\n[Analyst] Revenue was {{r1}} in total, by its governed definition.'),
        turn(use('v2', 'verdict', {'claim': 'c3', 'verdict': 'pass', 'reason': 'r1 states it'})),
        said('Checked.'),
    ]


def outputs(root: Path) -> dict[str, str]:
    found = root / 'konstruct-out' / 'crew'
    return {p.name: p.read_text(encoding='utf-8') for p in sorted(found.iterdir()) if p.is_file()}


# The vertical slice: ask, audit, briefing


def test_a_crew_run_briefs_with_audited_claims_and_receipts(crew_shop: Path) -> None:
    project = Project(crew_shop)
    client = Replay(investigation())
    run = crew_ask(project, 'What was revenue?', client=client, budget=STRICT, clock=clock())
    assert run.status == 'briefed'
    analyst = run.reports[0]
    assert analyst['role'] == 'analyst'
    assert [c.status for c in analyst['claims']] == ['passed', 'struck']
    assert run.briefing[0].status == 'passed' and run.briefing[0].role == 'analyst'
    assert run.briefing[0].heading == 'Revenue'
    assert run.briefing[0].numbers[0]['results'] == ['r1']
    files = outputs(crew_shop)
    assert {'crew.json', 'briefing.md', 'briefing.html'} <= set(files)
    data = json.loads(files['crew.json'])
    assert data['format_version'] == 1 and data['summary']['struck'] == 1
    assert data['results'][0]['agent'] == 'analyst'
    md = files['briefing.md']
    assert '](#r1)' in md and 'passed by the Auditor' in md and '## Struck by the Auditor' in md
    page = files['briefing.html']
    assert 'href="#receipt-r1"' in page and 'id="receipt-r1"' in page and '--ground' in page
    assert '@font-face' in page and 'http' not in page.split('<main>', 1)[1].split('href="#', 1)[0]
    assert [m['kind'] for m in data['messages']][:2] == ['request', 'task']
    assert all(t['agent'] in ('lead', 'analyst', 'auditor') for t in data['turns'])


def test_the_auditor_strikes_a_hand_written_number(crew_shop: Path) -> None:
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    struck = run.reports[0]['claims'][1]
    assert struck.status == 'struck'
    assert '[not verified: 2,400]' in struck.text
    assert any('2,400' in r and 'not a number Konstruct computed' in r for r in struck.reasons)
    # Struck, never softened: it is not in the briefing, and not remembered.
    assert all('2,400' not in c.text for c in run.briefing)
    assert all('2,400' not in i.summary for i in Memory(Project(crew_shop)).items())


HANDWRITTEN = '987,654'
_MARKED = re.compile(r'\\?\[not verified: [^\]\\]*\\?\]')


def unmarked(text: str) -> str:
    """``text`` without the numbers marked as not verified."""
    return _MARKED.sub('', text)


@pytest.mark.parametrize(
    ('kind', 'script'),
    [
        # The Lead's task, in the report the briefing shows.
        (
            'ask',
            [
                turn(
                    use('l1', 'delegate', {'role': 'analyst', 'task': f'Confirm revenue was {HANDWRITTEN}.'})
                ),
                said('Revenue must be computed again.'),
                turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'ok'})),
                said('Checked.'),
                said('Done.'),
                turn(use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'ok'})),
                said('Checked.'),
            ],
        ),
        # The reason an event is not material.
        ('event', [said(f'Not material: revenue is {HANDWRITTEN}, well within its range.')]),
        # The Auditor's reason for striking a claim.
        (
            'ask',
            [
                said('Revenue must be computed again.'),
                turn(
                    use(
                        'v1',
                        'verdict',
                        {'claim': 'c1', 'verdict': 'strike', 'reason': f'it is {HANDWRITTEN}'},
                    )
                ),
                said('Checked.'),
            ],
        ),
        # A claim beyond the most one text may hold.
        (
            'ask',
            [
                turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'Investigate.'})),
                said('\n'.join(f'- Claim {i}.' for i in range(60)) + f'\n- Revenue was {HANDWRITTEN}.'),
                turn(
                    *[
                        use(f'v{i}', 'verdict', {'claim': f'c{i + 1}', 'verdict': 'pass', 'reason': 'ok'})
                        for i in range(60)
                    ]
                ),
                said('Checked.'),
                said('Done.'),
                turn(use('vz', 'verdict', {'claim': 'c62', 'verdict': 'pass', 'reason': 'ok'})),
                said('Checked.'),
            ],
        ),
    ],
)
def test_no_number_an_agent_wrote_reaches_an_output_unaudited(
    crew_shop: Path, kind: str, script: list[dict[str, Any]]
) -> None:
    from konstruct.interfaces.crew import _run

    run = _run(
        Project(crew_shop),
        'What was revenue?' if kind == 'ask' else '- commit: a new commit',
        kind=kind,
        client=Replay(script),
        model=MODEL,
        effort='high',
        budget=Budget(rounds=0, tool_calls=500),
        fallback=True,
        warehouse=None,
        out=None,
        clock=clock(),
        remember=True,
    )
    files = outputs(crew_shop)
    for name in ('briefing.md', 'briefing.html'):
        assert HANDWRITTEN not in unmarked(files[name]), name
    # crew.json holds the transcript as the model sent it, for --replay; the rest is audited.
    whole = json.loads(files['crew.json'])
    for key in ('turns', 'tool_calls'):
        whole.pop(key)
    assert HANDWRITTEN not in unmarked(json.dumps(whole))
    shared = run.to_dict(transcript=False)
    assert 'turns' not in shared and 'tool_calls' not in shared
    assert HANDWRITTEN not in unmarked(json.dumps(shared))
    assert all('template' not in c for r in shared['reports'] for c in r['claims'])
    memory = crew_shop / 'konstruct-out' / 'memory'
    for path in memory.rglob('*.json') if memory.is_dir() else []:
        assert HANDWRITTEN not in unmarked(path.read_text()), path


def test_a_claim_with_no_verdict_is_struck(crew_shop: Path) -> None:
    script = investigation()
    script[3] = said('I am not sure.')
    del script[4]
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(script), budget=STRICT, clock=clock()
    )
    claim = run.reports[0]['claims'][0]
    assert claim.status == 'struck' and 'no verdict' in claim.reasons[0]


def test_a_name_the_graph_does_not_hold_is_struck(crew_shop: Path) -> None:
    script = investigation()
    script[2] = said('- Revenue was {{r1}}, read from `monthly_revenue.profit_margin`.')
    script[3] = said('Nothing to judge.')
    del script[4]
    script[4] = said('Revenue could not be verified.')
    script[5] = turn(use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'ok'}))
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(script), budget=STRICT, clock=clock()
    )
    claim = run.reports[0]['claims'][0]
    assert claim.status == 'struck'
    assert any('profit_margin' in r and 'graph' in r for r in claim.reasons)


def test_a_constant_in_a_query_is_not_a_computed_number(crew_shop: Path) -> None:
    script = [
        turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'Revenue.'})),
        turn(
            use(
                'a1',
                'run_metric_query',
                {'sql': 'select 2339.76 as revenue from main.monthly_revenue limit 1', 'purpose': 'x'},
            ),
            use(
                'a2',
                'run_metric_query',
                {'sql': 'select sum(revenue) + 100 as revenue from main.monthly_revenue', 'purpose': 'y'},
            ),
        ),
        said('- Revenue was {{r1}}.\n- Revenue was {{r2}}.'),
        said('# Briefing\n\nNothing could be verified.'),
        turn(use('v1', 'verdict', {'claim': 'c3', 'verdict': 'pass', 'reason': 'states no number'})),
        said('Done.'),
    ]
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(script), budget=STRICT, clock=clock()
    )
    first, second = run.reports[0]['claims']
    assert first.status == 'struck' and second.status == 'struck', (first.reasons, second.reasons)
    data = json.loads(outputs(crew_shop)['crew.json'])
    assert data['results'][0]['constants'] == ['revenue'] and data['results'][1]['constants'] == ['revenue']


# Security


@pytest.mark.parametrize(
    ('sql', 'why'),
    [
        ("select * from read_csv('.env')", 'hidden'),
        ("select * from read_csv('data/../profiles.yml')", 'credential'),
        ("select * from read_csv('/etc/passwd')", 'inside'),
        ("select * from read_csv('data/customers.csv') c, read_csv('secrets/api_keys.csv')", 'credential'),
        ("select * from read_csv('dags/sql/orders.sql')", 'not a data file'),
        ("select * from read_csv('data/../data/../data/payments.csv')", 'outside|parent|\\.\\.'),
        ("select * from read_text('data/orders.csv')", 'disabled|not a data file'),
    ],
)
def test_a_query_reads_only_the_data_files_the_graph_names(crew_shop: Path, sql: str, why: str) -> None:
    (crew_shop / '.env').write_text('PASSWORD=hunter2hunter2\n')
    runner = CrewRunner(Project(crew_shop))
    with pytest.raises(QueryError, match=why):
        runner.sql(sql, purpose='x')
    assert runner.sql("select count(*) as n from read_csv('data/orders.csv')", purpose='x').rows


def test_the_engineer_edits_only_sql_and_property_files(crew_shop: Path) -> None:
    attempts = [
        ('dags/shop_daily.py', None),
        ('dbt_project.yml', None),
        ('.github/workflows/ci.yml', None),
        ('packages.yml', None),
        ('models/schema.yml', 'name: x\nprofile: prod\n'),
        ('secrets/credentials.sql', None),
    ]
    script: list[dict[str, Any]] = [turn(use('l1', 'delegate', {'role': 'engineer', 'task': 'Tidy.'}))]
    for index, (path, body) in enumerate(attempts):
        script.append(turn(use(f'e{index}', 'edit_file', {'path': path, 'new_text': body or 'x: 1\n'})))
    script += [said('No change could be made.'), said('Checked.'), said('Nothing changed.'), said('Checked.')]
    run = crew_ask(
        Project(crew_shop), 'Tidy the project', client=Replay(script), budget=STRICT, clock=clock()
    )
    edits = [c for c in run.calls if c['tool'] == 'edit_file']
    assert len(edits) == len(attempts) and all(c['error'] for c in edits)
    assert run.change is not None and run.change['status'] == 'unchanged'
    assert not (crew_shop / 'dbt_project.yml').exists()


@pytest.mark.parametrize(
    'leaked',
    [
        'password=hunter2hunter2',
        'DB_PASSWORD=hunter2hunter2',
        'PGPASSWORD=hunter2hunter2',
        'SNOWFLAKE_PASSWORD: "hunter2hunter2-4815162342"',
        'AWS_SECRET_ACCESS_KEY=hunter2hunter2/4815162342',
        'aws_secret_access_key = hunter2hunter2',
        'Authorization: Basic aHVudGVyMmh1bnRlcjI=',
    ],
)
def test_secrets_never_reach_the_outputs_or_the_memory(crew_shop: Path, leaked: str) -> None:
    secret = 'AKIAABCDEFGHIJKLMNOP'
    # A secret holding digits is taken out before the guard marks the numbers of a claim, so no
    # mark repeats any of it.
    script = investigation(f'The key {secret} and {leaked} were in the logs.')
    run = crew_ask(
        Project(crew_shop),
        f'What was revenue? My key is {secret}',
        client=Replay(script),
        budget=STRICT,
        clock=clock(),
    )
    assert run.status == 'briefed'
    written = list((crew_shop / 'konstruct-out' / 'crew').iterdir()) + list(
        (crew_shop / 'konstruct-out' / 'memory').rglob('*')
    )
    for path in written:
        if path.is_file():
            data = path.read_text(encoding='utf-8', errors='replace')
            assert secret not in data, path
            for part in ('hunter2hunter2', '4815162342', 'aHVudGVyMmh1bnRlcjI'):
                assert part not in data, (path, part)
    assert '[REDACTED]' in outputs(crew_shop)['crew.json']


def test_every_tool_result_and_report_is_marked_untrusted(crew_shop: Path) -> None:
    client = Replay(investigation())
    crew_ask(Project(crew_shop), 'What was revenue?', client=client, budget=STRICT, clock=clock())
    lead_second = client.requests[5]
    results = [
        b
        for m in lead_second['messages']
        if m['role'] == 'user' and isinstance(m['content'], list)
        for b in m['content']
    ]
    delegated = json.loads(results[0]['content'])
    assert delegated['untrusted_content'] == UNTRUSTED_CONTENT
    assert delegated['passed'][0]['cite_as'].startswith('Revenue was {{r1}}')
    assert 'untrusted_content' in client.requests[0]['messages'][0]['content']


def test_requests_follow_the_messages_api_rules(crew_shop: Path) -> None:
    client = Replay(investigation())
    crew_ask(Project(crew_shop), 'What was revenue?', client=client, budget=STRICT, clock=clock())
    for request in client.requests:
        assert request['model'] == MODEL
        assert request['thinking'] == {'type': 'adaptive'}
        assert request['output_config'] == {'effort': 'high'}
        assert request['tool_choice'] == {'type': 'auto'}
        assert request['betas'] == [FALLBACK_BETA] and request['fallbacks'] == 'default'
        assert request['system'][0]['cache_control'] == {'type': 'ephemeral'}
        assert all(t['eager_input_streaming'] for t in request['tools'])
        assert request['tools'][-1]['cache_control'] == {'type': 'ephemeral'}
    tools = {t['name'] for t in client.requests[0]['tools']}
    assert tools == {'delegate', 'define', 'list', 'recall_memory', 'search', 'settle_memory'}
    analyst = {t['name'] for t in client.requests[1]['tools']}
    assert {'run_metric_query', 'trace', 'whymoved', 'history', 'simulate', 'recall_memory'} <= analyst
    assert 'edit_file' not in analyst and 'delegate' not in analyst
    auditor = {t['name'] for t in client.requests[3]['tools']}
    assert {'verdict', 'receipt', 'trace', 'check_sql'} <= auditor and 'run_metric_query' not in auditor


def test_a_tool_call_is_never_left_unanswered(crew_shop: Path) -> None:
    cut = turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'x'}), stop='max_tokens')
    bad = turn(use('l2', 'delegate', {'role': 'nobody', 'task': 'x'}))
    client = Replay([cut, bad, said('Nothing could be verified.'), said('Checked.')])
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=client, budget=Budget(rounds=1), clock=clock()
    )
    second = client.requests[1]['messages'][-1]['content']
    assert second[0] == {
        'type': 'tool_result',
        'tool_use_id': 'l1',
        'is_error': True,
        'content': 'The call was cut off at the output limit and not run.',
    }
    third = client.requests[2]['messages'][-1]['content']
    assert third[0]['tool_use_id'] == 'l2' and third[0]['is_error'] is True
    assert not run.reports


def test_a_refusal_stops_the_run(crew_shop: Path) -> None:
    refused = {**turn(text(''), stop='refusal'), 'stop_details': {'category': 'cyber'}}
    run = crew_ask(Project(crew_shop), 'What was revenue?', client=Replay([refused]), clock=clock())
    assert run.status == 'refused' and 'cyber' in run.reason
    assert (crew_shop / 'konstruct-out' / 'crew' / 'crew.json').is_file()


# Bounds and replay


def test_budgets_stop_a_run_cleanly(crew_shop: Path) -> None:
    client = Replay(investigation())
    run = crew_ask(
        Project(crew_shop),
        'What was revenue?',
        client=client,
        budget=Budget(requests=2, files=1),
        clock=clock(),
    )
    assert run.status == 'stopped' and 'budget of 2 requests' in run.reason
    assert len(client.requests) == 2
    assert run.reports[0]['status'] == 'stopped' and not run.reports[0]['claims']
    assert list((crew_shop / 'konstruct-out' / 'crew').iterdir()) == [
        crew_shop / 'konstruct-out' / 'crew' / 'crew.json'
    ]
    data = json.loads(outputs(crew_shop)['crew.json'])
    assert data['spend']['requests'] == 2 and data['spend']['stopped']
    # Each call the model made was answered before the run stopped.
    lead = client.requests[1]['messages']
    assert lead[-1]['role'] == 'user'


def test_every_request_is_given_at_most_the_time_the_run_has_left(crew_shop: Path) -> None:
    ticks = iter(range(0, 10_000, 7))
    client = Replay(investigation())
    crew_ask(
        Project(crew_shop),
        'What was revenue?',
        client=client,
        budget=Budget(seconds=60, rounds=0),
        clock=lambda: float(next(ticks)),
    )
    given = [t for t in client.timeouts if t is not None]
    assert given and len(given) == len(client.timeouts) and all(0 < t <= 60 for t in given)
    assert given == sorted(given, reverse=True)


def test_the_dollar_budget_keeps_room_for_the_largest_next_request(crew_shop: Path) -> None:
    # One turn of the model may write 64,000 tokens: at $20 per million, $1.28. A budget of $1
    # cannot pay for one, so none is sent.
    client = Replay(investigation())
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=client, budget=Budget(dollars=1.0), clock=clock()
    )
    assert run.status == 'stopped' and '$1' in run.reason and client.requests == []


def test_a_model_without_a_known_rate_is_refused(crew_shop: Path) -> None:
    with pytest.raises(QueryError, match='rate'):
        crew_ask(
            Project(crew_shop),
            'What was revenue?',
            client=Replay(investigation()),
            model='claude-unknown-9',
            clock=clock(),
        )


def test_a_fallback_model_without_a_known_rate_stops_the_run(crew_shop: Path) -> None:
    script = investigation()
    script[0] = {**script[0], 'model': 'claude-unknown-9'}
    run = crew_ask(Project(crew_shop), 'What was revenue?', client=Replay(script), clock=clock())
    assert run.status == 'stopped' and 'claude-unknown-9' in run.reason


def test_the_time_and_delegation_bounds(crew_shop: Path) -> None:
    ticks = iter(range(0, 10_000, 100))
    run = crew_ask(
        Project(crew_shop),
        'What was revenue?',
        client=Replay(investigation()),
        budget=Budget(seconds=150),
        clock=lambda: float(next(ticks)),
    )
    assert run.status == 'stopped' and 'seconds' in run.reason
    script = [turn(use(f'l{i}', 'delegate', {'role': 'steward', 'task': 'x'})) for i in range(2)]
    script.insert(1, said('No drift.'))
    script.insert(2, said('Checked.'))
    script.append(said('Done.'))
    script.append(said('Checked.'))
    run = crew_ask(
        Project(crew_shop),
        'Check definitions',
        client=Replay(script),
        budget=Budget(delegations=1, rounds=0),
        clock=clock(),
    )
    assert any('budget of 1 delegations' in str(c['error']) for c in run.calls)


def test_a_replayed_crew_run_is_deterministic(crew_repository: Path, tmp_path: Path) -> None:
    first = fresh(crew_repository, tmp_path / 'one')
    second = fresh(crew_repository, tmp_path / 'two')
    third = fresh(crew_repository, tmp_path / 'three')
    crew_ask(
        Project(first), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    crew_ask(
        Project(second), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    recorded = first / 'konstruct-out' / 'crew' / 'crew.json'
    crew_ask(Project(third), 'What was revenue?', client=replayed(recorded), budget=STRICT, clock=clock())

    def normal(root: Path) -> dict[str, str]:
        return {k: v.replace(str(root), '<root>') for k, v in outputs(root).items()}

    assert normal(first) == normal(second) == normal(third)
    assert normal(first)['crew.json'] == normal(third)['crew.json']


def test_the_cli_replays_a_run(
    crew_repository: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = fresh(crew_repository, tmp_path / 'one')
    second = fresh(crew_repository, tmp_path / 'two')
    crew_ask(
        Project(first), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    recorded = tmp_path / 'recorded.json'
    shutil.copy(first / 'konstruct-out' / 'crew' / 'crew.json', recorded)
    status = main(
        [
            'crew',
            'ask',
            'What was revenue?',
            '--path',
            str(second),
            '--replay',
            str(recorded),
            '--rounds',
            '0',
            '--json',
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert status == 0 and out['status'] == 'briefed' and out['summary']['struck'] == 1


# Memory that knows when it is wrong


def test_a_memory_item_goes_stale_when_an_upstream_formula_changes(crew_shop: Path) -> None:
    project = Project(crew_shop)
    run = crew_ask(project, 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock())
    memory = Memory(Project(crew_shop))
    items = memory.items()
    assert len(items) == 2 and all(i.fresh for i in items)
    assert {p[0] for p in memory.get(items[0].id).pins} >= {
        'column:table.main.monthly_revenue#revenue',
        'term:term.revenue',
        'file:data/payments.csv',
    }
    assert run.memory['remembered'] == [i.id[:8] for i in items]

    # Upstream of revenue, two models away, the amount is reformulated.
    sql = crew_shop / 'dags' / 'sql' / 'stg_payments.sql'
    sql.write_text(sql.read_text().replace('/ 100 as amount', '/ 1000 as amount'))
    Project(crew_shop).build(update=True, run_dbt=False, warehouses=False)
    stale = Memory(Project(crew_shop)).refresh()
    assert {i.id for i in stale} == {i.id for i in items}
    change = next(c for c in stale[0].changes if c['key'] == 'column:table.main.monthly_revenue#revenue')
    assert '/ 100)' in change['formula_before'] and '/ 1000)' in change['formula_after']
    assert (
        stale[0].why_stale()[0].startswith('the formula of column table.main.monthly_revenue#revenue changed')
    )

    # A later run is shown the item as stale, without its number, and the Lead drops it.
    old = items[0].id[:8]
    client = Replay(
        [
            turn(
                use(
                    'l1', 'settle_memory', {'item': old, 'action': 'dropped', 'reason': 'its formula changed'}
                )
            ),
            said('Revenue must be computed again.'),
            turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'states no number'})),
            said('Checked.'),
        ]
    )
    later = crew_ask(Project(crew_shop), 'What was revenue?', client=client, budget=STRICT, clock=clock())
    prompt = client.requests[0]['messages'][0]['content']
    assert 'STALE' in prompt and old in prompt and '/ 1000' in prompt
    assert '2,339.76' not in prompt and '2339.76' not in prompt
    shown = {s['item']: s for s in later.memory['stale']}
    assert shown[old]['settled'] == 'dropped'
    assert Memory(Project(crew_shop)).get(items[0].id).status == 'dropped'
    md = outputs(crew_shop)['briefing.md']
    assert '## Memory caught stale' in md and 'the formula of column' in md


def test_a_stale_memory_is_never_recalled_as_fact(crew_shop: Path) -> None:
    crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    sql = crew_shop / 'data' / 'payments.csv'
    sql.write_text(sql.read_text() + '99,1,100000,settled\n')
    found = crew_memory(Project(crew_shop), 'revenue')
    assert found['counts'] == {'stale': 2}
    for item in found['items']:
        assert item['status'] == 'stale' and 'body' not in item
        assert '[stale]' in item['summary'] and '2,339' not in item['summary']
        assert any('data file data/payments.csv' in w for w in item['why_stale'])
    script = [
        turn(use('l1', 'recall_memory', {'text': 'revenue'})),
        said('Revenue must be computed again.'),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'ok'})),
        said('Checked.'),
    ]
    client = Replay(script)
    crew_ask(Project(crew_shop), 'What was revenue?', client=client, budget=STRICT, clock=clock())
    recalled = json.loads(client.requests[1]['messages'][-1]['content'][0]['content'])
    assert recalled['untrusted_content'] == UNTRUSTED_CONTENT
    assert all(i['status'].startswith('STALE') and 'claim' not in i for i in recalled['items'])


def remembered(root: Path, sql: str | None, claim: str) -> list[str]:
    """The Analyst states ``claim``, after running ``sql`` when given; the Auditor passes it."""
    script = [turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'Investigate.'}))]
    if sql is not None:
        script.append(turn(use('a1', 'run_metric_query', {'sql': sql, 'purpose': 'count'})))
    script += [
        said(claim),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'ok'})),
        said('Checked.'),
        said('Done.'),
        turn(use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'ok'})),
        said('Checked.'),
    ]
    run = crew_ask(
        Project(root), 'Tell me about orders.', client=Replay(script), budget=STRICT, clock=clock()
    )
    assert run.status == 'briefed'
    return list(run.memory['remembered'])


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


@pytest.mark.parametrize(
    ('sql', 'claim', 'change', 'goes_stale'),
    [
        # A count reads no column, but rests on the rows of the relation it counts.
        (
            'select count(*) as n from main.orders',
            'There are {{r1}} orders.',
            ('orders.sql', 'group by o.id', "where o.status <> 'returned'\ngroup by o.id"),
            True,
        ),
        (
            'select * from main.region_customers',
            'The first region has {{r1.customers[1]}} customers.',
            ('region_customers.sql', 'count(distinct c.id)', 'count(c.id)'),
            True,
        ),
        # A claim with no number rests on the nodes it names, and on the rows of their relations.
        (
            None,
            '`monthly_revenue.revenue` is the sum of `orders.amount` over orders not cancelled.',
            ('monthly_revenue.sql', "where status <> 'cancelled'", "where status not in ('cancelled', 'x')"),
            True,
        ),
        (
            None,
            '`monthly_revenue.revenue` is the sum of `orders.amount` over orders not cancelled.',
            ('monthly_revenue.sql', '-- Revenue by month', '-- Revenue (in pounds) by month'),
            False,
        ),
        # A model deleted takes what was said of it with it.
        (
            'select sum(customers) as customers from main.region_customers',
            'There are {{r1}} customers, from `region_customers.customers`.',
            ('region_customers.sql', None, None),
            True,
        ),
    ],
)
def test_a_memory_item_rests_on_every_relation_and_node_it_names(
    crew_shop: Path, sql: str | None, claim: str, change: tuple[str, str | None, str | None], goes_stale: bool
) -> None:
    ids = remembered(crew_shop, sql, claim)
    memory = Memory(Project(crew_shop))
    finding = next(i for i in memory.items() if i.kind == 'finding')
    assert finding.id[:8] in ids and memory.get(finding.id).pins
    name, old, new = change
    path = crew_shop / 'dags' / 'sql' / name
    if old is None:
        path.unlink()
    else:
        assert new is not None
        edit(path, old, new)
    # crew watch brings the graph up to date with the files, a deleted one included.
    crew_watch(Project(crew_shop), client=Replay([]), once=True)
    memory = Memory(Project(crew_shop))
    memory.refresh()
    assert memory.get(finding.id).status == ('stale' if goes_stale else 'fresh')


def test_an_item_that_rests_on_nothing_is_not_remembered(crew_shop: Path) -> None:
    ids = remembered(crew_shop, None, 'Orders are placed by customers.')
    run = json.loads(outputs(crew_shop)['crew.json'])
    assert ids == [] and Memory(Project(crew_shop)).items() == []
    assert sorted(run['memory']['unpinned']) == ['c1', 'c2']
    with pytest.raises(ValueError, match='rests on no fact'):
        Memory(Project(crew_shop)).remember('finding', {'text': 'x'}, [], 'x')


def test_a_reverified_item_is_replaced_by_the_item_that_holds_its_result(crew_shop: Path) -> None:
    crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    old = next(i for i in Memory(Project(crew_shop)).items() if i.kind == 'finding')
    edit(crew_shop / 'dags' / 'sql' / 'stg_payments.sql', '/ 100 as amount', '/ 1000 as amount')
    Project(crew_shop).build(run_dbt=False, warehouses=False)
    settle = {'item': old.id[:8], 'action': 'reverified', 'reason': 'r1 states it again', 'results': ['r1']}
    script = [
        turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'Compute revenue again.'})),
        turn(REVENUE),
        said('Revenue was {{r1}} in total, read from `monthly_revenue.revenue`.'),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'r1'})),
        said('Checked.'),
        turn(use('l2', 'settle_memory', settle)),
        said('Revenue was {{r1}} in total, by its governed definition.'),
        turn(use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'r1'})),
        said('Checked.'),
    ]
    run = crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(script), budget=STRICT, clock=clock()
    )
    memory = Memory(Project(crew_shop))
    replaced = memory.get(old.id)
    assert replaced.status == 'superseded' and replaced.replaced_by is not None
    again = memory.get(replaced.replaced_by)
    assert again.kind == 'finding' and again.body is not None and again.body['results'] == ['r1']
    assert run.memory['settled'][0]['action'] == 'reverified'


def test_two_crews_at_once_keep_a_stale_mark(crew_shop: Path) -> None:
    from konstruct._core import MemoryStore

    at = crew_shop / 'konstruct-out' / 'memory'
    first = MemoryStore(at)
    item, _ = first.add('finding', '{}', [('column:x', 'd1')], 'x')
    first.save()
    running = MemoryStore(at)
    marking = MemoryStore(at)
    marking.invalidate({'column:x': 'd2'})
    marking.save()
    running.add('answer', '{}', [('column:y', 'e1')], 'y')
    running.save()
    entry = MemoryStore(at).entry(item)
    assert entry is not None and entry['status'] == 'stale'


def test_the_steward_sees_definition_drift(crew_shop: Path) -> None:
    crew_watch(Project(crew_shop), client=Replay([]), once=True, build=False)
    definitions = crew_shop / 'definitions.yml'
    definitions.write_text(definitions.read_text().replace('in pounds', 'in pounds sterling', 1))
    Project(crew_shop).build(update=True, run_dbt=False, warehouses=False)
    script = [
        turn(use('l1', 'delegate', {'role': 'steward', 'task': 'Check the definitions for drift.'})),
        turn(use('s1', 'definition_drift', {})),
        said('The definition of `Revenue` changed since the crew last looked.'),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'definition_drift shows it'})),
        said('Checked.'),
        said('[Steward] The definition of Revenue changed.'),
        turn(use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'the steward found it'})),
        said('Checked.'),
    ]
    client = Replay(script)
    run = crew_ask(
        Project(crew_shop), 'Has any definition drifted?', client=client, budget=STRICT, clock=clock()
    )
    drift = json.loads(client.requests[2]['messages'][-1]['content'][0]['content'])
    changed = [t['term'] for t in drift['terms'] if t['changed']]
    assert changed == ['Revenue'] and drift['compared']
    assert run.briefing[0].role == 'steward' and run.briefing[0].status == 'passed'


# The Engineer and the gate


def test_the_engineers_patch_is_refused_when_it_moves_an_approved_metric_not_named(crew_shop: Path) -> None:
    project = Project(crew_shop)
    script = [
        turn(use('l1', 'delegate', {'role': 'engineer', 'task': 'Add a 20% uplift to the payment amount.'})),
        turn(
            use(
                'e1',
                'edit_file',
                {
                    'path': 'dags/sql/stg_payments.sql',
                    'old_text': '/ 100 as amount',
                    'new_text': '/ 100 * 1.2 as amount',
                },
            )
        ),
        turn(use('e2', 'run_gate', {})),
        said('The payment amount now carries the uplift.'),
        said('Nothing to check.'),
        said('The change was refused by the gate: it moves Revenue, which the request did not name.'),
        turn(use('v1', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'the gate refused it'})),
        said('Checked.'),
    ]
    client = Replay(script)
    before = (crew_shop / 'dags' / 'sql' / 'stg_payments.sql').read_text()
    run = crew_ask(
        project,
        'Make order amount include a 20% uplift',
        client=client,
        budget=STRICT,
        clock=clock(),
        intend=['order amount'],
    )
    gate = json.loads(client.requests[3]['messages'][-1]['content'][0]['content'])
    assert gate['passed'] is False and any('Revenue' in p for p in gate['problems'])
    assert run.change is not None and run.change['status'] == 'refused by the gate'
    assert run.change['intended'] == ['Order amount']
    assert any('Revenue' in p for p in run.change['problems'])
    assert run.change['patch'] == ''
    files = outputs(crew_shop)
    assert 'change.patch' not in files and 'pr.md' not in files
    assert (crew_shop / 'dags' / 'sql' / 'stg_payments.sql').read_text() == before


def test_the_engineers_patch_passes_when_the_request_names_what_it_moves(crew_shop: Path) -> None:
    script = [
        turn(use('l1', 'delegate', {'role': 'engineer', 'task': 'Add the uplift.'})),
        turn(
            use(
                'e1',
                'edit_file',
                {
                    'path': 'dags/sql/stg_payments.sql',
                    'old_text': '/ 100 as amount',
                    'new_text': '/ 100 * 1.2 as amount',
                },
            )
        ),
        turn(use('e2', 'run_gate', {})),
        said('The payment amount now carries the uplift.'),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'the patch does it'})),
        said('Checked.'),
        said('[Engineer] A change adds the uplift to order amount and revenue.'),
        turn(
            use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'the change passed the gate'})
        ),
        said('Checked.'),
    ]
    run = crew_ask(
        Project(crew_shop),
        'Add a 20% uplift to order amount and revenue',
        client=Replay(script),
        budget=STRICT,
        clock=clock(),
        intend=['Order amount', 'Revenue'],
    )
    assert run.change is not None and run.change['status'] == 'passed', run.change
    files = outputs(crew_shop)
    assert '+    cast(amount_cents as decimal(14, 2)) / 100 * 1.2 as amount' in files['change.patch']
    assert '## Change' in files['pr.md'] and 'Verified by Konstruct' in files['pr.md']
    assert any(i.kind == 'decision' for i in Memory(Project(crew_shop)).items())


def test_the_change_description_holds_no_number_written_by_hand(crew_shop: Path) -> None:
    script = [
        turn(use('l1', 'delegate', {'role': 'engineer', 'task': 'Add the uplift.'})),
        turn(
            use(
                'e1',
                'edit_file',
                {
                    'path': 'dags/sql/stg_payments.sql',
                    'old_text': '/ 100 as amount',
                    'new_text': '/ 100 * 1.2 as amount',
                },
            )
        ),
        turn(use('e2', 'run_gate', {})),
        said(f'The payment amount now carries the uplift, so revenue is {HANDWRITTEN}.'),
        said('[Engineer] A change adds the uplift to order amount and revenue.'),
        turn(use('v2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'the gate passed it'})),
        said('Checked.'),
    ]
    run = crew_ask(
        Project(crew_shop),
        'Add a 20% uplift to order amount and revenue',
        client=Replay(script),
        budget=STRICT,
        clock=clock(),
        intend=['Order amount', 'Revenue'],
    )
    assert run.change is not None and run.change['status'] == 'passed', run.change
    files = outputs(crew_shop)
    assert '## Change' in files['pr.md'] and '[not verified: 987,654]' in files['pr.md']
    for name, data in files.items():
        if name != 'crew.json':
            assert HANDWRITTEN not in unmarked(data), name
    decision = next(i for i in Memory(Project(crew_shop)).items() if i.kind == 'decision')
    body = Memory(Project(crew_shop)).get(decision.id)
    assert HANDWRITTEN not in unmarked(json.dumps(body.body)) and HANDWRITTEN not in unmarked(
        decision.summary
    )
    # A decision rests on the files it changes and the metrics it was allowed to move.
    keys = {p[0] for p in body.pins}
    assert 'file:dags/sql/stg_payments.sql' in keys and 'metric:Revenue' in keys


# Watch


def test_watch_wakes_on_a_build_and_the_lead_judges_it(crew_shop: Path) -> None:
    first = crew_watch(Project(crew_shop), client=Replay([]), once=True, build=False)
    assert first.passes == 1 and not first.runs
    sql = crew_shop / 'dags' / 'sql' / 'monthly_revenue.sql'
    sql.write_text(sql.read_text().replace("where status <> 'cancelled'", "where status <> 'returned'"))
    script = [
        said('Not material: a test project.'),
    ]
    watch = crew_watch(Project(crew_shop), client=Replay(script), once=True)
    kinds = [e['kind'] for e in watch.events]
    assert 'build' in kinds
    assert watch.runs[0].status == 'not_material' and watch.runs[0].reason == 'a test project.'
    assert not watch.runs[0].briefing


def test_watch_records_a_run_that_failed_and_carries_on(crew_shop: Path) -> None:
    crew_watch(Project(crew_shop), client=Replay([]), once=True, build=False)
    edit(crew_shop / 'dags' / 'sql' / 'stg_payments.sql', '/ 100 as amount', '/ 1000 as amount')
    watch = crew_watch(Project(crew_shop), client=Replay([]), max_passes=2, interval=1, sleep=lambda s: None)
    assert watch.passes == 2 and len(watch.runs) == 1
    assert watch.runs[0].status == 'failed' and 'no more turns' in watch.runs[0].reason
    state = json.loads((crew_shop / 'konstruct-out' / 'crew' / 'watch.json').read_text())
    assert 'columns' in state and watch.to_dict()['runs'][0]['status'] == 'failed'


def test_the_engineers_copy_is_removed_when_the_run_is_terminated(
    crew_shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal
    import tempfile

    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(scratch))
    before = signal.getsignal(signal.SIGTERM)

    def terminate(request: Any) -> dict[str, Any]:
        assert list(scratch.glob('konstruct-agent-*'))
        os.kill(os.getpid(), signal.SIGTERM)
        return said('never read')

    script: list[Any] = [
        turn(use('l1', 'delegate', {'role': 'engineer', 'task': 'Add the uplift.'})),
        turn(
            use(
                'e1',
                'edit_file',
                {'path': 'dags/sql/stg_payments.sql', 'old_text': '/ 100', 'new_text': '/ 100 * 1.2'},
            )
        ),
        terminate,
    ]
    with pytest.raises(SystemExit):
        crew_ask(Project(crew_shop), 'Add an uplift', client=Replay(script), budget=STRICT, clock=clock())
    assert not list(scratch.glob('konstruct-agent-*'))
    assert signal.getsignal(signal.SIGTERM) == before


@pytest.mark.parametrize('linked', ['crew', 'memory'])
def test_the_crew_never_writes_through_a_link(crew_shop: Path, tmp_path: Path, linked: str) -> None:
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (crew_shop / 'konstruct-out' / linked).symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises((QueryError, ValueError), match='link'):
        crew_ask(
            Project(crew_shop),
            'What was revenue?',
            client=Replay(investigation()),
            budget=STRICT,
            clock=clock(),
        )
    assert list(elsewhere.iterdir()) == []


def test_watch_sees_a_metric_outside_its_band(crew_shop: Path) -> None:
    memory = Memory(Project(crew_shop))
    for value in (100.0, 101.0, 99.0, 100.0, 100.5):
        memory.observe('metric:term.order_amount', value)
    script = [
        turn(use('l1', 'recall_memory', {'text': 'revenue'})),
        said('Order amount is {{r1}}, far outside its usual range.'),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'r1 is the governed metric'})),
        said('Checked.'),
    ]
    watch = crew_watch(Project(crew_shop), client=Replay(script), once=True, build=False)
    metric = [e for e in watch.events if e['kind'] == 'metric']
    assert metric and metric[0]['data']['term'] == 'term.order_amount'
    run = watch.runs[0]
    assert run.status == 'briefed' and run.briefing[0].status == 'passed'
    assert run.results[0]['agent'] == 'watch'


# Pieces


def test_claims_are_paragraphs_and_list_items() -> None:
    assert split_claims('# A\n\nOne\ntwo.\n\n- three\n- four\n\n## B\n1. five') == [
        ('A', 'One\ntwo.'),
        ('A', 'three'),
        ('A', 'four'),
        ('B', 'five'),
    ]


def test_crew_memory_lists_and_matches(crew_shop: Path) -> None:
    crew_ask(
        Project(crew_shop), 'What was revenue?', client=Replay(investigation()), budget=STRICT, clock=clock()
    )
    found = crew_memory(Project(crew_shop))
    assert found['counts'] == {'fresh': 2} and len(found['items']) == 2
    assert found['items'][0]['body']['results'] == ['r1']
    assert crew_memory(Project(crew_shop), 'revenue', statuses=['stale'])['items'] == []
