"""The private data handshake: the CLI end to end on two projects that share some customers, what
its files hold, the shape of its JSON and the ways it refuses."""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import shutil
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import _core
from konstruct.analysis.handshake import HandshakeError, duration
from konstruct.interfaces.cli import main
from konstruct.interfaces.project import Project

FIXTURES = Path(__file__).parent / 'fixtures'


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = main(['--no-color', *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def site(tmp_path: Path, name: str) -> Path:
    """A copy of a fixture project with its customers loaded into a DuckDB file, as a warehouse."""
    root = tmp_path / name
    shutil.copytree(FIXTURES / f'handshake_{name}', root)
    with duckdb.connect(str(root / 'warehouse.duckdb')) as con:
        con.execute(
            'create table customers as select customer_id, email, cast(revenue as decimal(12, 2)) as revenue, '
            'status from read_csv_auto(?)',
            [str(root / 'customers.csv')],
        )
    return root


@pytest.fixture
def a(tmp_path: Path) -> Path:
    return site(tmp_path, 'a')


@pytest.fixture
def b(tmp_path: Path) -> Path:
    return site(tmp_path, 'b')


def rows(root: Path) -> list[dict[str, str]]:
    with (root / 'customers.csv').open(newline='') as f:
        return list(csv.DictReader(f))


def email(value: str) -> str | None:
    return _core.handshake_normalise('email', value)


def truth(a: Path, b: Path) -> tuple[int, Decimal]:
    """The overlap's size and the total of b's revenue over it, by direct computation."""
    ours = {email(r['email']) for r in rows(a)} - {None}
    count = len({email(r['email']) for r in rows(b)} & ours)
    total = sum((Decimal(r['revenue']) for r in rows(b) if email(r['email']) in ours), Decimal(0))
    return count, total


def data(root: Path) -> list[str]:
    return ['--table', 'customers', '--column', 'email', '--warehouse', str(root / 'warehouse.duckdb')]


def handshake(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, work: Path, *start: str, ask_sum: bool = True
) -> dict[str, Any]:
    """The three steps and the receipt, with a `--json` document for each."""
    out: dict[str, Any] = {}
    sum_args = ['--sum', 'revenue'] if ask_sum else []
    steps = [
        (
            'start',
            [
                'start',
                '--entity',
                'customer',
                '--key',
                'email',
                *data(a),
                *sum_args,
                *start,
                '-o',
                str(work / 'offer.kh'),
                '--state',
                str(work / 'a.state'),
                '--json',
            ],
        ),
        (
            'answer',
            [
                'answer',
                str(work / 'offer.kh'),
                *data(b),
                *(['--sum-column', 'revenue'] if ask_sum else []),
                '-o',
                str(work / 'answer.kh'),
                '--state',
                str(work / 'b.state'),
                '--json',
            ],
        ),
        (
            'finish',
            [
                'finish',
                str(work / 'answer.kh'),
                '--state',
                str(work / 'a.state'),
                '-o',
                str(work / 'receipt.kh'),
                '--json',
            ],
        ),
        ('settle', ['finish', str(work / 'receipt.kh'), '--state', str(work / 'b.state'), '--json']),
    ]
    for name, args in steps:
        code, text, err = run(capsys, 'handshake', *args)
        assert code == 0, f'{name}: {err}'
        out[name] = json.loads(text)
    return out


def test_the_count_and_the_sum_are_the_direct_computation(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    count, total = truth(a, b)
    assert count == 40 and total > 0
    out = handshake(capsys, a, b, tmp_path)
    assert out['finish']['role'] == 'starter' and out['finish']['count'] == count
    assert out['settle']['role'] == 'answerer' and out['settle']['count'] == count
    assert Decimal(out['settle']['sum']) == total
    assert out['finish']['their_size'] == 1000 and out['finish']['my_size'] == 1000


def test_a_count_alone_needs_no_sum(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    out = handshake(capsys, a, b, tmp_path, ask_sum=False)
    assert out['finish']['count'] == 40
    assert out['settle']['sum'] is None and out['settle']['metric'] is None


def test_the_json_of_each_step_has_its_shape(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    out = handshake(capsys, a, b, tmp_path, '--pad', '200', '--normalise', 'email+plus')
    start, answer, finish, settle = (out[k] for k in ('start', 'answer', 'finish', 'settle'))
    for document in out.values():
        assert document['format_version'] == 1
        assert document['reveals'] and all(isinstance(r, str) for r in document['reveals'])
    assert set(start) >= {
        'step',
        'file',
        'state',
        'id',
        'entity',
        'key',
        'normaliser',
        'sum',
        'min_overlap',
        'pad',
        'expires',
        'sizes',
        'definitions',
    }
    assert start['normaliser'] == 'email+plus' and start['pad'] == 200
    assert start['sizes'] == {'rows': 120, 'dropped': 0, 'distinct': 120, 'padded': 200}
    assert answer['sizes'] == {'rows': 123, 'dropped': 2, 'distinct': 120, 'padded': 200}
    assert answer['normaliser'] == 'email+plus' and answer['offer_size'] == 200
    assert answer['scale'] == 2 and answer['sum'] == 'revenue'
    assert set(finish) >= {
        'step',
        'role',
        'count',
        'withheld',
        'threshold',
        'sum',
        'metric',
        'my_size',
        'their_size',
        'receipt',
        'agreement',
    }
    assert finish['withheld'] is False and finish['receipt'].endswith('receipt.kh')
    assert settle['threshold'] == 10


def test_each_step_prints_what_it_reveals(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    code, text, _ = run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    assert code == 0
    assert 'What this reveals:' in text and 'no identifier' in text
    assert f'Your secret is in {tmp_path / "a.state"}' in text
    code, text, _ = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 0 and 'What this reveals:' in text
    assert 'they hold 1000 identifiers or fewer' in text
    code, text, _ = run(
        capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(tmp_path / 'a.state')
    )
    assert code == 0 and '40 customers are in both sets.' in text
    assert 'Nothing was sent' in text


def test_no_file_holds_an_identifier_or_a_hash_of_one(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    """A guess at an identifier cannot be checked against any file: the points are blinded by a
    secret, so hashing every plausible email gives nothing to look up."""
    handshake(capsys, a, b, tmp_path)
    guesses: set[str] = set()
    for root in (a, b):
        guesses |= {e for r in rows(root) if (e := email(r['email']))}
    guesses |= {f'user{i:03d}@example.com' for i in range(400)}
    needles: set[bytes] = set()
    for guess in guesses:
        raw = guess.encode()
        needles |= {
            raw,
            hashlib.sha256(raw).digest(),
            hashlib.sha512(raw).digest(),
            hashlib.md5(raw).digest(),
            hashlib.sha1(raw).digest(),
            hashlib.sha256(guess.upper().encode()).digest(),
        }
    for name in ('offer.kh', 'answer.kh', 'receipt.kh'):
        text = (tmp_path / name).read_text()
        document = json.loads(text)
        assert 'example.com' not in text and '@' not in text
        blobs = [
            base64.b64decode(v)
            for k, v in document.items()
            if k in ('points', 'blinded', 'first', 'second') and isinstance(v, str)
        ]
        assert blobs
        for blob in blobs:
            pieces = {blob[i : i + 32] for i in range(0, len(blob), 32)}
            assert not pieces & needles
            assert not any(n in blob for n in needles if len(n) >= 16)
        for hashed in needles:
            assert hashed.hex() not in text


def test_the_order_of_the_lists_follows_no_row_order(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    """Two offers from the same rows share no point and no order: each has its own secret and shuffle."""
    first, second = tmp_path / 'one', tmp_path / 'two'
    first.mkdir()
    second.mkdir()
    handshake(capsys, a, b, first)
    handshake(capsys, a, b, second)

    def points(path: Path) -> list[bytes]:
        raw = base64.b64decode(json.loads(path.read_text())['points'])
        return [raw[i : i + 32] for i in range(0, len(raw), 32)]

    assert not set(points(first / 'offer.kh')) & set(points(second / 'offer.kh'))


def test_lists_are_padded_and_a_small_overlap_is_withheld(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    out = handshake(capsys, a, b, tmp_path, '--pad', '64', '--min-overlap', '41')
    assert out['start']['sizes']['padded'] == 128
    assert out['finish']['count'] is None and out['finish']['withheld'] is True
    assert out['settle']['count'] is None and out['settle']['sum'] is None
    receipt = json.loads((tmp_path / 'receipt.kh').read_text())
    assert receipt['withheld'] is True and receipt['count'] is None and receipt['first'] is None


def test_withheld_text_names_the_threshold(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '--min-overlap',
        '41',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    code, text, _ = run(
        capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(tmp_path / 'a.state')
    )
    assert code == 0
    assert 'below the minimum of 41' in text and '40 customers' not in text


@pytest.mark.skipif(os.name == 'nt', reason='file modes')
def test_the_secret_is_private_and_deleted_on_finish(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    state = tmp_path / 'a.state'
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    secret = json.loads(state.read_text())['secret']
    assert secret not in (tmp_path / 'offer.kh').read_text()
    run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    code, _, _ = run(capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(state))
    assert code == 0 and not state.exists()
    # Finishing again has no secret to finish with: an answer cannot be replayed.
    code, _, err = run(capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(state))
    assert code == 1 and 'no state file' in err


@pytest.mark.skipif(os.name == 'nt', reason='file modes')
def test_a_state_file_others_can_read_is_refused(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    (tmp_path / 'a.state').chmod(0o644)
    code, _, err = run(
        capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(tmp_path / 'a.state')
    )
    assert code == 1 and 'chmod 600' in err


def test_a_pending_state_is_never_overwritten(
    capsys: pytest.CaptureFixture[str], a: Path, tmp_path: Path
) -> None:
    args = [
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    ]
    assert run(capsys, *args)[0] == 0
    before = (tmp_path / 'a.state').read_text()
    code, _, err = run(capsys, *args)
    assert code == 1 and 'a handshake may be pending' in err
    assert (tmp_path / 'a.state').read_text() == before


def edit(path: Path, **changes: Any) -> None:
    document = json.loads(path.read_text())
    document.update(changes)
    path.write_text(json.dumps(document))


def start_and_answer(capsys: pytest.CaptureFixture[str], a: Path, b: Path, work: Path, *extra: str) -> None:
    assert (
        run(
            capsys,
            'handshake',
            'start',
            '--entity',
            'customer',
            '--key',
            'email',
            *data(a),
            '-o',
            str(work / 'offer.kh'),
            '--state',
            str(work / 'a.state'),
        )[0]
        == 0
    )
    assert (
        run(
            capsys,
            'handshake',
            'answer',
            str(work / 'offer.kh'),
            *data(b),
            '--no-sum',
            *extra,
            '-o',
            str(work / 'answer.kh'),
            '--state',
            str(work / 'b.state'),
        )[0]
        == 0
    )


def test_a_stale_offer_is_not_answered(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '--valid-for',
        '1h',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    document = json.loads((tmp_path / 'offer.kh').read_text())
    edit(tmp_path / 'offer.kh', created=document['created'] - 7200, expires=document['expires'] - 7200)
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 1 and 'expired' in err
    assert not (tmp_path / 'answer.kh').exists() and not (tmp_path / 'b.state').exists()


def test_an_answer_for_another_offer_is_refused(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    one, two = tmp_path / 'one', tmp_path / 'two'
    one.mkdir()
    two.mkdir()
    start_and_answer(capsys, a, b, one)
    start_and_answer(capsys, a, b, two)
    code, _, err = run(capsys, 'handshake', 'finish', str(two / 'answer.kh'), '--state', str(one / 'a.state'))
    assert code == 1 and 'different offer' in err
    assert (one / 'a.state').exists(), 'a refused answer does not spend the secret'
    assert run(capsys, 'handshake', 'finish', str(one / 'answer.kh'), '--state', str(one / 'a.state'))[0] == 0


def test_hostile_files_are_refused_not_crashed_on(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    start_and_answer(capsys, a, b, tmp_path)
    answer = json.loads((tmp_path / 'answer.kh').read_text())
    bad_point = base64.b64encode(b'\xff' * 32 * 1000).decode()
    identity = base64.b64encode(b'\x00' * 32 * 1000).decode()
    repeated = base64.b64encode((b'\x01' * 32) * 1000).decode()
    cases = {
        'not json': b'{',
        'binary': bytes(range(256)),
        'empty': b'',
        'array': b'[]',
        'other format': json.dumps({**answer, 'format': 'x'}).encode(),
        'future version': json.dumps({**answer, 'format_version': 2}).encode(),
        'invalid points': json.dumps({**answer, 'blinded': bad_point}).encode(),
        'identity points': json.dumps({**answer, 'blinded': identity}).encode(),
        'repeated points': json.dumps({**answer, 'points': repeated}).encode(),
        'wrong count': json.dumps({**answer, 'blinded': answer['blinded'][:-44]}).encode(),
        'control characters': json.dumps({**answer, 'normaliser': 'a\x1b[2J'}).encode(),
        'an offer': (tmp_path / 'offer.kh').read_bytes(),
    }
    for name, content in cases.items():
        hostile = tmp_path / 'hostile.kh'
        hostile.write_bytes(content)
        code, _, err = run(capsys, 'handshake', 'finish', str(hostile), '--state', str(tmp_path / 'a.state'))
        assert code == 1, name
        assert 'Traceback' not in err and err.strip(), name
        assert (tmp_path / 'a.state').exists(), name


def test_an_oversized_file_is_refused_before_it_is_read(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    start_and_answer(capsys, a, b, tmp_path)
    big = tmp_path / 'big.kh'
    with big.open('wb') as f:
        f.truncate(_core.HANDSHAKE_MAX_FILE_BYTES + 1)
    code, _, err = run(capsys, 'handshake', 'finish', str(big), '--state', str(tmp_path / 'a.state'))
    assert code == 1 and 'bytes' in err
    code, _, err = run(
        capsys, 'handshake', 'answer', str(big), *data(b), '--state', str(tmp_path / 'c.state')
    )
    assert code == 1 and 'bytes' in err


def test_an_offer_with_too_many_points_is_refused(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    start_and_answer(capsys, a, b, tmp_path)
    offer = json.loads((tmp_path / 'offer.kh').read_text())
    offer['points'] = base64.b64encode(b'\x01' * 32 * (_core.HANDSHAKE_MAX_SET + 1)).decode()
    (tmp_path / 'huge.kh').write_text(json.dumps(offer))
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'huge.kh'),
        *data(b),
        '--state',
        str(tmp_path / 'c.state'),
    )
    assert code == 1 and 'larger than' in err


def test_an_offer_smaller_than_the_minimum_is_refused(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '--pad',
        '1',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    offer = json.loads((tmp_path / 'offer.kh').read_text())
    offer['points'] = offer['points'][:128]
    (tmp_path / 'offer.kh').write_text(json.dumps(offer))
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 1 and 'fewer than the minimum overlap' in err


def test_normalisers_must_agree(capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '--normalise',
        'email+dots',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 1 and 'both sides must match' in err


def test_a_sum_needs_its_column_and_a_name_that_is_plain(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--key',
        'email',
        *data(a),
        '--sum',
        'revenue',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 2 and '--sum-column' in err
    code, _, err = run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--table',
        'customers; drop table x',
        '--column',
        'email',
        '--warehouse',
        str(b / 'warehouse.duckdb'),
        '-o',
        str(tmp_path / 'o2.kh'),
        '--state',
        str(tmp_path / 'x.state'),
    )
    assert code == 2 and 'not a plain name' in err
    assert not (tmp_path / 'x.state').exists()


def test_the_warehouse_is_read_and_not_written(
    capsys: pytest.CaptureFixture[str], a: Path, tmp_path: Path
) -> None:
    path = a / 'warehouse.duckdb'
    before = path.stat().st_mtime_ns, path.read_bytes()
    assert (
        run(
            capsys,
            'handshake',
            'start',
            '--entity',
            'customer',
            '--key',
            'email',
            *data(a),
            '-o',
            str(tmp_path / 'offer.kh'),
            '--state',
            str(tmp_path / 'a.state'),
        )[0]
        == 0
    )
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before


def test_a_csv_or_parquet_file_is_a_source(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    parquet = tmp_path / 'b.parquet'
    with duckdb.connect() as con:
        con.execute(
            f"copy (select email, revenue from read_csv_auto('{b / 'customers.csv'}')) to '{parquet}' (format parquet)"
        )
    for source in (a / 'customers.csv', parquet):
        work = tmp_path / source.suffix.strip('.')
        work.mkdir()
        assert (
            run(
                capsys,
                'handshake',
                'start',
                '--entity',
                'customer',
                '--file',
                str(a / 'customers.csv'),
                '--column',
                'email',
                '-o',
                str(work / 'offer.kh'),
                '--state',
                str(work / 'a.state'),
            )[0]
            == 0
        )
        assert (
            run(
                capsys,
                'handshake',
                'answer',
                str(work / 'offer.kh'),
                '--file',
                str(source),
                '--column',
                'email',
                '-o',
                str(work / 'answer.kh'),
                '--state',
                str(work / 'b.state'),
            )[0]
            == 0
        )
        code, out, _ = run(
            capsys, 'handshake', 'finish', str(work / 'answer.kh'), '--state', str(work / 'a.state'), '--json'
        )
        assert code == 0
        expected = 120 if source.suffix == '.csv' else 40
        assert json.loads(out)['count'] == expected
    code, _, err = run(
        capsys,
        'handshake',
        'start',
        '--entity',
        'customer',
        '--file',
        str(tmp_path / 'x.txt'),
        '--column',
        'email',
        '-o',
        str(tmp_path / 'o.kh'),
        '--state',
        str(tmp_path / 'z.state'),
    )
    assert code == 2 and 'csv' in err


def test_the_ontology_names_the_data_and_the_definitions_are_compared(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    for root in (a, b):
        assert run(capsys, 'build', '-C', str(root), '--no-dbt')[0] == 0
    count, total = truth(a, b)
    assert (
        run(
            capsys,
            'handshake',
            '-C',
            str(a),
            'start',
            '--entity',
            'customer',
            '--key',
            'email',
            '--sum',
            'revenue',
            '--no-build',
            '-o',
            str(tmp_path / 'offer.kh'),
            '--state',
            str(tmp_path / 'a.state'),
        )[0]
        == 0
    )
    peek = _core.handshake_peek(str(tmp_path / 'offer.kh'))
    assert peek['sum'] == 'revenue' and set(peek['definitions']) >= {'entity.definition', 'metric.currency'}
    code, out, err = run(
        capsys,
        'handshake',
        '-C',
        str(b),
        'answer',
        str(tmp_path / 'offer.kh'),
        '--no-build',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
        '--json',
    )
    assert code == 0, err
    status = {item['name']: item['status'] for item in json.loads(out)['agreement']}
    assert status['entity.definition'] == 'agree'
    assert status['metric.currency'] == 'agree'
    assert status['metric.definition'] == 'differ'
    code, out, _ = run(
        capsys,
        'handshake',
        'finish',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
        '-o',
        str(tmp_path / 'receipt.kh'),
        '--json',
    )
    assert json.loads(out)['count'] == count
    code, out, _ = run(
        capsys,
        'handshake',
        'finish',
        str(tmp_path / 'receipt.kh'),
        '--state',
        str(tmp_path / 'b.state'),
        '--json',
    )
    assert Decimal(json.loads(out)['sum']) == total


def test_the_python_api_makes_the_same_handshake(a: Path, b: Path, tmp_path: Path) -> None:
    pa, pb = Project(a), Project(b)
    offer = pa.handshake_start(
        'customer',
        'email',
        tmp_path / 'o.kh',
        table='customers',
        column='email',
        warehouse=str(a / 'warehouse.duckdb'),
        state=tmp_path / 'a.s',
        pad=100,
    )
    assert offer.sizes.padded == 200
    answer = pb.handshake_answer(
        tmp_path / 'o.kh',
        tmp_path / 'a.kh',
        table='customers',
        column='email',
        warehouse=str(b / 'warehouse.duckdb'),
        state=tmp_path / 'b.s',
        no_sum=True,
        pad=100,
    )
    assert answer.offer_size == 200
    result = pa.handshake_finish(tmp_path / 'a.kh', state=tmp_path / 'a.s')
    assert result.count == 40 and result.to_dict()['count'] == 40
    assert 'What this reveals:' in str(result)


def test_the_core_refuses_what_it_cannot_use(tmp_path: Path) -> None:
    with pytest.raises(_core.HandshakeFailure) as caught:
        _core.handshake_start(
            ['a@x.com'], entity='c', key='k', normaliser='nonsense', state_path=str(tmp_path / 's')
        )
    assert caught.value.args[0] == 'input'
    with pytest.raises(_core.HandshakeFailure) as caught:
        _core.handshake_start(
            ['a@x.com'] * 3, entity='c', key='k', normaliser='email', state_path=str(tmp_path / 's'), pad=0
        )
    assert caught.value.args[0] == 'input' and not (tmp_path / 's').exists()
    with pytest.raises(_core.HandshakeFailure) as caught:
        _core.handshake_start(
            ['a@x.com'],
            entity='c',
            key='k',
            normaliser='email',
            state_path=str(tmp_path / 's'),
            deadline=0,
            pad=4_000_000,
        )
    assert caught.value.args[0] in ('deadline', 'input')


def test_normalisers_write_identifiers_alike() -> None:
    assert _core.handshake_normalise('email', ' Ada@Example.COM ') == 'ada@example.com'
    assert _core.handshake_normalise('email+plus+dots', 'A.da+x@Example.com') == 'ada@example.com'
    assert _core.handshake_normalise('phone:44', '07911 123456') == '+447911123456'
    assert _core.handshake_normalise('phone', '07911 123456') is None
    assert _core.handshake_normalise('email', 'nobody') is None


def test_durations() -> None:
    assert duration('7d') == 604800 and duration('90s') == 90 and duration('30') == 30
    with pytest.raises(HandshakeError):
        duration('soon')


START = ['handshake', 'start', '--entity', 'customer', '--key', 'email']


@pytest.mark.parametrize(
    'option',
    [
        ['--pad', '-1'],
        ['--pad', '0'],
        ['--pad', '99999999999999999999'],
        ['--min-overlap', '-1'],
        ['--min-overlap', '0'],
        ['--min-overlap', '99999999999999999999'],
        ['--deadline', '-1'],
        ['--deadline', '0'],
        ['--deadline', '99999999999999999999'],
        ['--valid-for', '99999999999999999999d'],
        ['--valid-for', '400d'],
    ],
)
def test_a_number_out_of_range_is_a_usage_error_and_not_a_traceback(
    capsys: pytest.CaptureFixture[str], a: Path, tmp_path: Path, option: list[str]
) -> None:
    args = [*START, *data(a), '-o', str(tmp_path / 'offer.kh'), '--state', str(tmp_path / 'a.state'), *option]
    try:
        code, _, err = run(capsys, *args)
    except SystemExit as exited:  # argparse refuses a sign before the command runs
        code, err = int(exited.code or 0), capsys.readouterr().err
    assert code == 2, err
    assert 'Traceback' not in err and 'OverflowError' not in err
    assert not (tmp_path / 'offer.kh').exists() and not (tmp_path / 'a.state').exists()


def test_a_number_out_of_range_when_answering_or_finishing_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    start_and_answer(capsys, a, b, tmp_path)
    for option in (
        ['--pad', '-1'],
        ['--min-overlap', '-1'],
        ['--min-overlap', '0'],
        ['--deadline', '-1'],
        ['--scale', '-1'],
    ):
        for step in (
            [
                'answer',
                str(tmp_path / 'offer.kh'),
                *data(b),
                '--no-sum',
                '--state',
                str(tmp_path / 'c.state'),
            ],
            ['finish', str(tmp_path / 'answer.kh'), '--state', str(tmp_path / 'a.state')],
        ):
            if step[0] == 'finish' and option[0] != '--deadline':
                continue
            try:
                code, _, err = run(capsys, 'handshake', *step, *option)
            except SystemExit as exited:
                code, err = int(exited.code or 0), capsys.readouterr().err
            assert code == 2 and 'Traceback' not in err, (step[0], option)
    assert (tmp_path / 'a.state').exists() and not (tmp_path / 'c.state').exists()


def test_a_value_the_sum_cannot_carry_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    code, _, _ = run(
        capsys,
        *START,
        *data(a),
        '--sum',
        'revenue',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    assert code == 0
    huge = tmp_path / 'huge.csv'
    huge.write_text('email,revenue\nperson100@example.com,1e23\n')
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        '--file',
        str(huge),
        '--column',
        'email',
        '--sum-column',
        'revenue',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 2 and 'more than a sum can carry' in err and 'Traceback' not in err
    assert not (tmp_path / 'b.state').exists()


def test_a_usage_error_exits_two_and_a_failure_of_the_run_exits_one(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    def started(*source: str) -> int:
        state = tmp_path / f's{len(list(tmp_path.glob("s*")))}'
        return run(capsys, *START, *source, '-o', str(tmp_path / 'o.kh'), '--state', str(state))[0]

    warehouse = ['--warehouse', str(a / 'warehouse.duckdb')]
    # Usage and input: a column that is not there, a source of an unknown kind, a value that is not a number.
    assert started('--table', 'customers', '--column', 'nope', *warehouse) == 2
    assert started('--file', str(a / 'customers.csv'), '--column', 'nope') == 2
    assert started('--file', str(a / 'definitions.yml'), '--column', 'email') == 2
    # The run: a table, a file or a warehouse that is not there.
    assert started('--table', 'nothing', '--column', 'email', *warehouse) == 1
    assert started('--file', str(tmp_path / 'absent.csv'), '--column', 'email') == 1
    assert (
        started('--table', 'customers', '--column', 'email', '--warehouse', str(tmp_path / 'no.duckdb')) == 1
    )
    start_and_answer(capsys, a, b, tmp_path)
    code, _, _ = run(
        capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(tmp_path / 'none')
    )
    assert code == 1
    assert not list(tmp_path.glob('s[0-9]*')), 'a refused start leaves no state behind'


def test_a_total_over_the_bound_is_a_failure_of_the_run(
    capsys: pytest.CaptureFixture[str], a: Path, tmp_path: Path
) -> None:
    run(
        capsys,
        *START,
        *data(a),
        '--sum',
        'revenue',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    big = tmp_path / 'big.csv'
    big.write_text('email,revenue\nperson100@example.com,600000000000\nperson101@example.com,600000000000\n')
    code, _, err = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        '--file',
        str(big),
        '--column',
        'email',
        '--sum-column',
        'revenue',
        '--scale',
        '0',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 1 and 'Traceback' not in err, err


def test_a_receipt_that_cannot_be_written_leaves_the_state_for_another_try(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    start_and_answer(capsys, a, b, tmp_path)
    state = tmp_path / 'a.state'
    code, _, err = run(
        capsys,
        'handshake',
        'finish',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(state),
        '-o',
        str(tmp_path),
    )
    assert code == 1 and 'cannot write' in err
    assert state.exists(), 'the secret is kept so that the step can be run again'
    code, text, _ = run(
        capsys,
        'handshake',
        'finish',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(state),
        '-o',
        str(tmp_path / 'r.kh'),
    )
    assert code == 0 and '40 customers' in text
    assert (tmp_path / 'r.kh').exists() and not state.exists()


@pytest.mark.skipif(os.name == 'nt', reason='links')
def test_a_state_that_is_a_link_is_refused_and_its_target_left_alone(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    start_and_answer(capsys, a, b, tmp_path)
    real = tmp_path / 'a.state'
    link = tmp_path / 'link.state'
    link.symlink_to(real)
    before = real.read_bytes()
    code, _, err = run(capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(link))
    assert code == 1 and 'not a link' in err
    assert real.read_bytes() == before and link.is_symlink()


def test_the_answer_says_that_the_state_is_needed_again(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    run(capsys, *START, *data(a), '-o', str(tmp_path / 'offer.kh'), '--state', str(tmp_path / 'a.state'))
    code, text, _ = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--no-sum',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 0 and 'needed again' not in text and 'finishing with their receipt needs it' in text


def test_what_a_step_reveals_does_not_claim_that_nobody_learns_which_customers_are_shared(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    code, text, _ = run(
        capsys,
        *START,
        *data(a),
        '--sum',
        'revenue',
        '-o',
        str(tmp_path / 'offer.kh'),
        '--state',
        str(tmp_path / 'a.state'),
    )
    assert code == 0 and 'turn that count into which ones' in text and 'Padding does not stop this' in text
    code, text, _ = run(
        capsys,
        'handshake',
        'answer',
        str(tmp_path / 'offer.kh'),
        *data(b),
        '--sum-column',
        'revenue',
        '-o',
        str(tmp_path / 'answer.kh'),
        '--state',
        str(tmp_path / 'b.state'),
    )
    assert code == 0 and 'any subset of them, a single one included' in text
    assert 'neither says which' not in text.lower()
    code, text, _ = run(
        capsys, 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(tmp_path / 'a.state')
    )
    assert code == 0 and 'controls' not in text


@pytest.mark.skipif(os.name == 'nt', reason='named pipes')
def test_a_named_pipe_for_a_state_is_refused_at_once(
    capsys: pytest.CaptureFixture[str], a: Path, b: Path, tmp_path: Path
) -> None:
    import multiprocessing

    start_and_answer(capsys, a, b, tmp_path)
    pipe = tmp_path / 'pipe.state'
    os.mkfifo(pipe)

    def attempt(queue: Any) -> None:
        queue.put(
            main(['--no-color', 'handshake', 'finish', str(tmp_path / 'answer.kh'), '--state', str(pipe)])
        )

    queue: Any = multiprocessing.get_context('fork').Queue()
    process = multiprocessing.get_context('fork').Process(target=attempt, args=(queue,))
    process.start()
    process.join(30)
    hung = process.is_alive()
    if hung:
        process.kill()
        process.join()
    assert not hung, 'finish waited on a named pipe'
    assert queue.get(timeout=5) == 1
    assert pipe.exists()
