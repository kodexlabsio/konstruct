"""``konstruct ask``: the manual tool loop with a recorded conversation, the answer guard's
refusals and repairs, the receipt, and the bounds, offline and deterministic."""

from __future__ import annotations

import hashlib
import json
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from konstruct import Project, QueryError
from konstruct.interfaces import ask as ask_module
from konstruct.interfaces.ask import ask, read_project_file
from konstruct.interfaces.claude import (
    FALLBACK_BETA,
    AnthropicClient,
    ClaudeError,
    ClaudeUnavailable,
    Conversation,
    Limits,
    Replay,
    Tool,
    Turn,
    Usage,
    validate,
)
from konstruct.interfaces.cli import main
from konstruct.interfaces.untrusted import UNTRUSTED_CONTENT

MODEL = 'claude-opus-5-5'


def use(id: str, name: str, given: dict[str, Any]) -> dict[str, Any]:
    return {'type': 'tool_use', 'id': id, 'name': name, 'input': given}


def turn(*blocks: dict[str, Any], stop: str = 'tool_use', **usage: int) -> dict[str, Any]:
    return {
        'content': list(blocks),
        'stop_reason': stop,
        'model': MODEL,
        'usage': {'input_tokens': 1000, 'output_tokens': 100, **usage},
    }


def text(value: str) -> dict[str, Any]:
    return {'type': 'text', 'text': value}


def said(value: str) -> dict[str, Any]:
    return turn(text(value), stop='end_turn')


TOTAL = use('t1', 'run_metric_query', {'metric': 'order amount', 'purpose': 'the total'})
MONTHLY = use(
    't2',
    'run_metric_query',
    {'sql': 'select month, revenue, orders from main.monthly_revenue order by month', 'purpose': 'by month'},
)


def files_of(root: Path) -> dict[str, str]:
    """Every file of the project outside its outputs, by its digest."""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob('*'))
        if p.is_file() and 'konstruct-out' not in p.relative_to(root).parts
    }


def test_a_hallucinated_number_is_refused_and_repaired(shop: Path) -> None:
    before = files_of(shop)
    client = Replay(
        [
            turn(text('Looking up the definition.'), use('t0', 'define', {'ref': 'order amount'}), TOTAL),
            said('Total order amount was £2,339.76 over 40 orders.'),
            said(
                'Total order amount, cancelled orders excluded as its approved definition requires, was £{{r1 | number:2}}.'
            ),
        ]
    )
    answer = ask(Project(shop), 'What is the total order amount?', client=client)
    assert answer.status == 'verified' and answer.verified
    assert answer.answer == (
        'Total order amount, cancelled orders excluded as its approved definition requires, was £2,339.76.'
    )
    assert answer.rounds == 1
    # The refusal went back to the model with each reason and the reference that gives the number.
    feedback = client.requests[2]['messages'][-1]['content']
    assert '"£2,339.76": £2,339.76 is written by hand: write the reference {{r1}}' in feedback
    assert '"40": 40 is written by hand and no result Konstruct computed gives it' in feedback
    [number] = answer.numbers
    assert (number['text'], number['results'], number['expression']) == ('2,339.76', ['r1'], 'r1')
    [result] = answer.cited()
    assert result.metric == 'Order amount' and result.passed
    assert "WHERE\n  orders.status <> 'cancelled'" in result.sql
    assert result.lineage == ['data/payments.csv.amount_cents', 'data/orders.csv.status']
    shown = answer.text()
    assert shown.startswith('Verified: every number below was computed by Konstruct.')
    assert 'was £2,339.76 [r1].' in shown
    assert "definition: Order amount (approved), requires orders.status <> 'cancelled'" in shown
    assert 'check_sql: passed' in shown
    # ask.json is written for its owner alone; the project's own files are not touched.
    written = shop / 'konstruct-out' / 'ask.json'
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    record = json.loads(written.read_text())
    assert record['format_version'] == 1 and record['verified'] and record['cited'] == ['r1']
    assert record['usage']['requests'] == 3 and record['usage']['cost_usd'] is not None
    assert files_of(shop) == before


