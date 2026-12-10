"""Verifiable metrics: `konstruct prove` and `konstruct audit`, on a project with no dbt (plain SQL
files and an Airflow DAG over a DuckDB file) and on the jaffle_shop example, with every tampering
a holder or a third party could try, and the sampling's soundness checked numerically."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from math import comb, sqrt
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, _core
from konstruct.analysis import proofs
from konstruct.analysis.query import QueryError
from konstruct.interfaces.cli import main

BLIND = bytes(range(32))
FIXTURE = Path(__file__).parent / 'fixtures' / 'plain_sql_proof'


def load_warehouse(path: Path, orders: int = 60) -> None:
    """raw.orders and raw.payments, two payments an order, some cancelled, some failed."""
    con = duckdb.connect(str(path))
    con.execute('create schema if not exists raw')
    con.execute(
        'create or replace table raw.orders (id integer, customer_id integer, status varchar, placed_on date)'
    )
    con.execute(
        'create or replace table raw.payments '
        '(id integer, order_id integer, method varchar, status varchar, amount_cents bigint)'
    )
    rng = random.Random(7)
    for i in range(1, orders + 1):
        con.execute(
            'insert into raw.orders values (?, ?, ?, ?)',
            (i, i % 7 + 1, 'cancelled' if i % 9 == 0 else 'shipped', dt.date(2024, 1, 1 + i % 10)),
        )
        for j in range(2):
            con.execute(
                'insert into raw.payments values (?, ?, ?, ?, ?)',
                (
                    i * 10 + j,
                    i,
                    'card' if j else 'wire',
                    'failed' if (i + j) % 11 == 0 else 'settled',
                    rng.randint(500, 50000),
                ),
            )
    con.close()


EXPECTED = """
select sum(cast(p.amount_cents as decimal(14, 2)) * 0.01), count(*)
from raw.payments p join raw.orders o on o.id = p.order_id
where p.status = 'settled' and o.status <> 'cancelled'
"""


def git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            'git',
            '-c',
            'commit.gpgsign=false',
            '-c',
            'user.name=Test',
            '-c',
            'user.email=t@example.com',
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def shop(tmp_path: Path) -> Project:
    root = tmp_path / 'plain_sql_proof'
    shutil.copytree(FIXTURE, root)
    load_warehouse(root / 'shop.duckdb')
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    git(root, 'commit', '-q', '-m', 'init')
    project = Project(root)
    project.build()
    return project


def totals(project: Project) -> tuple[Decimal, int]:
    con = duckdb.connect(str(project.root / 'shop.duckdb'), read_only=True)
    try:
        total, count = con.execute(EXPECTED).fetchone()  # type: ignore[misc]
    finally:
        con.close()
    return Decimal(total), int(count)


def failing(audited: proofs.Audited) -> list[str]:
    checks = audited.checks + (audited.openings['checks'] if audited.openings else [])
    return [f'{c["name"]}: {c["message"]}' for c in checks if c['status'] == 'fail']


def edit(path: Path, change: Any) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_no_dbt_in_the_project() -> None:
    assert not list(FIXTURE.rglob('dbt_project.yml'))
    assert (FIXTURE / 'dags' / 'shop_daily.py').is_file()


def test_a_revenue_proof_is_made_over_plain_sql_and_audits(shop: Project) -> None:
    total, count = totals(shop)
    proved = shop.prove('revenue.total_revenue', as_of='2026-09-30')
    assert Decimal(proved.result) == total
    assert proved.leaves == count
    assert proved.recomputable
    assert proved.path and proved.data_path
    assert (shop.root / proved.path).read_text().startswith('{')
    body = json.loads((shop.root / proved.path).read_text())
    assert body['metric']['as_of'] == '2026-09-30'
    assert body['formula']['composed'] == (
        'SUM(CAST(shop.raw.payments.amount_cents AS DECIMAL(14, 2)) * 0.01)'
    )
    assert body['formula']['digest'].startswith('blake2b-256:')
    assert body['lineage']['sources'] == ['shop.raw.payments.amount_cents']
    assert any('cancelled' in c for c in body['lineage']['filters'])
    assert body['lineage']['joins']
    assert len(body['code']['commit']) == 40
    assert body['commitment']['leaves'] == count

    audited = shop.audit(shop.root / proved.path)
    assert audited.passed, failing(audited)
    assert [c['name'] for c in audited.checks] == [
        'structure',
        'id',
        'signature',
        'derivation',
        'aggregate',
        'recompute',
        'code',
    ]
    assert audited.checks[2]['status'] == 'skip'
    # Without --code the audit says that the formula was not held to the code.
    assert (
        audited.checks[-1]['status'] == 'skip'
        and 'not compared with the code' in audited.checks[-1]['message']
    )
    assert audited.to_dict()['code_compared'] is False
    assert 'was not compared with the code' in str(audited)


def test_the_two_party_flow_over_files(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    holder, auditor = tmp_path / 'holder', tmp_path / 'auditor'
    holder.mkdir()
    auditor.mkdir()
    # The auditor holds only the proof; the holder keeps the rows.
    shutil.copy(proof, auditor)
    shutil.move(proof.with_suffix('.kdata'), holder)
    mine = auditor / proof.name

    assert main(['--no-color', 'audit', str(mine), '--sample', '12', '--seed', 'ab' * 16]) == 0
    request = mine.with_suffix('.krequest')
    asked = json.loads(request.read_text())
    assert asked['leaf_sample'] == 12 and asked['unit_sample'] == 12
    assert asked['seed'] == 'ab' * 16 and asked['proof'] == proved.id
    capsys.readouterr()

    shutil.copy(request, holder)
    assert main(['--no-color', 'prove', '--open', str(holder / request.name)]) == 0
    opened = holder / 'revenue.total_revenue.kopen'
    assert len(json.loads(opened.read_text())['openings']) == 12
    assert len(json.loads(opened.read_text())['units']) == 12
    capsys.readouterr()

    answers = auditor / 'answers'
    answers.mkdir()
    shutil.copy(opened, answers)
    code = main(['--no-color', 'audit', str(mine), '--data', str(answers)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert '24 opened leaves lead to the committed root' in out
    assert '12 points of the total' in out
    assert 'hold on their own rows' in out
    assert 'What this sample is worth' in out

    code = main(['--no-color', 'audit', str(mine), '--data', str(answers), '--json'])
    data = json.loads(capsys.readouterr().out)
    assert code == 0 and data['ok'] is True and data['openings']['sample'] == 12
    assert data['openings']['soundness']['rows'][0]['bad'] == 1
    assert data['openings']['soundness']['points'] == 12


def test_the_sample_is_the_auditors_and_the_holder_cannot_open_other_leaves(
    shop: Project, tmp_path: Path
) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    data = proof.with_suffix('.kdata').read_bytes()
    shop.audit(proof, sample=10, seed='11' * 16, method='leaves')
    request = proof.with_suffix('.krequest')
    full = json.loads(Path(shop.open_proof(request).openings).read_text())
    chosen = [o['index'] for o in full['openings']]
    assert len(chosen) == 10 and chosen == _core.proof_open(request.read_text(), data)[1]
    # The holder opens leaves of their own choosing instead.
    other = [i for i in range(proved.leaves) if i not in chosen][:10]
    cheat = shop.root / 'cheat'
    cheat.mkdir()
    for opening, index in zip(full['openings'], other, strict=True):
        opening['index'] = index
    (cheat / 'revenue.total_revenue.kopen').write_text(json.dumps(full))
    audited = shop.audit(proof, data=cheat)
    assert not audited.passed
    assert any('were asked for and not opened' in f for f in failing(audited)), failing(audited)
    # A different seed gives a different sample.
    shop.audit(proof, sample=10, seed='22' * 16, method='leaves')
    again = _core.proof_open(request.read_text(), data)[1]
    assert again != chosen
    # An unanswered request is not a pass: with no openings in the folder the audit fails.
    empty = shop.root / 'empty'
    empty.mkdir()
    with pytest.raises(QueryError, match='no openings'):
        shop.audit(proof, data=empty)


def test_tampering_with_the_result_the_formula_or_the_proof_is_found(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    original = proof.read_text()

    edit(proof, lambda d: d['result'].update(value={'t': 'dec', 'v': '999999.99'}))
    audited = shop.audit(proof)
    messages = failing(audited)
    assert any(
        m.startswith(
            f'aggregate: the committed rows aggregate to {proved.result} but the proof states 999999.99'
        )
        for m in messages
    ), messages
    assert any(m.startswith('id: the contents hash to') for m in messages)

    proof.write_text(original)
    edit(proof, lambda d: d['formula'].update(composed=d['formula']['composed'].replace('0.01', '0.02')))
    messages = failing(shop.audit(proof))
    assert any(m.startswith('structure: the formula') and 'digest' in m for m in messages), messages
    # With the digest and the id put right, the shares no longer follow from the text shown.
    body = json.loads(proof.read_text())
    body['formula']['digest'] = formula_digest(body['formula']['composed'])
    proof.write_text(json.dumps(fix_id(body)))
    messages = failing(shop.audit(proof))
    assert any(m.startswith('derivation: ') for m in messages), messages
    # The same with the result formula: `$0 * 2` states twice the sum, over rows that sum to once.
    proof.write_text(original)
    body = json.loads(proof.read_text())
    body['formula']['result'] = '$0 * 2'
    proof.write_text(json.dumps(fix_id(body)))
    messages = failing(shop.audit(proof))
    assert any(m.startswith('derivation: ') and 'result' in m for m in messages), messages

    proof.write_text(original)
    edit(proof, lambda d: d['commitment'].update(root='00' * 32))
    assert any(m.startswith('id: ') for m in failing(shop.audit(proof)))

    proof.write_text(original)
    edit(proof, lambda d: d['commitment'].pop('leaves'))
    assert failing(shop.audit(proof)) == ["structure: the proof has no 'commitment.leaves'"]

    proof.write_text('{"format": "something else"}')
    assert failing(shop.audit(proof)) == ["structure: this is a 'something else', not a konstruct proof"]

    proof.write_text(original)
    assert shop.audit(proof).passed


def test_a_changed_source_row_breaks_the_commitment(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    data = proof.with_suffix('.kdata')
    shop.audit(proof, sample=8, seed='33' * 16)
    request = proof.with_suffix('.krequest')

    # The holder's data file no longer holds the committed rows.
    lines = data.read_text().splitlines()
    row = json.loads(lines[5])
    row['rows'][0]['values']['amount_cents'] = 1
    lines[5] = json.dumps(row)
    swapped = data.parent / 'swapped.kdata'
    swapped.write_text('\n'.join(lines) + '\n')
    with pytest.raises(QueryError, match='does not hold the committed rows'):
        shop.open_proof(request, swapped)

    # A row changed inside an opening: its path no longer leads to the root.
    answers = shop.root / 'answers'
    answers.mkdir()
    opened = Path(shop.open_proof(request, data, answers / 'revenue.total_revenue.kopen').openings)
    edit(opened, lambda d: d['openings'][2]['leaf']['rows'][0]['values'].update(amount_cents=1))
    messages = failing(shop.audit(proof, data=answers))
    assert any(
        m.startswith('path: leaf ') and 'does not lead to the committed root' in m for m in messages
    ), messages

    # A share changed together with its row, so only the arithmetic is wrong.
    opened = Path(shop.open_proof(request, data, answers / 'revenue.total_revenue.kopen').openings)

    def inflate(d: dict[str, Any]) -> None:
        leaf = d['openings'][0]['leaf']
        leaf['shares'][0] = {'t': 'dec', 'v': '123456.78'}

    edit(opened, inflate)
    assert any('does not lead to the committed root' in m for m in failing(shop.audit(proof, data=answers)))

    # A changed warehouse row gives a proof of a different number with a different root.
    con = duckdb.connect(str(shop.root / 'shop.duckdb'))
    con.execute('update raw.payments set amount_cents = amount_cents + 1 where id = 10')
    con.close()
    again = shop.prove('revenue.total_revenue', out=shop.root / 'again.kproof')
    assert again.root != proved.root and again.result != proved.result
    assert Decimal(again.result) - Decimal(proved.result) == Decimal('0.01')


def formula_digest(composed: str) -> str:
    state = hashlib.blake2b(digest_size=32)
    state.update(b'konstruct-formula\0' + composed.encode())
    return 'blake2b-256:' + state.hexdigest()


def fix_id(body: dict[str, Any]) -> dict[str, Any]:
    """``body`` with the id its contents have, as someone who edits a proof would put it right."""
    body = {**body, 'id': '00' * 32}
    report = json.loads(_core.proof_audit(json.dumps(body)))
    message = next(c['message'] for c in report['checks'] if c['name'] == 'id')
    return {**body, 'id': message.split('hash to ')[1].split(' ')[0]}


def test_a_row_that_breaks_the_formula_makes_no_proof(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    honest = json.loads(proof.read_text())
    leaves = [json.loads(line) for line in proof.with_suffix('.kdata').read_text().splitlines()[1:]]
    body = {k: honest[k] for k in ('metric', 'result', 'formula')} | {'lineage': {}, 'code': {'commit': 'x'}}
    # The holder commits a row that the stated filter should have refused. The core does not drop
    # the filter to make the proof pass: it makes no proof.
    for row in leaves[3]['rows']:
        if row['relation'].endswith('orders'):
            row['values']['status'] = 'cancelled'
    with pytest.raises(ValueError, match='do not bear out what the proof would state'):
        _core.proof_commit(json.dumps(body), json.dumps(leaves).encode(), BLIND)
    # Nor does it keep a share the row does not give.
    leaves = [json.loads(line) for line in proof.with_suffix('.kdata').read_text().splitlines()[1:]]
    leaves[0]['shares'][0] = {'t': 'dec', 'v': '999999.00'}
    with pytest.raises(ValueError, match='share 0 is 999999'):
        _core.proof_commit(json.dumps(body), json.dumps(leaves).encode(), BLIND)


def test_a_filter_or_share_that_cannot_be_checked_fails_unless_accepted(shop: Project) -> None:
    proved = shop.prove('best_day.best_day_revenue')
    assert not proved.recomputable
    proof = shop.root / str(proved.path)
    audited = shop.audit(proof)
    assert not audited.passed
    assert any(m.startswith('recompute: ') and '--accept nested' in m for m in failing(audited))
    accepted = shop.audit(proof, accept_unchecked=True)
    assert accepted.passed and accepted.accepted_unchecked
    assert 'Accepted without checking' in str(accepted)
    assert accepted.to_dict()['accepted_unchecked'] == accepted.accepted_unchecked


def test_a_signed_proof_binds_the_proof_to_the_key(shop: Project, tmp_path: Path) -> None:
    key = tmp_path / 'audit.key'
    key.write_text('42' * 32 + '\n')
    before = sorted(p.name for p in tmp_path.iterdir())
    proved = shop.prove('revenue.total_revenue', sign_key=key)
    assert proved.signed and proved.public_key and len(proved.public_key) == 64
    # Nothing was generated or kept: the key's file is the only key there is.
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    proof = shop.root / str(proved.path)
    assert shop.audit(proof, public_key=proved.public_key).passed
    audited = shop.audit(proof)
    assert next(c for c in audited.checks if c['name'] == 'signature')['status'] == 'pass'

    other = '00' * 31 + '01'
    messages = failing(shop.audit(proof, public_key=other))
    assert messages and messages[0].startswith('signature: signed by ' + proved.public_key)

    # An edit with the id put right still breaks the signature.
    forged = json.loads(proof.read_text())
    forged['metric']['name'] = 'revenue.other'
    proof.write_text(json.dumps(fix_id(forged)))
    assert any('signature: the signature does not match the proof' in m for m in failing(shop.audit(proof)))

    unsigned = shop.prove('revenue.total_revenue', out=shop.root / 'unsigned.kproof')
    messages = failing(shop.audit(shop.root / str(unsigned.path), public_key=proved.public_key))
    assert any('not signed' in m for m in messages)


def test_keys_are_read_from_a_file_the_user_supplies(tmp_path: Path) -> None:
    seed = bytes(range(32))
    hexed = tmp_path / 'hex'
    hexed.write_text(seed.hex() + '\n')
    raw = tmp_path / 'raw'
    raw.write_bytes(seed)
    pem = tmp_path / 'pem'
    import base64

    der = bytes.fromhex('302e020100300506032b657004220420') + seed
    pem.write_text(
        '-----BEGIN PRIVATE KEY-----\n' + base64.b64encode(der).decode() + '\n-----END PRIVATE KEY-----\n'
    )
    assert proofs.read_key(hexed) == proofs.read_key(raw) == proofs.read_key(pem) == seed
    junk = tmp_path / 'junk'
    junk.write_text('not a key')
    with pytest.raises(QueryError, match='is not an ed25519 key'):
        proofs.read_key(junk)
    with pytest.raises(QueryError, match='cannot read'):
        proofs.read_key(tmp_path / 'missing')


@pytest.mark.parametrize(
    ('metric', 'where'),
    [
        ('revenue.payments', {}),
        ('revenue.revenue_per_payment', {}),
        ('revenue.largest_payment', {}),
        ('daily_revenue.revenue', {'day': '2024-01-03'}),
    ],
)
def test_count_max_ratio_and_a_grouped_row_are_proven(
    shop: Project, metric: str, where: dict[str, str]
) -> None:
    proved = shop.prove(metric, where)
    proof = shop.root / str(proved.path)
    audited = shop.audit(proof)
    assert audited.passed, failing(audited)
    body = json.loads(proof.read_text())
    assert body['metric']['where'] == where
    # The result is what the SQL gives.
    column = metric.split('.')[1]
    con = duckdb.connect(str(shop.root / 'shop.duckdb'), read_only=True)
    try:
        if metric.startswith('daily'):
            sql = f"select sum(cast(p.amount_cents as decimal(14,2)) * 0.01) from raw.payments p join raw.orders o on o.id = p.order_id where p.status = 'settled' and o.status <> 'cancelled' and o.placed_on = date '{where['day']}'"
        else:
            sql = {
                'payments': 'count(*)',
                'revenue_per_payment': 'sum(cast(p.amount_cents as decimal(14,2)) * 0.01) / count(*)',
                'largest_payment': 'max(cast(p.amount_cents as decimal(14,2)) * 0.01)',
            }[column]
            sql = f"select {sql} from raw.payments p join raw.orders o on o.id = p.order_id where p.status = 'settled' and o.status <> 'cancelled'"
        (value,) = con.execute(sql).fetchone()  # type: ignore[misc]
    finally:
        con.close()
    assert float(proved.result) == pytest.approx(float(value))
    # Two aggregates give the ratio from the root's partials alone.
    if column == 'revenue_per_payment':
        assert body['formula']['result'] == '$0 / $1'
        assert [a['function'] for a in body['formula']['aggregates']] == ['SUM', 'COUNT']
        assert body['commitment']['aggregate'][1] == {'count': proved.leaves}


def test_an_aggregate_of_aggregates_is_proven_without_row_recomputation(shop: Project) -> None:
    proved = shop.prove('best_day.best_day_revenue')
    assert not proved.recomputable
    proof = shop.root / str(proved.path)
    shop.audit(proof, sample=5, seed='55' * 16, accept_unchecked=True)
    request = proof.with_suffix('.krequest')
    answers = shop.root / 'best'
    answers.mkdir()
    shop.open_proof(request, out=answers / 'best_day.best_day_revenue.kopen')
    audited = shop.audit(proof, data=answers, accept_unchecked=True)
    assert audited.passed, failing(audited)
    assert next(c for c in audited.checks if c['name'] == 'recompute')['status'] == 'skip'
    assert not shop.audit(proof, data=answers).passed


def test_what_cannot_be_decomposed_is_refused(shop: Project) -> None:
    (shop.root / 'dags' / 'sql' / 'distinct.sql').write_text(
        'create table main.methods as select count(distinct method) as methods from main.stg_payments'
    )
    shop.build()
    with pytest.raises(QueryError, match='does not split into a share per row'):
        shop.prove('methods.methods')
    with pytest.raises(QueryError, match='is not computed by an aggregate'):
        shop.prove('stg_payments.amount', {'payment_id': '10'})


def test_the_code_check_says_what_changed(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    assert shop.audit(proof, code=True).code is not None
    assert shop.audit(proof, code=True).passed

    sql = shop.root / 'dags' / 'sql' / 'revenue.sql'
    sql.write_text(sql.read_text().replace("where o.status <> 'cancelled'", ''))
    git(shop.root, 'commit', '-q', '-am', 'count cancelled orders too')
    shop.build()
    audited = shop.audit(proof, code=True)
    assert audited.code is not None and not audited.code.holds
    assert not audited.passed
    # The shares and filters the code gives now are no longer the proof's.
    assert any(m.startswith('derivation (code now): ') for m in failing(audited)), failing(audited)
    text = str(audited)
    assert 'The code no longer says what the proof states' in text
    assert "o.status <> 'cancelled'" in text or "orders.status <> 'cancelled'" in text
    assert 'count cancelled orders too' in text
    assert audited.code.changes[0]['changed_by'][0]['subject'] == 'count cancelled orders too'
    assert audited.code.commit != audited.code.head


def test_the_command_line_and_json(shop: Project, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    root = str(shop.root)
    out = tmp_path / 'x.kproof'
    assert main(['--no-color', '-C', root, 'prove', 'revenue.total_revenue', '-o', str(out), '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['format_version'] == 1 and data['leaves'] == totals(shop)[1] and out.is_file()
    assert out.with_suffix('.kdata').is_file()
    assert main(['--no-color', 'audit', str(out), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['ok'] is True
    edit(out, lambda d: d['result'].update(text='1'))
    assert main(['--no-color', 'audit', str(out)]) == 1
    assert 'The proof does not hold.' in capsys.readouterr().out
    assert main(['--no-color', 'prove', '-C', root]) == 1
    assert 'name the metric to prove' in capsys.readouterr().err
    assert main(['--no-color', 'audit', str(tmp_path / 'missing.kproof')]) == 1
    assert 'cannot read' in capsys.readouterr().err


def test_the_sample_finds_bad_leaves_as_often_as_the_arithmetic_says(shop: Project) -> None:
    """The auditor's leaf sample misses k bad leaves among n with the hypergeometric probability:
    draw many samples from distinct seeds, have them opened, and compare the rate of misses."""
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    text = proof.read_text()
    data = proof.with_suffix('.kdata').read_bytes()
    leaves, bad, size, trials = proved.leaves, 12, 10, 400
    bad_leaves = set(range(bad))
    misses = 0
    for trial in range(trials):
        request = _core.proof_request(text, size, 0, trial.to_bytes(16, 'big'))
        picked = _core.proof_open(request, data)[1]
        assert len(set(picked)) == size
        misses += not bad_leaves & set(picked)
    expected = _core.proof_miss_probability(leaves, bad, size)
    sigma = sqrt(expected * (1 - expected) / trials)
    assert abs(misses / trials - expected) < 4 * sigma, (misses / trials, expected)
    assert expected == pytest.approx(comb(leaves - bad, size) / comb(leaves, size))
    # And it is at most (1 - k/n)^N, which is how the guide states it.
    assert expected <= (1 - bad / leaves) ** size
    needed = _core.proof_sample_size(leaves, bad, 0.99)
    assert needed is not None
    assert 1 - _core.proof_miss_probability(leaves, bad, needed) >= 0.99
    assert 1 - _core.proof_miss_probability(leaves, bad, needed - 1) < 0.99
    assert _core.proof_sample_size(leaves, 0, 0.99) is None


def test_a_dbt_project_proves_the_same_way(jaffle_built_graph: Path) -> None:
    """jaffle_shop on DuckDB: one customer's lifetime value, proved, sampled, opened and tampered with."""
    project = Project(jaffle_built_graph)
    root = project.root
    proved = project.prove('customer_ltv.lifetime_value', {'customer_id': '3'}, as_of='2026-09-30')
    assert proved.result == '65' and proved.leaves == 3
    proof = root / str(proved.path)
    data = root / str(proved.data_path)
    # The lineage holds a condition over the sum (a group's), which no single row decides: the
    # audit fails on it and names the category to accept, and passes when that is accepted.
    [unchecked] = failing(project.audit(proof))
    assert unchecked.startswith('recompute: ') and '[having]' in unchecked and '--accept having' in unchecked
    assert failing(project.audit(proof, accept=['having'])) == []

    request = root / str(project.audit(proof, sample=1, accept=['having']).request)
    opened = project.open_proof(request, data)
    folder = (root / opened.openings).parent
    assert any('--accept having' in m for m in failing(project.audit(proof, data=folder)))
    assert failing(project.audit(proof, data=folder, accept=['having'])) == []

    # One changed cell of a source row: the holder's data no longer is the committed rows.
    lines = data.read_text().splitlines()
    edited = re.sub(r'"amount":\d+', '"amount":1', lines[1], count=1)
    assert edited != lines[1]
    data.write_text('\n'.join([lines[0], edited, *lines[2:]]) + '\n')
    with pytest.raises(QueryError, match='does not hold the committed rows'):
        project.open_proof(request, data)

    # A different result over the same rows is found when the proof is checked.
    forged = proof.with_name('forged.kproof')
    forged.write_text(proof.read_text().replace('"text": "65"', '"text": "66"', 1))
    assert any(m.startswith('id: ') for m in failing(project.audit(forged)))


