"""Every YAML file Konstruct reads goes through one function, so every reader of YAML lists a
problem, and never raises, for any text PyYAML cannot read: inputs the fuzzer found, and the
other ways PyYAML's scanner and constructors fail."""

from __future__ import annotations

import codecs
import json
import logging
import sys
from pathlib import Path

import pytest
import yaml

from konstruct.analysis.diff import _yaml_facts, compare_yaml
from konstruct.core import yamlio
from konstruct.engine.build import build
from konstruct.engine.config import _read_target, load_config
from konstruct.inputs import ingestion
from konstruct.inputs.dbt import read_project
from konstruct.interfaces import hook
from konstruct.semantics import definitions, ossie

from .conftest import cpu_seconds

DIGITS = sys.get_int_max_str_digits() or sys.int_info.default_max_str_digits
# Aliases to aliases: 7 levels of 9 stand for 5.3 million values in a few hundred bytes.
ALIASES = ''.join(
    f'{level}: &{level} [' + ', '.join([f'*{chr(ord(level) - 1)}' if level > 'a' else 'x'] * 9) + ']\n'
    for level in 'abcdefg'
)
HOSTILE = {
    # The fuzzer's input: chr() of a code past a C int raises OverflowError in the scanner.
    'fuzzed escape': '"\\Uc6666666666666666666666666666666666666666666666666666664-****',
    'escape past a C int': 'name: "\\UFFFFFFFF"\n',
    # chr() of a code past Unicode raises ValueError.
    'escape past Unicode': 'name: "\\U00110000"\n',
    # A lone surrogate written as an escape, which the reader refuses when it is written as is.
    'escaped surrogate': 'name: "\\ud800"\n',
    # The constructors raise ValueError, KeyError, AttributeError and IndexError on these.
    'impossible date': 'name: x\napproved: 2026-13-01\n',
    'not a bool': 'name: x\ndefinition: !!bool maybe\n',
    'not a timestamp': 'name: !!timestamp foo\n',
    'empty int': 'name: !!int ""\n',
    'empty float': 'name: !!float ""\n',
    'not base64': 'name: !!binary a\n',
    # Integers whose decimal digits str() refuses, written in bases int() reads in linear time,
    # and a sexagesimal one, which PyYAML computes in quadratic time.
    'long hex': 'name: 0x' + 'f' * (DIGITS - 10) + '\n',
    'long binary': 'name: 0b' + '1' * (DIGITS + 1) + '\n',
    'long sexagesimal': 'name: 1' + ':59' * DIGITS + '\n',
    'long decimal': 'name: 1' + '0' * DIGITS + '\n',
    'nested too deeply': 'name: ' + '[' * 5000 + ']' * 5000 + '\n',
    'aliases without end': ALIASES + 'name: *g\n',
}
CASES = list(HOSTILE.values())
IDS = list(HOSTILE)
# Bytes that are not UTF-8, which ``read_text`` refuses with a UnicodeDecodeError.
NOT_UTF8 = b'name: caf\xe9\n'


def schema(models: int, columns: int) -> str:
    """A dbt schema file with no aliases: one test on every column."""
    lines = ['version: 2', 'models:']
    for m in range(models):
        lines += [f'  - name: model_{m}', '    columns:']
        for c in range(columns):
            lines += [f'      - name: column_{c}', '        data_tests: [not_null]']
    return '\n'.join(lines) + '\n'