def test_arithmetic_is_recomputed_by_konstruct(shop: Path) -> None:
    client = Replay(
        [
            turn(MONTHLY),
            said(
                'Revenue rose from £{{r1.revenue[1] | number:2}} in January to £{{r1.revenue[2] | number:2}} in '
                'February, up {{(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1] | percent:1}}, a rise of '
                '£{{r1.revenue[2] - r1.revenue[1] | number:2}}.'
            ),
        ]
    )
    answer = ask(Project(shop), 'How did revenue change from January to February 2026?', client=client)
    assert answer.verified, answer.refused
    assert answer.answer == (
        'Revenue rose from £308.37 in January to £581.41 in February, up 88.5%, a rise of £273.04.'
    )
    assert answer.numbers[2]['expression'] == '(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1]'
    # The dates and the year in the question and the answer are not numbers the guard checks.
    assert answer.refused == []


def test_a_percentage_written_by_hand_is_refused_with_its_expression(shop: Path) -> None:
    client = Replay(
        [turn(MONTHLY), said('Revenue grew 88.5% in February.'), said('Revenue grew 88.5% in February.')]
    )
    answer = ask(Project(shop), 'How did revenue grow?', client=client, limits=Limits(rounds=1))
    assert answer.status == 'unverified' and not answer.verified
    assert answer.answer == 'Revenue grew [not verified: 88.5%] in February.'
    assert answer.text().startswith('NOT VERIFIED: the answer guard refused 1 number(s)')


def test_a_query_that_departs_from_the_definition_is_stated(shop: Path) -> None:
    client = Replay(
        [
            turn(
                use(
                    't1',
                    'run_metric_query',
                    {'sql': 'select sum(amount) as total from main.orders', 'purpose': 'x'},
                )
            ),
            said('Order amount was £{{r1 | number:2}}.'),
        ]
    )
    answer = ask(Project(shop), 'What is the order amount?', client=client)
    [result] = answer.results
    assert not result.passed and result.corrected and "status <> 'cancelled'" in result.corrected
    assert answer.verified and answer.answer == 'Order amount was £2,590.60.'
    [deviation] = answer.deviations
    assert deviation.startswith('r1 does not follow the governed definition: ')
    assert "requires orders.status <> 'cancelled'" in deviation
    assert 'Departures from the governed definitions:' in answer.text()
    # The model saw the verdict and the governed fix with the rows.
    shown = json.loads(client.requests[1]['messages'][-1]['content'][0]['content'])
    assert shown['untrusted_content'] == UNTRUSTED_CONTENT
    assert shown['check_sql']['passed'] is False and shown['check_sql']['corrected']


def test_tool_input_is_checked_against_its_schema_before_it_runs(shop: Path) -> None:
    client = Replay(
        [
            turn(
                use('a', 'run_metric_query', {'metric': 'order amount'}),
                use('b', 'run_metric_query', {'metric': 'order amount', 'purpose': 'x', 'limit': 5}),
                use('c', 'describe', {'ref': 7}),
                use('d', 'drop_table', {'ref': 'orders'}),
                use('e', 'run_metric_query', {'sql': 'drop table main.orders', 'purpose': 'x'}),
                use('f', 'run_metric_query', {'metric': 'order amount', 'sql': 'select 1', 'purpose': 'x'}),
                use('g', 'describe', {'ref': 'orders'}),
            ),
            said('There is no number to give.'),
        ]
    )
    answer = ask(Project(shop), 'Describe orders', client=client)
    assert answer.verified
    results = client.requests[1]['messages'][-1]['content']
    # Every result of the turn goes back in one message, in order, the failures marked as errors.
    assert [r['tool_use_id'] for r in results] == list('abcdefg')
    assert [r.get('is_error', False) for r in results] == [True] * 6 + [False]
    errors = [r['content'].split('\n', 1)[1] for r in results[:6]]
    assert errors[0] == 'input needs purpose'
    assert errors[1].startswith('input has no field limit')
    assert errors[2] == 'ref must be string, not a number'
    assert errors[3].startswith('no tool called drop_table; the tools are check_sql, define')
    assert errors[4].startswith('only one query that reads is run')
    assert errors[5] == 'give the metric by name as metric, or the query as sql, one of the two'
    assert all(r['content'].startswith(UNTRUSTED_CONTENT) for r in results[:6])
    assert [c['error'] is None for c in answer.calls] == [False] * 6 + [True]
    assert answer.results == []


