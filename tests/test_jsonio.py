"""JSON as Konstruct reads and writes it, through the core: ``jsonio.dumps``, ``loads`` and
``read_jsonl``, the files put on disk whole, and graph.json as the native graph writer writes it.
The text is the one orjson wrote, which the golden files and the compatibility corpus hold: the
outputs orjson gave for a fixed corpus are recorded in ``tests/fixtures/jsonio/orjson.json`` and
compared here, alongside Python's own ``json``."""

from __future__ import annotations

import collections
import dataclasses
import datetime
import enum
import errno
import hashlib
import json
import math
import os
import random
import struct
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from konstruct.core import jsonio
from konstruct.core.graph import Graph, Node

FIXTURE = Path(__file__).parent / 'fixtures' / 'jsonio' / 'orjson.json'
NASTY = [
    '',
    'a',
    'é',
    chr(0x2028),
    '\U0001f600',
    '"',
    '\\',
    '\n\t\r\x08\x0c',
    '\x00\x01\x1f\x7f',
    '/',
    'a' * 40,
]


def graph_with(attrs: dict[str, Any], meta: dict[str, Any] | None = None) -> Graph:
    graph = Graph()
    graph.add_node(Node('t.a', 'table', 'a', attrs=attrs, description='é"\\\n'))
    graph.meta = meta or {}
    return graph


def written(graph: Graph, tmp_path: Path) -> bytes:
    graph.write(tmp_path / 'graph.json')
    return (tmp_path / 'graph.json').read_bytes()


def dumped(graph: Graph) -> bytes:
    return (jsonio.dumps(graph.to_dict(), indent=True) + '\n').encode()


@settings(max_examples=300, deadline=None)
@given(
    value=st.recursive(
        st.one_of(
            st.none(),
            st.booleans(),
            st.integers(-(2**63), 2**64 - 1),
            st.floats(),
            st.text(alphabet=st.characters(codec='utf-8')),
        ),
        lambda inner: st.one_of(
            st.lists(inner, max_size=4),
            st.tuples(inner, inner),
            st.dictionaries(
                st.one_of(st.text(), st.integers(-(2**63), 2**63 - 1), st.booleans()), inner, max_size=4
            ),
        ),
        max_leaves=20,
    )
)
def test_a_graph_is_written_as_dumps_writes_its_dict(
    value: Any, tmp_path_factory: pytest.TempPathFactory
) -> None:
    graph = graph_with({'v': value}, {'m': value})
    graph.warnings = [str(value)[:20]]
    assert written(graph, tmp_path_factory.mktemp('g')) == dumped(graph)


def test_floats_are_the_shortest_digits_that_read_back_with_ties_to_even(tmp_path: Path) -> None:
    rng = random.Random(7)
    values = [2.0**50 + 0.25, 2.0**52 + 0.5, 5e-324, 1.7976931348623157e308, 9007199254740993.0, 0.3, 2.5e-5]
    values += [1e-5, 9e-6, 1e15, 1e16, 1.2345e16, -0.0, 100.0, float('nan'), float('inf')]
    values += [struct.unpack('<d', rng.getrandbits(64).to_bytes(8, 'little'))[0] for _ in range(20000)]
    values += [rng.randrange(1, 2**53) / 2 ** rng.randrange(0, 60) for _ in range(20000)]
    values += [rng.randrange(2**50, 2**54) + rng.choice([0.25, 0.5, 0.75, 0.0]) for _ in range(5000)]
    graph = graph_with({'floats': values})
    assert written(graph, tmp_path) == dumped(graph)


def test_strings_and_integers_are_written_as_dumps_writes_them(tmp_path: Path) -> None:
    rng = random.Random(3)
    strings = [''.join(rng.choice(NASTY) for _ in range(rng.randrange(6))) for _ in range(3000)]
    ints = [
        0,
        -1,
        9,
        10,
        2**63 - 1,
        -(2**63),
        2**64 - 1,
        *(rng.randrange(-(10**12), 10**12) for _ in range(2000)),
    ]
    graph = graph_with({'s': strings, 'i': ints, 'k': dict.fromkeys(strings[:200], 1)})
    assert written(graph, tmp_path) == dumped(graph)


def test_what_json_has_no_form_for_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match='not JSON serializable'):
        written(graph_with({'v': {1, 2}}), tmp_path)
    with pytest.raises(TypeError, match='64-bit'):
        written(graph_with({'v': 2**64}), tmp_path)
    with pytest.raises(TypeError):
        written(graph_with({'v': '\ud800'}), tmp_path)