SECRET = 'c3' * 32


def test_no_secret_key_is_ever_echoed(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A secret given where a public key goes (as digits or as a file) is refused or compared and
    never printed, in the result, the JSON, the messages of errors or the terminal."""
    key = tmp_path / 'audit.key'
    key.write_text('42' * 32 + '\n')
    proved = shop.prove('revenue.total_revenue', sign_key=key)
    proof = shop.root / str(proved.path)
    secret_file = tmp_path / 'secret.key'
    secret_file.write_text(SECRET + '\n')

    wrong = shop.audit(proof, public_key=SECRET)
    assert not wrong.passed
    assert SECRET not in str(wrong) and SECRET not in json.dumps(wrong.to_dict())
    for allowed in (False, True):
        with pytest.raises(QueryError) as caught:
            shop.audit(proof, public_key=str(secret_file), key_file=allowed)
        assert SECRET not in str(caught.value)
    with pytest.raises(QueryError) as caught:
        proofs.public_key_text('not a key')
    assert SECRET not in str(caught.value)

    for argument in (SECRET, str(secret_file)):
        code = main(['--no-color', 'audit', str(proof), '--public-key', argument])
        shown = capsys.readouterr()
        assert code == 1 and SECRET not in shown.out + shown.err
        code = main(['--no-color', 'audit', str(proof), '--public-key', argument, '--json'])
        shown = capsys.readouterr()
        assert code == 1 and SECRET not in shown.out + shown.err
    # The core never prints the key it was asked to expect, only a fingerprint of it.
    assert SECRET not in _core.proof_audit(proof.read_text(), SECRET)
    bad = _core.proof_audit(proof.read_text(), 'zz' + SECRET[2:])
    assert 'not a public key' in bad and SECRET[2:] not in bad


def test_files_over_their_limits_are_refused_before_they_are_read(
    shop: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    shop.audit(proof, sample=3)
    request = proof.with_suffix('.krequest')
    monkeypatch.setattr(proofs, 'PROOF_MAX', 100)
    with pytest.raises(QueryError, match='is larger than the 100 bytes a proof may have'):
        shop.audit(proof)
    monkeypatch.undo()
    monkeypatch.setattr(proofs, 'REQUEST_MAX', 100)
    with pytest.raises(QueryError, match='a sample request may have'):
        shop.open_proof(request)
    monkeypatch.undo()
    monkeypatch.setattr(proofs, 'DATA_MAX', 100)
    with pytest.raises(QueryError, match='a data file may have'):
        shop.open_proof(request)
    monkeypatch.undo()
    shop.open_proof(request)
    monkeypatch.setattr(proofs, 'OPENINGS_MAX', 100)
    with pytest.raises(QueryError, match='may have'):
        shop.audit(proof, data=request.parent)


@pytest.mark.parametrize(
    'change',
    [
        {'leaves': 10**15},
        {'leaf_sample': 10**9},
        {'unit_sample': 10**9},
        {'seed': 'ab'},
        {'seed': 'ab' * 1000},
        {'seed': 'not hex'},
        {'leaves': -1},
        {'mass': '1' + '0' * 60},
    ],
)
def test_a_hostile_request_is_an_error_not_a_crash(shop: Project, change: dict[str, Any]) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    shop.audit(proof, sample=3, seed='ab' * 16)
    request = proof.with_suffix('.krequest')
    edit(request, lambda d: d.update(change))
    with pytest.raises(QueryError):
        shop.open_proof(request)


def test_a_hostile_proof_or_formula_is_an_error_not_a_crash(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    original = proof.read_text()
    # A huge exponent in a number, a deep expression, a long one: findings or errors, never a crash.
    value = json.loads(original)['result']['value']['v']
    for hostile in ('0e2147483647', '1e999999999'):
        proof.write_text(original.replace(f'"v": "{value}"', f'"v": "{hostile}"'))
        assert not shop.audit(proof).passed
    body = json.loads(original)
    for hostile in ('(' * 50_000 + '1' + ')' * 50_000, ' + '.join(['$0'] * 100_000)):
        body['formula']['result'] = hostile
        proof.write_text(json.dumps(body))
        audited = shop.audit(proof)
        assert not audited.passed and failing(audited)
    proof.write_text('[' * 100_000)
    assert not shop.audit(proof).passed
    proof.write_bytes(b'\xff\xfe')
    with pytest.raises(QueryError, match='not text'):
        shop.audit(proof)


def test_the_mcp_tool_takes_a_literal_public_key_only(shop: Project, tmp_path: Path) -> None:
    import anyio
    from mcp import Client

    from konstruct.interfaces.mcp_server import build_server

    key = tmp_path / 'audit.key'
    key.write_text('42' * 32 + '\n')
    proved = shop.prove('revenue.total_revenue', sign_key=key)
    proof = shop.root / str(proved.path)
    secret_file = tmp_path / 'secret.key'
    secret_file.write_text(SECRET + '\n')

    async def call(arguments: dict[str, Any]) -> Any:
        async with Client(build_server(shop.root, plugins=False, prompts=False)) as client:
            return await client.call_tool('audit_proof', arguments)

    ok = anyio.run(call, {'proof': str(proof), 'public_key': proved.public_key})
    assert not ok.is_error and ok.structured_content['ok'] is True
    refused = anyio.run(call, {'proof': str(proof), 'public_key': str(secret_file)})
    assert refused.is_error and SECRET not in json.dumps([c.model_dump() for c in refused.content])
    default = anyio.run(call, {'proof': str(proof)})
    assert default.structured_content['code_compared'] is True
    skipped = anyio.run(call, {'proof': str(proof), 'code': False})
    assert skipped.structured_content['code_compared'] is False

    async def properties() -> Any:
        async with Client(build_server(shop.root, plugins=False, prompts=False)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            return tools['audit_proof'].input_schema['properties']

    assert 'accept_unchecked' not in anyio.run(properties)


def test_a_proof_audited_with_the_code_says_so_and_without_it_says_it_did_not(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    plain = shop.audit(proof)
    assert plain.passed and not plain.code_compared
    held = shop.audit(proof, code=True)
    assert held.passed and held.code_compared and held.to_dict()['code_compared'] is True
    assert held.checks[-1]['name'] == 'code' and held.checks[-1]['status'] == 'pass'


def test_points_alone_are_refused_as_a_sample(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    with pytest.raises(QueryError, match='error towards zero'):
        shop.audit(shop.root / str(proved.path), sample=5, method='units')
    assert (
        main(['--no-color', 'audit', str(shop.root / str(proved.path)), '--sample', '5', '--method', 'units'])
        == 1
    )


def test_the_openings_report_how_large_the_mass_is_next_to_the_result(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    shop.audit(proof, sample=6, seed='66' * 16)
    answers = shop.root / 'mass'
    answers.mkdir()
    shop.open_proof(proof.with_suffix('.krequest'), out=answers / 'revenue.total_revenue.kopen')
    audited = shop.audit(proof, data=answers)
    sound = audited.openings['soundness']  # type: ignore[index]
    assert sound['mass_ratio'] == pytest.approx(1.0) and sound['mass_is_large'] is False
    assert 'The total mass is 1.0 times the result.' in str(audited)


def test_an_aggregate_of_aggregates_has_its_result_formula_derived_and_never_accepted(shop: Project) -> None:
    proved = shop.prove('best_day.best_day_revenue')
    proof = shop.root / str(proved.path)
    assert shop.audit(proof, accept=['nested']).passed
    assert not shop.audit(proof, accept=['share']).passed
    assert not shop.audit(proof, accept=['having']).passed
    failed = failing(shop.audit(proof))
    assert any('--accept nested' in m for m in failed), failed
    body = json.loads(proof.read_text())
    body['formula']['result'] = '$0 * 2'
    proof.write_text(json.dumps(fix_id(body)))
    audited = shop.audit(proof, accept_unchecked=True)
    assert not audited.passed
    assert any(m.startswith('derivation: the result is $0 * 2') for m in failing(audited)), failing(audited)


def test_a_proof_missing_what_the_derivation_reads_fails_its_structure(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    original = proof.read_text()
    for section, key in (('lineage', 'conditions'), ('formula', 'predicates')):
        body = json.loads(original)
        del body[section][key]
        proof.write_text(json.dumps(body))
        assert failing(shop.audit(proof)) == [f"structure: the proof has no '{section}.{key}'"]


def test_names_that_imitate_others_fail_the_derivation(shop: Project) -> None:
    assert proofs.derive('SUM(t.\u0430mount)', [], ['SUM'])['suspicious'] == ['\u0430mount']
    assert proofs.derive('SUM(t.amount)', [], ['SUM'])['suspicious'] == []
    assert proofs.derive('SUM(t.caf\u00e9)', [], ['SUM'])['suspicious'] == []
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    body = json.loads(proof.read_text())
    body['formula']['composed'] = body['formula']['composed'].replace('amount_cents', '\u0430mount_cents')
    body['formula']['digest'] = formula_digest(body['formula']['composed'])
    proof.write_text(json.dumps(fix_id(body)))
    assert any('can be mistaken for another' in m for m in failing(shop.audit(proof)))


def test_a_condition_no_row_decides_is_listed_by_category() -> None:
    derived = proofs.derive(
        'SUM(t.x)',
        ['WHERE: t.y = 1 AND SUM(t.x) > 3', 'HAVING: SUM(t.x) > 5', 'QUALIFY: ROW_NUMBER() = 1'],
        ['SUM'],
    )
    assert derived['predicates'] == ['t.y = 1']
    assert sorted(u['category'] for u in derived['unchecked']) == ['having', 'having', 'window']


def test_a_distinct_aggregate_has_no_derivation() -> None:
    # 9 orders from 3 customers stated as 9, and SUM(DISTINCT) stated as 90 for a true 10: no
    # share of a row gives a distinct aggregate, so nothing may be derived for it.
    assert proofs.derive('COUNT(DISTINCT t.customer_id)', [], ['COUNT'])['result'] is None
    assert proofs.derive('SUM(DISTINCT t.x)', [], ['SUM'])['result'] is None
    assert proofs.derive('COUNT(DISTINCT MAX(t.x))', [], ['COUNT'])['result'] is None
    assert proofs.derive('COUNT(DISTINCT t.x) / COUNT(*)', [], ['COUNT', 'COUNT'])['result'] is None
    assert proofs.derive('SUM(t.x)', [], ['SUM'])['result'] == '$0'


def test_a_proof_of_a_distinct_aggregate_fails_the_audit_even_with_the_code(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    body = json.loads(proof.read_text())
    composed = body['formula']['composed']
    assert composed.startswith('SUM(')
    body['formula']['composed'] = 'SUM(DISTINCT ' + composed[len('SUM(') :]
    body['formula']['digest'] = formula_digest(body['formula']['composed'])
    proof.write_text(json.dumps(fix_id(body)))
    for audited in (
        shop.audit(proof),
        shop.audit(proof, code=True),
        shop.audit(proof, accept_unchecked=True),
    ):
        assert not audited.passed
        assert any(m.startswith('derivation: ') for m in failing(audited)), failing(audited)


def test_a_formula_or_conditions_too_large_are_refused_before_they_are_parsed() -> None:
    with pytest.raises(ValueError, match='too many aggregates'):
        proofs.derive('+'.join(['SUM(t.x)'] * 10_000), [], ['SUM'] * 10_000)
    with pytest.raises(ValueError, match='too many conditions'):
        proofs.derive('SUM(t.x)', ['WHERE: t.y = 1'] * 10_000, ['SUM'])
    with pytest.raises(ValueError, match='too large'):
        proofs.derive('SUM(t.x)', ['WHERE: ' + ' AND '.join(['t.y = 1'] * 60_000)], ['SUM'])


def test_a_proof_with_conditions_nested_deeply_is_a_failure_not_a_traceback(shop: Project) -> None:
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    original = json.loads(proof.read_text())
    for count in (3_000, 60_000):
        body = json.loads(json.dumps(original))
        body['lineage']['conditions'] = ['WHERE: ' + ' AND '.join(f't.y = {i}' for i in range(count))]
        proof.write_text(json.dumps(fix_id(body)))
        audited = shop.audit(proof)
        assert not audited.passed and failing(audited)
        assert not shop.audit(proof, code=True).passed


def test_the_conjuncts_of_a_long_conjunction_are_listed_without_recursion() -> None:
    derived = proofs.derive(
        'SUM(t.x)', ['WHERE: ' + ' AND '.join(f't.y = {i}' for i in range(3_000))], ['SUM']
    )
    assert derived['predicates'][:2] == ['t.y = 0', 't.y = 1'] and len(derived['predicates']) == 3_000


def test_accepting_a_nested_aggregate_says_its_leaves_were_not_verified(shop: Project) -> None:
    proved = shop.prove('best_day.best_day_revenue')
    proof = shop.root / str(proved.path)
    for accepted in (shop.audit(proof, accept=['nested']), shop.audit(proof, accept=['*'])):
        assert accepted.passed
        assert any('leaves' in item and 'not verified' in item for item in accepted.accepted_unchecked), (
            accepted.accepted_unchecked
        )


CLI = 'import sys; from konstruct.interfaces.cli import main; sys.exit(main(sys.argv[1:]))'


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """The command line in a process of its own: the SQL parser is compiled, and a text nested
    deeply enough ends the process, which would end pytest."""
    return subprocess.run(
        [sys.executable, '-I', '-c', CLI, '--no-color', *args], capture_output=True, text=True, timeout=120
    )


def forged(shop: Project, change: Any, *, formula: str | None = None) -> Path:
    """The shop's revenue proof with ``change`` applied to its body and its id put right."""
    proved = shop.prove('revenue.total_revenue')
    proof = shop.root / str(proved.path)
    body = json.loads(proof.read_text())
    change(body)
    if formula is not None:
        body['formula']['composed'] = formula
        body['formula']['digest'] = formula_digest(formula)
    proof.write_text(json.dumps(fix_id(body)))
    return proof


N = 6_000


def nest(opener: str, closer: str, inner: str = 'x', times: int = N) -> str:
    return opener * times + inner + closer * times


# Text that nests deeply where a count of bracket characters sees little: a closer in a comment or
# a string lowers such a count, and sqlglot's parser ignores it.
FORMULAS = {
    'brackets': 'SUM(' + nest('(', ')') + ')',
    'calls': 'SUM(' + nest('ABS(', ')') + ')',
    'square': 'SUM(a) + ' + nest('[/*]*/', ']', '1'),
    'square_string': 'SUM(a) + ' + nest("[']', ", ']', '1'),
    'curly': 'SUM(a) + ' + nest("{/*}*/'k': ", '}', '1'),
    'comment': 'SUM(' + nest('ABS(/*)*/ ', ')') + ')',
    'string': 'SUM(' + nest("ABS(')' || ", ')') + ')',
    'cases': 'SUM(' + nest('CASE WHEN x THEN 1 ELSE ', ' END', '1', 9_000) + ')',
    'end_as_a_name': 'SUM(' + nest('ABS(end = NOT end IS NOT NULL AND - ', ')', '1', 1_990) + ')',
    'wrapped_cases': 'ABS(' + nest('CASE WHEN ', ' END', nest('ABS(/*)*/ ', ')', '1', 4_500), 1_000) + ')',
}


def _in_condition(name: str) -> Any:
    def change(body: dict[str, Any]) -> None:
        body['lineage']['conditions'] = [f'WHERE: {FORMULAS[name]} = 1']

    return change


def _in_pin(name: str) -> Any:
    def change(body: dict[str, Any]) -> None:
        body['lineage']['pin']['formula'] = FORMULAS[name]

    return change


def _in_pin_condition(name: str) -> Any:
    def change(body: dict[str, Any]) -> None:
        body['lineage']['pin']['rows'] = [
            {'relation': 'main.orders', 'conditions': [f'WHERE: {FORMULAS[name]} = 1']}
        ]

    return change


@pytest.mark.parametrize('name', sorted(FORMULAS))
@pytest.mark.parametrize('where', ['formula', 'condition', 'pin', 'pin_condition'])
def test_text_nested_deeply_is_refused_before_the_parser_sees_it(
    shop: Project, name: str, where: str
) -> None:
    changes = {'condition': _in_condition, 'pin': _in_pin, 'pin_condition': _in_pin_condition}
    proof = forged(
        shop,
        changes[where](name) if where in changes else (lambda body: None),
        formula=FORMULAS[name] if where == 'formula' else None,
    )
    plain = run_cli('-C', str(shop.root), 'audit', str(proof))
    with_code = run_cli('-C', str(shop.root), 'audit', str(proof), '--code')
    for run in (plain, with_code):
        assert run.returncode in (0, 1), (run.returncode, run.stderr[-300:])
        assert 'Traceback' not in run.stderr
    if where.startswith('pin'):
        assert with_code.returncode == 1 and 'cannot be compared with the code' in with_code.stderr
    else:
        assert plain.returncode == 1 and 'The proof does not hold.' in plain.stdout


ORACLE_Q = "q'[ ' ]' + " + nest('(', ')', 'x', 6_000)
"""Oracle reads ``q'[ ' ]'`` as one string. Every other dialect finds an unterminated quote."""


def in_dialect(shop: Project, dialect: str) -> None:
    """The shop's graph as a project that reads ``dialect`` built it."""
    path = shop.root / 'konstruct-out' / 'graph.json'
    graph = json.loads(path.read_text())
    graph['meta']['dialect'] = dialect
    path.write_text(json.dumps(graph))


def pin_formula(text: str) -> Any:
    def change(body: dict[str, Any]) -> None:
        body['lineage']['pin']['formula'] = text

    return change


HOSTILE_PINS = {
    'oracle_quote': ('oracle', ORACLE_Q),
    'end_as_a_name': ('duckdb', FORMULAS['end_as_a_name']),
    'comment': ('duckdb', FORMULAS['comment']),
}


@pytest.mark.parametrize('name', sorted(HOSTILE_PINS))
def test_a_pin_nested_in_the_projects_own_dialect_is_refused_under_code(shop: Project, name: str) -> None:
    dialect, text = HOSTILE_PINS[name]
    in_dialect(shop, dialect)
    proof = forged(shop, pin_formula(text))
    run = run_cli('-C', str(shop.root), 'audit', str(proof), '--code')
    assert run.returncode == 1, (run.returncode, run.stderr[-300:])
    assert 'cannot be compared with the code' in run.stderr


@pytest.mark.parametrize('name', sorted(HOSTILE_PINS))
def test_a_hostile_proof_leaves_the_mcp_server_alive(shop: Project, name: str) -> None:
    import anyio
    from mcp import Client, StdioServerParameters

    dialect, text = HOSTILE_PINS[name]
    in_dialect(shop, dialect)
    good = shop.root / str(shop.prove('revenue.total_revenue').path)
    hostile = forged(shop, pin_formula(text))
    params = StdioServerParameters(
        command=sys.executable, args=['-m', 'konstruct.interfaces.cli', 'mcp', '--path', str(shop.root)]
    )

    async def run() -> tuple[Any, Any]:
        async with Client(params) as client:
            first = await client.call_tool('audit_proof', {'proof': str(hostile), 'code': True})
            second = await client.call_tool('audit_proof', {'proof': str(good), 'code': False})
            return first, second

    first, second = anyio.run(run)
    assert first.is_error or first.structured_content['ok'] is False
    assert second.structured_content['ok'] is True


def test_a_closer_that_matches_no_opener_lowers_no_depth() -> None:
    assert proofs._shape('ABS(end = 1 AND end IS NULL)') == (1, 1)
    assert proofs._shape('CASE WHEN a THEN 1 END + ABS(1)') == (1, 2)
    assert proofs._shape('((]]}}))') == (2, 2)
    assert proofs._shape("q'[ ' ]' + (", 'oracle') == (1, 1)
    assert proofs._shape("q'[ ' ]' + (") is None


PARSE = """
import sys, threading
import sqlglot
from konstruct.analysis import proofs

levels, size = int(sys.argv[1]), int(sys.argv[2])
text = 'ABS(' * levels + 'x' + ')' * levels
if size:
    threading.stack_size(size)
    thread = threading.Thread(target=lambda: sqlglot.parse_one(text))
    thread.start()
    thread.join()
else:
    try:
        proofs._on_big_stack(lambda: sqlglot.parse_one(text))
    except RecursionError:
        print('refused')
        sys.exit(0)
print('parsed')
"""


def parse_in_a_process(levels: int, stack: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-I', '-c', PARSE, str(levels), str(stack)],
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_the_stack_of_the_parsing_thread_holds_more_than_the_process_default() -> None:
    # 6,000 levels end a process that parses on a stack of 8 MB (a signal), and here are read, or
    # stopped by Python's own limit where the interpreter counts the parser's compiled frames
    # (3.11), without ending the process.
    run = parse_in_a_process(6_000)
    assert run.returncode == 0 and run.stdout.strip() in {'parsed', 'refused'}, run.stderr[-300:]
    # 100,000 characters of nested calls, 24,000 levels, are read or stopped by Python's own
    # limit, and never end the process, which is the worst the size caps allow.
    assert parse_in_a_process(24_000).returncode == 0
    # The parser needs a stack: 2,000 levels in a thread of 1 MB end the process, or, where the
    # interpreter guards its own stack (3.14), fail in that thread with a stack overflow.
    small = parse_in_a_process(2_000, 1 << 20)
    assert small.returncode < 0 or 'Stack overflow' in small.stderr, small.stderr[-300:]


PARTS = {
    # A quote that hides the brackets from the whole text, and a comment that closes it: the part
    # after the first ': ' is 99,000 brackets deep.
    'rest': "WHERE' JOIN ON: " + '(' * 99_000 + "a -- '",
    # The reading a join names in its label, which explain parses on its own.
    'reading': "LEFT' JOIN " + '(' * 99_000 + "a ON: x'",
}


@pytest.mark.parametrize('name', sorted(PARTS))
def test_the_parts_of_a_condition_that_explain_parses_are_measured_too(shop: Project, name: str) -> None:
    condition = PARTS[name]
    shape = proofs._shape(condition)
    assert shape is not None and shape[0] < 2
    with pytest.raises(ValueError, match='nested'):
        proofs._check_pin_text(None, {'rows': [{'relation': 'r', 'conditions': [condition]}]})
    proof = forged(
        shop,
        lambda body: body['lineage']['pin'].update(
            rows=[{'relation': 'main.orders', 'conditions': [condition]}]
        ),
    )
    run = run_cli('-C', str(shop.root), 'audit', str(proof), '--code')
    assert run.returncode == 1, (run.returncode, run.stderr[-300:])
    assert 'cannot be compared with the code' in run.stderr


WORKER = """
import threading
from konstruct.analysis import proofs

default = threading.stack_size()
seen = []

def work():
    seen.append((threading.get_ident(), threading.stack_size()))

proofs._on_big_stack(work)
proofs._on_big_stack(work)
assert threading.stack_size() == default, threading.stack_size()
assert len({ident for ident, _ in seen}) == 1 and seen[0][0] != threading.get_ident()
assert {size for _, size in seen} == {default}, seen
print('ok')
"""


def test_only_the_parsing_thread_has_the_large_stack() -> None:
    """The stack size is process-wide: it is raised once, as that thread starts, and every thread
    started during or after a parse has the default."""
    run = subprocess.run([sys.executable, '-I', '-c', WORKER], capture_output=True, text=True, timeout=60)
    assert run.stdout.strip() == 'ok', run.stderr[-500:]


def test_a_formula_with_very_many_aggregates_is_refused_without_parsing_it() -> None:
    with pytest.raises(ValueError, match='too many brackets'):
        proofs.derive('+'.join(['SUM(a)'] * 14_142), [], ['SUM'])


def test_a_pin_too_large_is_refused_before_it_is_read(shop: Project) -> None:
    proof = forged(shop, lambda body: body['lineage']['pin'].update(formula='x + ' * 200_000 + 'x'))
    with pytest.raises(proofs.ProofError, match='too large to compare with the code'):
        shop.audit(proof, code=True)