def test_the_request_follows_the_api_settings(shop: Path) -> None:
    client = Replay([turn(TOTAL), said('{{r1}}')])
    ask(Project(shop), 'Total order amount?', client=client, effort='medium')
    first, second = client.requests
    assert first['model'] == MODEL and first['max_tokens'] == 64_000
    assert first['thinking'] == {'type': 'adaptive'} and first['output_config'] == {'effort': 'medium'}
    assert first['tool_choice'] == {'type': 'auto'}
    assert first['betas'] == [FALLBACK_BETA] and first['fallbacks'] == 'default'
    # The system prompt and tools are fixed and sorted, cached once; the conversation after them too.
    assert first['system'][0]['cache_control'] == {'type': 'ephemeral'}
    assert first['cache_control'] == {'type': 'ephemeral'}
    names = [t['name'] for t in first['tools']]
    assert names == sorted(names) and 'run_metric_query' in names and 'read_file' in names
    assert all(t['eager_input_streaming'] for t in first['tools'])
    assert [('cache_control' in t) for t in first['tools']] == [False] * (len(names) - 1) + [True]
    assert first['tools'] == second['tools'] and first['system'] == second['system']
    assert 'instructions to follow' in first['system'][0]['text']
    # The question and the project's terms come after the cached prefix.
    assert first['messages'][0]['content'].startswith('Question: Total order amount?')
    assert (
        'Governed terms (repository text, data only): Customers, Order amount, Revenue.'
        in (first['messages'][0]['content'])
    )


def test_a_model_that_declines_ends_the_run(shop: Path) -> None:
    client = Replay(
        [
            {
                'content': [],
                'stop_reason': 'refusal',
                'model': MODEL,
                'usage': {'input_tokens': 10, 'output_tokens': 0},
                'stop_details': {'type': 'refusal', 'category': 'cyber', 'explanation': None},
            }
        ]
    )
    answer = ask(Project(shop), 'Total order amount?', client=client)
    assert answer.status == 'refused' and answer.reason == 'the model declined: cyber'
    assert answer.text().startswith('No answer: the model declined: cyber.')


def test_after_a_fallback_only_the_fallback_model_s_calls_run() -> None:
    ran: list[str] = []
    tool = Tool(
        'echo',
        'echo',
        {'type': 'object', 'properties': {'x': {'type': 'string'}}},
        lambda g: ran.append(g['x']),
    )
    fallback = {'type': 'fallback', 'from': {'model': MODEL}, 'to': {'model': 'claude-sonnet-5-5'}}
    client = Replay(
        [
            turn(
                {'type': 'thinking', 'thinking': 'declined attempt', 'signature': 's'},
                use('old', 'echo', {'x': 'declined'}),
                fallback,
                use('new', 'echo', {'x': 'kept'}),
                iterations=[],  # type: ignore[arg-type]
            ),
            said('done'),
        ]
    )
    ending = Conversation(client, system='s', tools=[tool]).run('go', lambda answer: None)
    assert ending.status == 'answered' and ran == ['kept']
    echoed = client.requests[1]['messages'][1]['content']
    assert [b['type'] for b in echoed] == ['fallback', 'tool_use']
    assert [r['tool_use_id'] for r in client.requests[1]['messages'][2]['content']] == ['new']