def test_io_errors_carry_the_path_and_errno(tmp_path: Path) -> None:
    missing = tmp_path / 'nothing' / 'graph.json'
    with pytest.raises(OSError) as caught:
        Graph.read(missing)
    assert isinstance(caught.value, FileNotFoundError)
    assert caught.value.errno == errno.ENOENT and caught.value.filename == str(missing)
    blocker = tmp_path / 'file'
    blocker.write_text('x')
    with pytest.raises(OSError) as caught:
        jsonio.write_text(blocker / 'inside.json', 'x')
    assert caught.value.filename is not None and caught.value.errno is not None
    with pytest.raises(OSError) as caught:
        jsonio.real_directory(blocker, 'sub')
    assert caught.value.filename is not None


def test_text_with_a_lone_surrogate_raises_the_error_python_raises(tmp_path: Path) -> None:
    with pytest.raises(UnicodeEncodeError) as caught:
        jsonio.write_text(tmp_path / 'a', 'a\ud800')
    assert caught.value.start == 1 and caught.value.encoding == 'utf-8'


def test_files_are_written_whole_or_not_at_all(tmp_path: Path) -> None:
    path = tmp_path / 'out' / 'graph.json'
    jsonio.write_text(path, '{"a": 1}')
    assert path.read_text() == '{"a": 1}'
    umask = os.umask(0)
    os.umask(umask)
    assert path.stat().st_mode & 0o777 == 0o666 & ~umask
    blocked = tmp_path / 'out' / 'directory'
    blocked.mkdir()
    (blocked / 'kept').write_text('x')
    with pytest.raises(OSError):
        jsonio.write_text(blocked, 'text')
    assert sorted(p.name for p in path.parent.iterdir()) == ['directory', 'graph.json']


def test_a_rewritten_file_keeps_its_mode_and_a_link_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / 'REPORT.md'
    path.write_text('old')
    path.chmod(0o600)
    jsonio.write_text(path, 'new')
    assert path.read_text() == 'new' and path.stat().st_mode & 0o777 == 0o600
    target = tmp_path / 'outside.md'
    target.write_text('theirs')
    target.chmod(0o640)
    link = tmp_path / 'linked.md'
    link.symlink_to(target)
    umask = os.umask(0)
    os.umask(umask)
    jsonio.write_text(link, 'ours')
    assert not link.is_symlink() and link.stat().st_mode & 0o777 == 0o666 & ~umask
    assert target.read_text() == 'theirs'


def test_text_is_written_as_it_is_with_no_line_ending_changes(tmp_path: Path) -> None:
    jsonio.write_text(tmp_path / 'a.txt', 'one\r\ntwo\né')
    assert (tmp_path / 'a.txt').read_bytes() == b'one\r\ntwo\n\xc3\xa9'


def test_a_file_in_the_current_directory_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    jsonio.write_text(Path('plain.json'), '{}')
    assert (tmp_path / 'plain.json').read_text() == '{}'


def test_a_link_in_the_way_of_a_directory_is_removed(tmp_path: Path) -> None:
    outside = tmp_path / 'outside'
    outside.mkdir()
    (tmp_path / 'out').symlink_to(outside)
    made = jsonio.real_directory(tmp_path, 'out', 'sub')
    assert made == tmp_path / 'out' / 'sub' and made.is_dir()
    assert not (tmp_path / 'out').is_symlink() and list(outside.iterdir()) == []
    assert jsonio.real_directory(tmp_path, 'out', 'sub') == made


class Colour(enum.Enum):
    RED = 'red'


@dataclass
class Point:
    x: int
    _hidden: int = 1


def test_values_beyond_json_are_written_as_dumps_writes_them(tmp_path: Path) -> None:
    zone = datetime.timezone(datetime.timedelta(hours=5, minutes=30, seconds=15))
    leaves = [
        datetime.date(2026, 1, 2),
        datetime.datetime(2026, 1, 2, 3, 4, 5),
        datetime.datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=zone),
        datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC),
        datetime.time(1, 2, 3, 4),
        datetime.time(0, 0, 0, 10000),
        uuid.UUID(int=5),
        Colour.RED,
        Point(1),
    ]
    keys = {datetime.date(2026, 1, 2): 1, Colour.RED: 2, uuid.UUID(int=7): 3, 4: 4, None: 5}
    graph = graph_with({'leaves': leaves, 'keys': keys})
    assert written(graph, tmp_path) == dumped(graph)