@pytest.mark.parametrize('text', CASES, ids=IDS)
def test_load_raises_only_a_yaml_error(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        yamlio.load(text)


def test_load_reads_what_safe_load_reads() -> None:
    text = 'a: [1, 0x1f, 0b101, 1:30]\nb: &x {c: 2026-11-11, d: !!binary aGk=}\nd: *x\ne: "\\u00e9"\n'
    assert yamlio.load('') is None
    assert yamlio.load(text) == yaml.safe_load(text)
    assert yamlio.load(f'{ALIASES[: ALIASES.index("c:")]}z: *b\n')['z'][0] == ['x'] * 9
    assert yamlio.load('n: 1' + '0' * (DIGITS - 1)) == {'n': 10 ** (DIGITS - 1)}


def test_a_large_file_without_aliases_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The limit is on what aliases add: a file of many values written out is read whole."""
    monkeypatch.setattr(yamlio, 'MAX_VALUES', 1_000)
    text = schema(40, 30)
    assert len(yamlio.load(text)['models']) == 40
    facts = _yaml_facts(text)
    assert len(facts['tests']) == 40 * 30
    change = compare_yaml('schema.yml', text, schema(41, 30))
    assert change.tests_removed == [] and len(change.tests_added) == 30


def test_aliases_are_refused_for_what_they_add(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(yamlio, 'MAX_VALUES', 1_000)
    shared = 'shared: &s [' + ', '.join(['x'] * 99) + ']\n'
    # Ten copies of a list of 100 values add 1,000 values; eleven add more than the limit.
    assert len(yamlio.load(shared + ''.join(f'c{n}: *s\n' for n in range(10)))) == 11
    with pytest.raises(yaml.MarkedYAMLError) as raised:
        yamlio.load(shared + 'small: [1, 2]\n' + 'many: [' + ', '.join(['*s'] * 11) + ']\n')
    assert raised.value.problem == 'its aliases stand for more than 1,000 values'
    mark = raised.value.problem_mark
    assert mark is not None and (mark.line, mark.column) == (2, 7)


def test_a_problem_keeps_the_line_of_its_value() -> None:
    for text, line in [
        ('a: 1\nb: "\\U00110000"\n', 1),
        ('a: 1\nb: 2\nc: [x, !!bool maybe]\n', 2),
        ('a: 1\nb: "\\ud800"\nc: 3\n', 1),
    ]:
        with pytest.raises(yaml.MarkedYAMLError) as raised:
            yamlio.load(text)
        assert raised.value.problem_mark is not None and raised.value.problem_mark.line == line, text
    # PyYAML's reader gives a position, in bytes or characters, rather than a line.
    positions: list[tuple[str | bytes, int, int]] = [
        (b'a: 1\nb: 2\nc: caf\xe9\n', 2, 6),
        ('a: 1\nb: 2\nc: x\x07\n', 2, 4),
        (codecs.BOM_UTF8 + b'a: 1\r\nb: \x07\n', 1, 3),
        (codecs.BOM_UTF16_LE + 'a: 1\nb: \x07\n'.encode('utf-16-le'), 1, 3),
    ]
    for content, line, column in positions:
        with pytest.raises(yaml.MarkedYAMLError) as raised:
            yamlio.load(content)
        mark = raised.value.problem_mark
        assert mark is not None and (mark.line, mark.column) == (line, column), content
    errors = definitions.parse(
        'version: 1\nterms:\n  - name: X\n    approved: 2026-13-01\n    definition: d\n', 'definitions.yml'
    ).errors
    # Python 3.14 adds the value to the message: "month must be in 1..12, not 13".
    (error,) = errors
    assert error.startswith(
        'definitions.yml:4: not valid YAML: the value is not a valid timestamp: month must be in 1..12'
    )


def test_an_escaped_surrogate_pair_is_its_character(tmp_path: Path) -> None:
    """JSON writes a character past the Basic Multilingual Plane as an escaped surrogate pair;
    only a half left unpaired is refused."""
    text = 'a: &x "Orders \\ud83d\\udce6"\nb: *x\n"\\ud83d\\udce6": 1\n'
    assert yamlio.load(text) == {'a': 'Orders \N{PACKAGE}', 'b': 'Orders \N{PACKAGE}', '\N{PACKAGE}': 1}
    assert yamlio.load(json.dumps({'name': 'Orders \N{PACKAGE}'})) == {'name': 'Orders \N{PACKAGE}'}
    (tmp_path / 'schema.yml').write_text(text)
    assert hook._unreadable(tmp_path / 'schema.yml', []) == []
    for half in ('\\ud83d', '\\udce6', '\\udce6\\ud83d', '\\ud83d\\ud83d\\udce6'):
        with pytest.raises(yaml.MarkedYAMLError, match='a lone surrogate'):
            yamlio.load(f'a: "{half}"\n')


def test_read_passes_bytes_to_the_loader(tmp_path: Path) -> None:
    path = tmp_path / 'a.yml'
    path.write_bytes(NOT_UTF8)
    with pytest.raises(yaml.YAMLError):
        yamlio.read(path)
    path.write_bytes(codecs.BOM_UTF16_LE + 'name: café\n'.encode('utf-16-le'))
    assert yamlio.read(path) == {'name': 'café'}
    path.write_bytes(codecs.BOM_UTF8 + 'name: café\n'.encode())
    assert yamlio.read(path) == {'name': 'café'}
    with pytest.raises(OSError):
        yamlio.read(tmp_path / 'missing.yml')


@pytest.mark.parametrize('text', CASES, ids=IDS)
def test_definitions_and_ossie_list_a_problem(text: str) -> None:
    assert definitions.parse(text, 'definitions.yml').errors
    assert ossie.parse(text, 'model.ossie.yaml').errors


def test_definitions_and_ossie_files_that_are_not_utf8_list_a_problem(tmp_path: Path) -> None:
    (tmp_path / 'definitions.yml').write_bytes(NOT_UTF8)
    (tmp_path / 'model.ossie.yaml').write_bytes(NOT_UTF8)
    assert definitions.parse_file(tmp_path / 'definitions.yml', 'definitions.yml').errors
    assert ossie.parse_file(tmp_path / 'model.ossie.yaml', 'model.ossie.yaml').errors


def test_the_build_goes_on_past_definitions_it_cannot_read(tmp_path: Path) -> None:
    (tmp_path / 'definitions.yml').write_text('terms:\n  - name: X\n    definition: !!bool maybe\n')
    (tmp_path / 'model.ossie.yaml').write_bytes(NOT_UTF8)
    (tmp_path / 'x.sql').write_text('create table b as select a from t')
    warnings = build(load_config(tmp_path)).graph.warnings
    assert any(w.startswith('definitions: definitions.yml:3: not valid YAML: ') for w in warnings)
    assert any(w.startswith('ossie: model.ossie.yaml: not valid YAML: ') for w in warnings)


# Each file fails on the line of its secret, which PyYAML's message would quote under the place.
LEAKS = {
    'meltano.yml': 'plugins:\n  extractors:\n  - name: tap-x\n    config:\n      password: hunter2\n'
    '      env: SF_PASSWORD=hunter2: x\n',
    'a/meltano.yml': 'plugins:\n  extractors:\n  - api_key: konstruct-test-api-key-9f2c: x\n',
    'b/meltano.yml': 'plugins:\n  loaders:\n  - token: konstruct-test-token-7d1e: x\n',
    'c/meltano.yml': 'plugins:\n  loaders:\n  - url: postgres://u:secret@h/db: x\n',
    # A value its tag cannot make, which the problem would repeat, as int() does.
    'd/meltano.yml': 'plugins:\n  extractors:\n  - password: !!int hunter2\n',
    'definitions.yml': 'terms:\n  - name: X\n    definition: !!bool hunter2\n',
    # sqlglot's tokenizer quotes the text around an unclosed string, and its parser logs a
    # statement it reads as a command.
    'models/a.sql': "select 1 as a\nfrom t\nwhere password = 'hunter2\n",
    'models/b.sql': "create table x as select 1 where password='hunter2' + + * from\n",
    # A Terraform object key that is a string, which the HCL reader named.
    'main.tf': 'resource "fivetran_connector" "pg" {\n  config = { b = 1, "hunter2" }\n}\n',
}
SECRETS = (
    'hunter2',
    'konstruct-test-api-key-9f2c',
    'konstruct-test-token-7d1e',
    'u:secret',
)


def test_a_problem_does_not_quote_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Warnings are committed in REPORT.md and posted in pull request comments, and what is logged
    goes to stderr, which CI keeps in its logs, so a problem gives the file, the line and the column
    and never the text, which can hold a secret."""
    from konstruct.interfaces.cli import main

    for name, text in LEAKS.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    with caplog.at_level(logging.WARNING):
        assert main(['build', '-C', str(tmp_path), '--json']) == 0
    out, err = capsys.readouterr()
    warnings = json.loads(out)['warnings']
    assert len([w for w in warnings if 'meltano.yml' in w]) == 5, warnings
    assert 'meltano: c/meltano.yml: cannot read YAML: mapping values are not allowed here\n' in '\n'.join(
        warnings
    )
    assert any(
        w.startswith('definitions: definitions.yml:3: not valid YAML: the value is not') for w in warnings
    )
    assert (
        'sql models/a.sql: could not parse the SQL at line 3, column 18 (dialect not set): could not tokenise '
        "it, as the ' there is never closed"
    ) in warnings
    assert any(w.startswith('terraform: main.tf:2: cannot read Terraform: ') for w in warnings), warnings
    report = (tmp_path / 'konstruct-out' / 'REPORT.md').read_text()
    graph = (tmp_path / 'konstruct-out' / 'graph.json').read_text()
    shown = {'warnings': '\n'.join(warnings), '--json': out, 'stderr': err + caplog.text, 'REPORT.md': report}
    for secret in SECRETS:
        for where, text in shown.items():
            assert secret not in text, (secret, where)
    # graph.json holds each model's SQL, so only its warnings are checked.
    for warning in json.loads(graph)['warnings']:
        assert not any(secret in warning for secret in SECRETS), warning


@pytest.mark.parametrize('text', CASES, ids=IDS)
@pytest.mark.parametrize(
    ('kind', 'path'),
    [
        ('dlt_schema', 'schemas/shop.schema.yaml'),
        ('meltano', 'meltano.yml'),
        ('airbyte_octavia', 'octavia/connections/app/configuration.yaml'),
        ('estuary', 'flow.yaml'),
        ('sling', 'replication.yaml'),
        ('lakeflow', 'databricks.yml'),
    ],
)
def test_ingestion_lists_a_problem(kind: str, path: str, text: str) -> None:
    reading = ingestion.read_files(kind, [(path, text)])
    assert reading.feeds == [] and [p for p in reading.problems if 'cannot read YAML' in p]


@pytest.mark.parametrize('content', [*(t.encode() for t in CASES), NOT_UTF8], ids=[*IDS, 'not UTF-8'])
def test_dbt_projects_profiles_and_diffs_read_nothing(tmp_path: Path, content: bytes) -> None:
    (tmp_path / 'dbt_project.yml').write_bytes(content)
    assert read_project(tmp_path) is None
    assert _read_target(tmp_path / 'dbt_project.yml', 'name', expand=False) is None
    if content != NOT_UTF8:
        with pytest.raises(yaml.YAMLError):
            _yaml_facts(content.decode())
        change = compare_yaml('schema.yml', 'models:\n  - name: m\n    data_tests: [t]\n', content.decode())
        assert not change.changed and change.note is not None


@pytest.mark.parametrize('content', [*(t.encode() for t in CASES), NOT_UTF8], ids=[*IDS, 'not UTF-8'])
def test_the_hook_says_the_file_is_not_valid_yaml(tmp_path: Path, content: bytes) -> None:
    (tmp_path / 'dbt_project.yml').write_bytes(content)
    (tmp_path / 'models').mkdir()
    assert hook.is_data_file(tmp_path / 'models' / 'schema.yml', tmp_path)
    (problem,) = hook._unreadable(tmp_path / 'dbt_project.yml', [])
    assert problem.startswith('dbt_project.yml is not valid YAML: ')


# load_all: a stream of documents, read as load reads one


@pytest.mark.parametrize('depth', [yamlio.LOAD_ALL_DEPTH + 1, 1_000, 50_000])
def test_deep_nesting_is_refused_not_composed(depth: int) -> None:
    text = 'a: ' + '[' * depth + ']' * depth + '\n'
    with pytest.raises(yaml.YAMLError, match='nested too deeply'):
        yamlio.load_all(text)


def test_nesting_to_the_limit_is_read() -> None:
    depth = yamlio.LOAD_ALL_DEPTH - 1
    [value] = yamlio.load_all('[' * depth + ']' * depth)
    assert isinstance(value, list)


def test_a_value_pyyaml_cannot_construct_is_a_yaml_error_with_its_place() -> None:
    with pytest.raises(yaml.YAMLError, match=r'2026-13-01|month') as caught:
        yamlio.load_all('name: x\n---\nname: x\napproved: 2026-13-01\n')
    mark = getattr(caught.value, 'problem_mark', None)
    assert mark is not None
    assert mark.line >= 2


def test_aliases_that_stand_for_millions_of_values_are_refused() -> None:
    with pytest.raises(yaml.YAMLError, match='aliases'):
        yamlio.load_all(f'name: x\n---\n{ALIASES}')


def test_a_few_aliases_are_read_and_empty_documents_left_out() -> None:
    text = 'a: &x [1, 2]\nb: *x\n---\n---\nc: 3\n'
    assert yamlio.load_all(text) == [{'a': [1, 2], 'b': [1, 2]}, {'c': 3}]


def test_a_character_past_the_basic_plane_is_read_written_or_escaped() -> None:
    assert yamlio.load_all('a: "\U0001f600"\nb: "\\ud83d\\ude00"\n') == [
        {'a': '\U0001f600', 'b': '\U0001f600'}
    ]


def test_a_lone_surrogate_and_a_huge_sexagesimal_are_refused_at_once() -> None:
    with pytest.raises(yaml.YAMLError, match='surrogate'):
        yamlio.load_all('a: "\\ud800"\n')
    started = cpu_seconds()
    with pytest.raises(yaml.YAMLError, match='digits'):
        yamlio.load_all('a: 1' + ':59' * 20_000 + '\n')
    assert cpu_seconds() - started < 2


def test_the_aliases_of_each_document_are_counted_on_their_own() -> None:
    ok = 'a: &x [1, 2]\nb: *x\n'
    assert yamlio.load_all(f'{ok}---\n{ok}---\nc: 1\n')[-1] == {'c': 1}
    with pytest.raises(yaml.YAMLError, match='aliases'):
        yamlio.load_all(f'c: 1\n---\n{ALIASES}---\nc: 2\n')


def _bomb_stream(copies: int) -> str:
    """A six level alias bomb of 268 bytes that stands for about 531,000 values, ``copies`` times."""
    levels = ''.join(
        f'{level}: &{level} [' + ', '.join([f'*{chr(ord(level) - 1)}' if level > 'a' else 'x'] * 9) + ']\n'
        for level in 'abcdef'
    )
    return '---\n'.join([levels] * copies)


def test_the_alias_budget_is_one_for_the_whole_stream() -> None:
    # One copy is under a million values; ten are five million, which the stream must not expand.
    assert len(yamlio.load_all(_bomb_stream(1))) == 1
    started = cpu_seconds()
    with pytest.raises(yaml.YAMLError, match='aliases'):
        yamlio.load_all(_bomb_stream(10))
    assert cpu_seconds() - started < 2
    # Documents with a few aliases each are as many as a stream likes.
    small = 'a: &x [1, 2]\nb: *x\n'
    assert len(yamlio.load_all('---\n'.join([small] * 500))) == 500


def _alias_chain(links: int, depth: int) -> str:
    """A list ``depth`` deep, anchored, and ``links`` anchored lists that each hold the one before:
    every line is shallow, and the last stands for ``depth + links`` levels."""
    lines = [f'z0: &a0 {"[" * depth}{"]" * depth}']
    lines += [f'z{i}: &a{i} [*a{i - 1}]' for i in range(1, links + 1)]
    return '\n'.join(lines) + '\n'


def test_nesting_through_aliases_counts_toward_the_depth_limit() -> None:
    with pytest.raises(yaml.YAMLError, match='nested too deeply'):
        yamlio.load_all(_alias_chain(900, 90))
    with pytest.raises(yaml.YAMLError, match='nested too deeply'):
        yamlio.load_all(_alias_chain(20, 90))
    assert yamlio.load_all(_alias_chain(5, 20))
    # An anchor that holds itself is nesting without end.
    with pytest.raises(yaml.YAMLError, match=r'nested too deeply|aliases'):
        yamlio.load_all('a: &a [*a]\n')