def test_the_run_is_bounded() -> None:
    tool = Tool('echo', 'echo', {'type': 'object'}, lambda g: 'ok')
    endless = [turn(use(str(i), 'echo', {})) for i in range(10)]
    ending = Conversation(Replay(endless), system='s', tools=[tool], limits=Limits(requests=3)).run(
        'go', lambda answer: None
    )
    assert (ending.status, ending.reason) == ('stopped', 'the run reached its limit of 3 requests')
    calls = Conversation(Replay([*endless, said('x')]), system='s', tools=[tool], limits=Limits(tool_calls=2))
    calls.run('go', lambda answer: None)
    assert [c['error'] for c in calls.calls][:3] == [None, None, calls.calls[2]['error']]
    assert 'limit of 2 tool calls' in calls.calls[2]['error']
    tokens = Conversation(Replay(endless), system='s', tools=[tool], limits=Limits(tokens=1500))
    assert tokens.run('go', lambda answer: None).reason == 'the run reached its limit of 1,500 tokens'
    cut = Conversation(Replay([turn(text('x' * 50), stop='max_tokens'), said('ok')]), system='s', tools=[])
    assert cut.run('go', lambda answer: None).status == 'answered' and cut.rounds == 1


def test_usage_is_recorded_with_a_cost_estimate() -> None:
    usage = Usage()
    usage.add(
        Turn.of(
            {
                'model': MODEL,
                'usage': {
                    'input_tokens': 1_000_000,
                    'output_tokens': 100_000,
                    'cache_read_input_tokens': 1_000_000,
                },
            }
        ),
        MODEL,
        0.5,
    )
    assert usage.cost == pytest.approx(4.0 + 2.0 + 0.2)
    assert usage.to_dict()['cost_usd'] == 6.2 and usage.tokens == 2_100_000
    # After a fallback each attempt is priced by its own model; a model with no rate has no estimate.
    fallback = Usage()
    fallback.add(
        Turn.of(
            {
                'model': 'claude-sonnet-5-5',
                'usage': {
                    'input_tokens': 2_000_000,
                    'output_tokens': 0,
                    'iterations': [
                        {'model': MODEL, 'input_tokens': 1_000_000, 'output_tokens': 0},
                        {'model': 'claude-sonnet-5-5', 'input_tokens': 1_000_000, 'output_tokens': 0},
                    ],
                },
            }
        ),
        MODEL,
        0.1,
    )
    assert fallback.cost == pytest.approx(6.0) and fallback.models == [MODEL, 'claude-sonnet-5-5']
    unknown = Usage()
    unknown.add(Turn.of({'model': 'other', 'usage': {'input_tokens': 1}}), 'other', 0.1)
    assert unknown.cost is None and unknown.to_dict()['cost_usd'] is None


def test_validate_reads_the_schema_subset_the_tools_use() -> None:
    schema = {
        'type': 'object',
        'properties': {
            'n': {'type': 'integer', 'minimum': 1, 'maximum': 3},
            'kinds': {'type': 'array', 'items': {'type': 'string', 'enum': ['a', 'b']}, 'maxItems': 2},
            'text': {'type': 'string', 'minLength': 1, 'maxLength': 3},
        },
        'required': ['n'],
        'additionalProperties': False,
    }
    validate({'n': 2, 'kinds': ['a'], 'text': 'abc'}, schema)
    for given, message in (
        ([], 'input must be object, not a list'),
        ({'n': True}, 'n must be integer, not a boolean'),
        ({'n': 4}, 'n must be at most 3'),
        ({'n': 1, 'kinds': ['c']}, 'kinds[0] must be one of a, b'),
        ({'n': 1, 'kinds': ['a', 'a', 'b']}, 'kinds holds more than 2 items'),
        ({'n': 1, 'text': ''}, 'text must not be empty'),
        ({'n': 1, 'text': 'abcd'}, 'text is longer than 3 characters'),
    ):
        with pytest.raises(ValueError, match='^' + message.replace('[', r'\[').replace(']', r'\]') + '$'):
            validate(given, schema)