def test_numeric_node_ids_are_sorted_and_written(tmp_path: Path) -> None:
    graph = Graph.from_dict(
        {'nodes': [{'id': 2, 'kind': 'model', 'name': 'b'}, {'id': 1, 'kind': 'model', 'name': 'a'}]}
    )
    text = written(graph, tmp_path).decode()
    assert text.index('"id": 1') < text.index('"id": 2')
    assert [n['id'] for n in graph.to_dict()['nodes']] == [1, 2]


class Shade(enum.IntEnum):
    DARK = 3


class Mode(enum.StrEnum):
    FAST = 'fast'


class Couple(enum.Enum):
    BOTH = (1, 2)


class Text(str):
    pass


class Count(int):
    pass


class Items(list[Any]):
    pass


class Table(dict[Any, Any]):
    pass


class Ratio(float):
    pass


class Pair(tuple[Any, ...]):
    pass


class Moment(datetime.datetime):
    pass


@dataclass(slots=True)
class Slotted:
    x: int
    _y: int = 2


@dataclass
class Box:
    v: object


class Derived(Point):
    pass


def nested(depth: int, make: Callable[[Any], Any], leaf: Any = 1) -> Any:
    value = leaf
    for _ in range(depth):
        value = make(value)
    return value


def random_text(rng: random.Random) -> str:
    """A string of the characters that need escapes, and of any code point but a surrogate."""
    parts = []
    for _ in range(rng.randrange(5)):
        if rng.random() < 0.6:
            parts.append(rng.choice(NASTY))
        else:
            code = rng.choice(
                [rng.randrange(0x20, 0x80), rng.randrange(0x80, 0xD800), rng.randrange(0xE000, 0x110000)]
            )
            parts.append(chr(code))
    return ''.join(parts)


def random_float(rng: random.Random) -> float:
    special = [0.0, -0.0, 0.1, 0.3, 1e16, 1e-7, 2.5e-5, 5e-324, 1.7976931348623157e308, 2.0**53 + 2]
    roll = rng.random()
    if roll < 0.3:
        return rng.choice(special)
    if roll < 0.6:
        bits: float = struct.unpack('<d', rng.getrandbits(64).to_bytes(8, 'little'))[0]
        return bits
    return math.ldexp(rng.randrange(1, 2**53), -rng.randrange(0, 60))


def random_value(rng: random.Random, depth: int = 0, keys: bool = True, finite: bool = False) -> Any:
    """A value of JSON's own types, with the keys orjson wrote with OPT_NON_STR_KEYS when ``keys``
    and no NaN or infinity when ``finite``."""
    kind = rng.randrange(8 if depth < 4 else 5)
    if kind == 0:
        return rng.choice([None, True, False])
    if kind == 1:
        extreme = [0, -1, 9, 10, 2**63 - 1, -(2**63), 2**64 - 1, 2**53 + 1]
        return rng.choice([rng.choice(extreme), rng.randrange(-(10**12), 10**12)])
    if kind == 2:
        value = random_float(rng)
        if finite:
            # Random bits can be a NaN or an infinity, which JSON has no form for.
            return value if math.isfinite(value) else 0.5
        return value if rng.random() < 0.95 else rng.choice([math.nan, math.inf, -math.inf])
    if kind in (3, 4):
        return random_text(rng)
    if kind == 5:
        return [random_value(rng, depth + 1, keys, finite) for _ in range(rng.randrange(4))]
    if kind == 6 and keys:
        return tuple(random_value(rng, depth + 1, keys, finite) for _ in range(rng.randrange(3)))
    members: dict[Any, Any] = {}
    for _ in range(rng.randrange(4)):
        key: Any = random_text(rng)
        if keys and rng.random() < 0.3:
            key = rng.choice([rng.randrange(-(2**63), 2**63), True, False, None, random_float(rng)])
        members[key] = random_value(rng, depth + 1, keys, finite)
    return members


def dumps_corpus() -> list[Any]:
    """The values whose text orjson gave is recorded: JSON's own types at random, every type orjson
    wrote beyond them, the keys it accepted and refused, its limits, and what it refused."""
    rng = random.Random(11)
    point = Point(1)
    point.extra = 5  # type: ignore[attr-defined]
    zone = datetime.timezone(datetime.timedelta(hours=5, minutes=30, seconds=15))
    values: list[Any] = [random_value(rng) for _ in range(400)]
    values += [
        Ratio(1.5),
        Pair((1, 2)),
        Text('text'),
        Count(5),
        Items([1, 'a']),
        Table(b=1, a=2),
        Moment(2020, 1, 1),
        Colour.RED,
        Shade.DARK,
        Mode.FAST,
        Couple.BOTH,
        point,
        Slotted(1),
        Derived(1),
        collections.OrderedDict(b=1, a=2),
        collections.defaultdict(int, b=2, a=1),
        {1.5: 1, -0.0: 2, math.nan: 3, math.inf: 4, -math.inf: 5},
        {(1, 2): 1},
        {b'x': 1},
        {Ratio(1.0): 1},
        {Count(3): 1, Text('k'): 2, Shade.DARK: 3, Mode.FAST: 4},
        {Colour.RED: 1},
        {Couple.BOTH: 1},
        {datetime.time(1, 2): 1, datetime.date(2026, 1, 2): 2, datetime.datetime(2026, 1, 2, 3, 4): 3},
        {uuid.UUID(int=7): 1},
        {2**64: 1},
        {-(2**63) - 1: 1},
        {'b': 1, 'a': 2, 1: 3, None: 4, False: 5},
        datetime.datetime(2020, 1, 2, 3, 4, 5, 10000),
        datetime.datetime(1, 1, 1),
        datetime.datetime(2020, 1, 2, 3, 4, 5, 6, tzinfo=zone),
        datetime.datetime(2020, 1, 2, tzinfo=datetime.UTC),
        datetime.time(1, 2, 3, 10000),
        datetime.time(1, 2, tzinfo=datetime.UTC),
        datetime.date(5, 1, 1),
        uuid.UUID(int=1),
        uuid.UUID('12345678-1234-5678-1234-567812345678'),
        {1, 2},
        frozenset(),
        b'bytes',
        bytearray(b'x'),
        2**64,
        -(2**63) - 1,
        '\ud800',
        {'\udfff': 1},
        [],
        {},
        (),
        nested(10, lambda v: [v, {'a': v}]),
    ]
    for depth in (253, 254, 255):
        values += [nested(depth, lambda v: [v]), nested(depth, lambda v: {'k': v}), nested(depth, Box)]
        values += [nested(depth, lambda v: [v], []), nested(depth - 1, lambda v: [v], {1})]
        values.append(nested(depth - 2, lambda v: [v], Couple.BOTH))
    for _ in range(150):
        seconds = rng.randrange(-86399, 86400)
        micro = rng.choice([0, rng.randrange(1_000_000)])
        offset = datetime.timedelta(seconds=seconds, microseconds=micro if abs(seconds) < 86399 else 0)
        tz = datetime.timezone(offset)
        values.append(datetime.datetime(2020, 5, 6, 7, 8, 9, rng.choice([0, 123456, 10000, 99]), tzinfo=tz))
        values.append(
            datetime.time(rng.randrange(24), rng.randrange(60), rng.randrange(60), rng.randrange(10**6))
        )
    return values


# Each value is written compact and indented, sorted and not, with no default; and with
# ``default=str`` compact and unsorted, and indented and sorted.
VARIANTS = [
    (False, False, None),
    (True, False, None),
    (False, True, None),
    (True, True, None),
    (False, False, str),
    (True, True, str),
]


def as_recorded(text: str) -> str:
    """``text`` as the recording holds it: whole, or by its digest when it is long (the deepest
    values written indented), so that the recording stays small."""
    if len(text) <= 300:
        return text
    return 'sha256:' + hashlib.sha256(text.encode()).hexdigest()


def dumped_outcome(value: Any, indent: bool, sort_keys: bool, default: Callable[[Any], Any] | None) -> str:
    try:
        return as_recorded(jsonio.dumps(value, indent=indent, sort_keys=sort_keys, default=default))
    except TypeError as error:
        return f'TypeError: {error}'