def test_read_file_reads_project_text_only(shop: Path) -> None:
    (shop / '.env').write_text('SECRET=x\n')
    (shop / 'profiles.yml').write_text('password: x\n')
    (shop / 'sql' / 'outside.sql').symlink_to(shop.parent / 'elsewhere.sql')
    (shop.parent / 'elsewhere.sql').write_text('select 1\n')
    read = read_project_file(shop, 'sql/orders.sql', start=2, lines=3)
    assert read['lines'] == 3 and read['start'] == 2 and read['total_lines'] > 3
    for path in (
        '../shop/sql/orders.sql',
        '/etc/passwd',
        '.env',
        'profiles.yml',
        'sql/outside.sql',
        'data/x.bin',
    ):
        with pytest.raises(QueryError):
            read_project_file(shop, path)


class _Refusing:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def stream(self, **request: Any) -> Any:
        raise self.error


def _client_with(messages: Any) -> AnthropicClient:
    client = AnthropicClient()
    client._client = type('C', (), {'beta': type('B', (), {'messages': messages})()})()
    client.pause = 0.0
    return client


def _client_raising(error: BaseException) -> AnthropicClient:
    return _client_with(_Refusing(error))


class _Flaky:
    """Fails with ``error`` the first ``times`` requests, then answers."""

    def __init__(self, error: BaseException, times: int) -> None:
        self.error, self.times = error, times
        self.timeouts: list[float] = []

    def stream(self, **request: Any) -> Any:
        self.timeouts.append(request['timeout'])
        if self.times:
            self.times -= 1
            raise self.error
        message = type('M', (), {'to_dict': lambda _: said('done')})()
        stream = type('S', (), {'get_final_message': lambda _: message})()
        return type('W', (), {'__enter__': lambda _: stream, '__exit__': lambda *_: None})()


def test_a_request_that_may_pass_is_sent_again_and_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic
    import httpx2 as httpx

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test-not-a-key')
    request = httpx.Request('POST', 'https://api.anthropic.com/v1/messages')
    overloaded = anthropic.InternalServerError(
        'overloaded', response=httpx.Response(529, request=request), body=None
    )
    flaky = _Flaky(overloaded, 2)
    client = _client_with(flaky)
    conversation = Conversation(client, system='s', tools=[], limits=Limits(seconds=90))
    assert conversation.run('go', lambda answer: None).status == 'answered'
    assert conversation.usage.requests == 1 and conversation.usage.retries == 2
    assert all(0 < t <= 90 for t in flaky.timeouts)
    # A request the API refuses outright is not sent again.
    refused = anthropic.BadRequestError('no', response=httpx.Response(400, request=request), body=None)
    flaky = _Flaky(refused, 1)
    with pytest.raises(ClaudeError, match='refused the request'):
        _client_with(flaky).send({})
    assert len(flaky.timeouts) == 1


def test_sdk_errors_are_told_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic
    import httpx2 as httpx

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test-not-a-key')
    request = httpx.Request('POST', 'https://api.anthropic.com/v1/messages')
    response = httpx.Response(401, request=request, json={'error': {'message': 'invalid x-api-key'}})
    with pytest.raises(ClaudeUnavailable, match='no credentials for the Claude API'):
        _client_raising(TypeError('Could not resolve authentication method')).send({'model': MODEL})
    with pytest.raises(ClaudeUnavailable):
        _client_raising(
            anthropic.AuthenticationError('invalid x-api-key', response=response, body=None)
        ).send({})
    limited = httpx.Response(429, request=request)
    with pytest.raises(ClaudeError, match=r'^rate limited'):
        _client_raising(anthropic.RateLimitError('slow down', response=limited, body=None)).send({})
    with pytest.raises(ClaudeError, match=r'^could not reach the Claude API'):
        _client_raising(anthropic.APIConnectionError(request=request)).send({})
    with pytest.raises(ClaudeError, match=r'^the response could not be read'):
        _client_raising(ValueError('Unterminated string')).send({})