def loads_corpus() -> list[str | bytes]:
    """Texts as Python's ``json`` writes them, the same texts with a few bytes changed, inserted or
    removed, and the edge cases of numbers, strings, depth and encoding."""
    rng = random.Random(9)
    alphabet = '{}[]:,"\\ \t\n\r0123456789-+.eEtruefalsnulé \x00\x1fabu'
    texts: list[str | bytes] = []
    for _ in range(1500):
        text = json.dumps(
            random_value(rng, keys=False, finite=True),
            ensure_ascii=rng.choice([True, False]),
            indent=rng.choice([None, 0, 2, '\t']),
        )
        texts.append(text)
        changed = bytearray(text.encode())
        for _ in range(rng.randrange(1, 3)):
            if changed:
                at = rng.randrange(len(changed))
                operation = rng.randrange(3)
                if operation == 0:
                    changed[at] = rng.randrange(256)
                elif operation == 1:
                    del changed[at]
                else:
                    changed[at:at] = rng.choice(alphabet).encode()
        texts.append(bytes(changed))
    texts += [
        '',
        ' ',
        '\ufeff1',
        'NaN',
        'Infinity',
        '1e400',
        '-1e400',
        '1e-400',
        '1' * 400,
        '-' + '9' * 30,
        '[' * 1024 + ']' * 1024,
        '[' * 1025 + ']' * 1025,
        '{"a":' * 1024 + '1' + '}' * 1024,
        '{"a":1,"a":2,"b":3}',
        '"\\ud800"',
        '"\\ud800\\udc00"',
        '"\\udc00\\ud800"',
        b'"\xed\xa0\x80"',
        b'"\xc0\x80"',
        b'"\xf4\x90\x80\x80"',
        b'\xff',
        '0',
        '-0',
        '-0.0',
        '01',
        '1.',
        '.1',
        '1e5',
        '1E+5',
        '1e-5',
        '[1,]',
        '{"a":1,}',
        '"\\u00"',
        '"\\x41"',
        '"\t"',
        'true false',
        '\x0c1',
        ' \t\r\n[ 1 , 2 ] \n',
        '"\u2028\u2029"',
        '{"\\u00e9": "\\/"}',
    ]
    return texts


def loaded_outcome(text: str | bytes) -> str | None:
    try:
        value = jsonio.loads(text)
    except json.JSONDecodeError:
        return None
    # ascii, not repr: which characters repr prints as themselves follows the Unicode tables of the
    # running Python. Python 3.11 counts each level of a nested list against the recursion limit,
    # and the corpus nests as deep as loads accepts.
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 10_000))
    try:
        return ascii(value)
    finally:
        sys.setrecursionlimit(limit)


@pytest.fixture(scope='module')
def recorded() -> dict[str, list[Any]]:
    recording: dict[str, list[Any]] = json.loads(FIXTURE.read_text(encoding='utf-8'))
    return recording


def test_dumps_gives_the_text_orjson_gave(recorded: dict[str, list[Any]]) -> None:
    outcomes = [dumped_outcome(value, *variant) for value in dumps_corpus() for variant in VARIANTS]
    assert len(outcomes) == len(recorded['dumps'])
    differences = [
        (n, mine, theirs)
        for n, (mine, theirs) in enumerate(zip(outcomes, recorded['dumps'], strict=True))
        if mine != theirs
    ]
    assert differences == []


def test_loads_reads_what_orjson_read(recorded: dict[str, list[Any]]) -> None:
    outcomes = [loaded_outcome(text) for text in loads_corpus()]
    assert len(outcomes) == len(recorded['loads'])
    differences = [
        (n, mine, theirs)
        for n, (mine, theirs) in enumerate(zip(outcomes, recorded['loads'], strict=True))
        if mine != theirs
    ]
    assert differences == []


def as_json(value: Any) -> Any:
    """``value`` as JSON reads it back: tuples become lists."""
    if isinstance(value, (list, tuple)):
        return [as_json(item) for item in value]
    if isinstance(value, dict):
        return {key: as_json(item) for key, item in value.items()}
    return value


def has_float(value: Any) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, (list, tuple)):
        return any(has_float(item) for item in value)
    if isinstance(value, dict):
        return any(has_float(item) for item in value.values())
    return False


def test_python_json_reads_what_dumps_writes_and_dumps_reads_what_it_writes() -> None:
    rng = random.Random(5)
    for _ in range(3000):
        value = random_value(rng, keys=False, finite=True)
        expected = as_json(value)
        for indent in (False, True):
            for sort_keys in (False, True):
                text = jsonio.dumps(value, indent=indent, sort_keys=sort_keys)
                assert json.loads(text) == expected
                if not has_float(value):
                    # Python writes floats by repr, 1e+16 where orjson wrote 1e16; all else is
                    # the same text.
                    theirs = json.dumps(
                        value,
                        ensure_ascii=False,
                        indent=2 if indent else None,
                        separators=(',', ': ') if indent else (',', ':'),
                        sort_keys=sort_keys,
                    )
                    assert text == theirs
        for ensure_ascii in (False, True):
            text = json.dumps(value, ensure_ascii=ensure_ascii, indent=rng.choice([None, 2]))
            assert jsonio.loads(text) == expected
            assert jsonio.loads(text.encode()) == expected


def test_every_kind_of_input_is_read_and_text_python_cannot_encode_is_refused() -> None:
    text = '{"a": [1, 2.5, "é"]}'
    expected = {'a': [1, 2.5, 'é']}
    for given_input in (text, text.encode(), bytearray(text.encode()), memoryview(text.encode())):
        assert jsonio.loads(given_input) == expected
    with pytest.raises(json.JSONDecodeError, match='surrogates'):
        jsonio.loads('"\ud800"')
    with pytest.raises(json.JSONDecodeError):
        jsonio.loads(b'"\xed\xa0\x80"')
    with pytest.raises(json.JSONDecodeError, match='Input must be'):
        jsonio.loads(1)  # type: ignore[arg-type]


def test_an_error_says_where_it_is() -> None:
    with pytest.raises(json.JSONDecodeError) as caught:
        jsonio.loads('{"a": 1,\n "b" 2}')
    assert (caught.value.pos, caught.value.lineno, caught.value.colno) == (14, 2, 6)
    assert isinstance(caught.value, ValueError)


def test_nesting_is_bounded_and_deep_nesting_needs_no_large_stack() -> None:
    results: list[object] = []

    def work() -> None:
        results.append(jsonio.loads('[' * 1024 + ']' * 1024))
        try:
            jsonio.loads('[' * 1025 + ']' * 1025)
        except json.JSONDecodeError as error:
            results.append(error)
        results.append(jsonio.dumps(nested(254, lambda v: [v])))
        try:
            jsonio.dumps(nested(255, lambda v: [v]))
        except TypeError as error:
            results.append(error)
        results.append(jsonio.dumps(nested(250, Box), indent=True))

    previous = threading.stack_size(256 * 1024)
    try:
        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
    finally:
        threading.stack_size(previous)
    assert len(results) == 5
    assert isinstance(results[1], json.JSONDecodeError)
    assert results[2] == '[' * 254 + '1' + ']' * 254
    assert isinstance(results[3], TypeError) and 'Recursion limit' in str(results[3])
    assert isinstance(results[4], str) and results[4].count('"v"') == 250


def test_default_is_called_for_what_json_has_no_form_for() -> None:
    calls: list[object] = []

    def default(value: object) -> object:
        calls.append(value)
        return sorted(value) if isinstance(value, set) else str(value)

    assert jsonio.dumps({'a': {3, 1}, 'b': Path('x')}, default=default) == '{"a":[1,3],"b":"x"}'
    assert len(calls) == 2
    with pytest.raises(TypeError, match='default serializer exceeds recursion limit'):
        jsonio.dumps(object(), default=lambda value: [value] if False else object())

    def fails(value: object) -> object:
        raise ValueError('no')

    with pytest.raises(TypeError, match='Type is not JSON serializable: set') as caught:
        jsonio.dumps({1}, default=fails)
    assert isinstance(caught.value.__cause__, ValueError)


def test_dataclasses_are_written_by_their_fields() -> None:
    assert dataclasses.is_dataclass(Point)
    assert jsonio.dumps(Point(1)) == '{"x":1}'
    assert jsonio.dumps(Slotted(1), sort_keys=True) == '{"x":1}'


def test_json_lines_are_read_one_value_to_a_line(tmp_path: Path) -> None:
    path = tmp_path / 'rows.jsonl'
    path.write_bytes(b'{"a": 1}\r\n\n  \n[2, "\xe2\x80\xa8"]\n3')
    assert jsonio.read_jsonl(path) == [{'a': 1}, [2, '\u2028'], 3]
    path.write_bytes(b'{"a": 1}\n{"b" 2}\n')
    with pytest.raises(json.JSONDecodeError) as caught:
        jsonio.read_jsonl(path)
    assert caught.value.pos == 14 and caught.value.lineno == 2
    with pytest.raises(FileNotFoundError) as missing:
        jsonio.read_jsonl(tmp_path / 'none.jsonl')
    assert missing.value.errno == errno.ENOENT