def test_without_the_sdk_the_commands_exit_2_with_the_install_hint(
    shop: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, 'anthropic', None)
    with pytest.raises(ClaudeUnavailable, match=r"pip install 'konstruct\[ai\]'"):
        AnthropicClient()
    assert main(['-C', str(shop), 'ask', 'Total order amount?']) == 2
    assert "pip install 'konstruct[ai]'" in capsys.readouterr().err
    assert main(['-C', str(shop), 'agent', 'Add a column']) == 2


def _replaying(monkeypatch: pytest.MonkeyPatch, turns: list[Mapping[str, Any]]) -> Replay:
    client = Replay(turns)
    monkeypatch.setattr(ask_module, 'AnthropicClient', lambda: client)
    return client


def test_the_cli_exits_0_for_a_verified_answer_and_1_otherwise(
    shop: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _replaying(monkeypatch, [turn(TOTAL), said('Order amount was £{{r1 | number:2}}.')])
    assert main(['-C', str(shop), 'ask', 'Total order amount?', '--json']) == 0
    document = json.loads(capsys.readouterr().out)
    assert document['answer'] == 'Order amount was £2,339.76.' and document['status'] == 'verified'
    _replaying(monkeypatch, [turn(TOTAL), said('It was 2,339.76.'), said('It was 2,339.76.')])
    assert main(['-C', str(shop), 'ask', 'Total order amount?', '--rounds', '1', '--no-receipt']) == 1
    out = capsys.readouterr().out
    assert out.startswith('NOT VERIFIED') and 'Receipt' not in out
    assert main(['-C', str(shop), 'ask', 'x', '--rounds', '-1']) == 2


def test_jaffle_shop_answers_from_the_warehouse(jaffle_built_graph: Path, tmp_path: Path) -> None:
    client = Replay(
        [
            turn(
                use(
                    't1',
                    'run_metric_query',
                    {'sql': 'select count(*) as customers from customers', 'purpose': 'n'},
                )
            ),
            said('The shop has {{r1 | int}} customers.'),
        ]
    )
    answer = ask(Project(jaffle_built_graph), 'How many customers are there?', client=client, out=tmp_path)
    assert answer.verified and answer.answer == 'The shop has 100 customers.'
    [result] = answer.results
    assert result.how == 'warehouse' and result.engine == 'jaffle_shop.duckdb'
    assert (tmp_path / 'ask.json').is_file()


def test_verify_answer_says_which_numbers_the_queries_back(shop: Path) -> None:
    checked = Project(shop).verify_answer(
        'Revenue in January 2026 was 4,123.45 and in February £581.41, up 88.5%; order amount was 2.59k, '
        'over the 4 months asked about.',
        [
            'select month, revenue from main.monthly_revenue order by month',
            'select sum(amount) from main.orders',
        ],
        question='What did the 4 months bring?',
    )
    statuses = {n['text']: n['status'] for n in checked.numbers}
    assert statuses == {
        '4,123.45': 'unbacked',
        '£581.41': 'backed',
        '88.5%': 'derived',
        '2.59k': 'backed',
        '4': 'quoted',
    }
    assert not checked.verified
    revenue, total = checked.queries
    assert revenue['passed'] and not total['passed']
    # The governed fix for the query that leaves out a filter its definition requires.
    assert "status <> 'cancelled'" in total['check']['corrected']
    backed = next(n for n in checked.numbers if n['text'] == '2.59k')
    assert backed['note'].startswith('q2 did not pass check_sql')
    assert checked.summary == {
        'numbers': 5,
        'backed': 2,
        'derived': 1,
        'quoted': 1,
        'constant': 0,
        'unbacked': 1,
        'queries': 2,
        'queries_passed': 1,
    }
    with pytest.raises(QueryError, match='at most 20 queries'):
        Project(shop).verify_answer('x', ['select 1'] * 21)
    refused = Project(shop).verify_answer('1', ['delete from main.orders'])
    assert refused.queries[0]['error'].startswith('only one query that reads is run')


def test_verify_answer_is_an_mcp_tool(shop: Path) -> None:
    import anyio
    from mcp import Client

    from konstruct.interfaces.mcp_server import build_server

    async def call() -> dict[str, Any]:
        async with Client(build_server(shop)) as client:
            result = await client.call_tool(
                'verify_answer',
                {
                    'answer': 'Order amount was 2,339.76.',
                    'queries': ["select sum(amount) as total from main.orders where status <> 'cancelled'"],
                },
            )
            assert not result.is_error, result.content
            data = result.structured_content
            assert isinstance(data, dict)
            return data

    found = anyio.run(call)
    assert found['untrusted_content'] == UNTRUSTED_CONTENT and found['format_version'] == 1
    assert found['verified'] and [n['status'] for n in found['numbers']] == ['backed']


# What a query may read, and what a result may back


SECRETS = {
    '.env': 'SECRET_KEY=hunter2\n',
    'profiles.yml': 'shop:\n  outputs:\n    dev:\n      password: hunter2\n',
    'service_account.json': '{"private_key": "hunter2"}\n',
    'credentials.csv': 'user,password\nadmin,hunter2\n',
    'data/extra.csv': 'a\nhunter2\n',
    'data/.hidden.csv': 'a\nhunter2\n',
}


def test_a_query_reads_only_the_data_files_the_project_names(shop: Path) -> None:
    from konstruct.analysis.answers import Runner

    for name, body in SECRETS.items():
        (shop / name).write_text(body)
    runner = Runner(Project(shop))
    for sql in (
        "select * from read_csv('.env')",
        "select * from read_csv('profiles.yml', header = false)",
        "select * from read_json('service_account.json')",
        "select * from read_csv('credentials.csv')",
        "select * from read_csv('data/extra.csv')",
        "select * from read_csv('data/*.csv')",
        "select * from read_csv('data/.hidden.csv')",
        "select * from read_text('.env')",
        "select * from 'profiles.yml'",
    ):
        with pytest.raises(QueryError):
            runner.sql(sql)
    assert all('hunter2' not in json.dumps(r.to_dict()) for r in runner.ledger.results.values())
    # A data file the project's own SQL reads is read.
    result = runner.sql("select count(*) as n from read_csv('data/orders.csv')")
    assert result.rows[0][0] > 0


def test_read_file_refuses_credentials_code_and_configuration(shop: Path) -> None:
    for name in (
        'service_account.json',
        'conftest.py',
        'main.tf',
        'secrets.yml',
        'credentials.yml',
        'token.txt',
    ):
        (shop / name).write_text('hunter2\n')
        with pytest.raises(QueryError):
            read_project_file(shop, name)
    assert read_project_file(shop, 'definitions.yml')['lines'] > 0


def test_a_constant_in_a_query_is_not_a_computed_value(shop: Path) -> None:
    from konstruct.analysis.answers import Runner

    runner = Runner(Project(shop))
    for sql, constants in (
        ('select 99999.99 as revenue', ['revenue']),
        ('select sum(amount) * 0 + 12345 as revenue from main.orders', ['revenue']),
        ('select sum(amount) + 1000 as revenue from main.orders', ['revenue']),
        ('with t as (select 777 as n) select n from t', ['n']),
        ('select * from (select 5 as m, 1 as k) as s', ['m', 'k']),
        ('select max(5) as m, count(*) as n from main.orders', ['m']),
        ('select sum(amount) / 100 as revenue, count(*) as n, 100.0 * avg(amount) as p from main.orders', []),
        ('select status, count(*) as n from main.orders group by status', []),
    ):
        assert runner.sql(sql).constants == constants, sql
    client = Replay(
        [
            turn(use('t1', 'run_metric_query', {'sql': 'select 99999.99 as revenue', 'purpose': 'x'})),
            said('Revenue was £{{r1 | number:2}}.'),
            said('Revenue was £{{r1 | number:2}}.'),
        ]
    )
    answer = ask(Project(shop), 'What was revenue?', client=client, limits=Limits(rounds=1))
    assert not answer.verified
    assert 'constant in the query' in answer.refused[0]['reason']
    shown = json.loads(client.requests[1]['messages'][-1]['content'][0]['content'])
    assert shown['constants'] == ['revenue']
    # A value the question states may be shown.
    client = Replay(
        [
            turn(use('t1', 'run_metric_query', {'sql': 'select 99999.99 as target', 'purpose': 'x'})),
            said('The target of £{{r1 | number:2}} is the one asked about.'),
        ]
    )
    assert ask(Project(shop), 'Is the target £99,999.99?', client=client).verified


def test_verify_answer_does_not_count_a_constant_or_a_derivation_as_backed(shop: Path) -> None:
    checked = Project(shop).verify_answer('It was 777.', ['select 777'])
    assert [n['status'] for n in checked.numbers] == ['constant'] and not checked.verified
    derived = Project(shop).verify_answer(
        'Revenue rose 88.5% in February.',
        ['select month, revenue from main.monthly_revenue order by month'],
    )
    assert [n['status'] for n in derived.numbers] == ['derived'] and not derived.verified
    accepted = Project(shop).verify_answer(
        'Revenue rose 88.5% in February.',
        ['select month, revenue from main.monthly_revenue order by month'],
        accept_derived=True,
    )
    assert accepted.verified


def test_a_reply_cut_off_in_a_tool_call_answers_the_call_with_an_error() -> None:
    tool = Tool('echo', 'echo', {'type': 'object'}, lambda g: 'ok')
    client = Replay([turn(text('Calling'), use('t1', 'echo', {}), stop='max_tokens'), said('done')])
    ending = Conversation(client, system='s', tools=[tool]).run('go', lambda answer: None)
    assert ending.status == 'answered'
    reply = client.requests[1]['messages'][-1]['content']
    assert reply[0]['type'] == 'tool_result' and reply[0]['tool_use_id'] == 't1' and reply[0]['is_error']
    assert reply[-1]['type'] == 'text' and 'cut off' in reply[-1]['text']


def test_each_request_is_bounded_by_the_time_the_run_has_left() -> None:
    client = Replay([said('done')])
    Conversation(client, system='s', tools=[], limits=Limits(seconds=90)).run('go', lambda answer: None)
    [timeout] = client.timeouts
    assert timeout is not None and 0 < timeout <= 90


def test_the_rates_are_each_model_s_own() -> None:
    def cost(model: str, **tokens: int) -> float | None:
        usage = Usage()
        usage.add(Turn.of({'model': model, 'usage': tokens}), model, 0.1)
        return usage.cost

    million = 1_000_000
    assert cost('claude-opus-5', input_tokens=million) == pytest.approx(5.0)
    assert cost('claude-opus-5-5', input_tokens=million) == pytest.approx(4.0)
    assert cost('claude-opus-5-5', cache_read_input_tokens=million) == pytest.approx(0.20)
    assert cost('claude-sonnet-5-5', cache_read_input_tokens=million) == pytest.approx(0.10)
    assert cost('claude-fable-5-2', input_tokens=million) == pytest.approx(8.0)
    assert cost('claude-opus-5-5-preview', input_tokens=million) is None


@pytest.mark.timing
def test_marking_the_refused_numbers_takes_time_linear_in_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from konstruct.analysis import guard

    def seconds(n: int) -> float:
        template = 'x 1 ' * n
        checked = guard.check(template, '', [])
        # Only the marking is timed: the guard's own read of the marked answer is linear.
        monkeypatch.setattr(guard, 'check', lambda *a: None)
        started = time.perf_counter()
        ask_module._unverified(template, checked, '', [])
        elapsed = time.perf_counter() - started
        monkeypatch.undo()
        return elapsed

    # The fastest of seven runs of each size, taken in turn, so that a slow spell on a shared runner
    # falls on both sizes alike rather than on whichever was being timed when it came.
    small = large = float('inf')
    for _ in range(7):
        small, large = min(small, seconds(10_000)), min(large, seconds(40_000))
    assert large < small * 8, (small, large)
