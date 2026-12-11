"""The HCL reader of the core: a corpus recorded from the Python reader it replaced, and the
records and limits of the module that names it.

``tests/golden/hcl_corpus.json`` holds Terraform texts (the ones the ingestion tests read,
hand-written edge cases such as heredocs, escapes, interpolation, operators, ``for`` expressions,
``jsonencode``, comments, unicode and malformed or truncated files, and generated mutations of
them) with what ``konstruct/inputs/hcl.py`` gave for each at 6aa3f44 (``git show
6aa3f44:konstruct/inputs/hcl.py``): the blocks, or the problem and its line. The core must give the
same, line numbers and messages included."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import pickle
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from konstruct.inputs import hcl

CORPUS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / 'golden' / 'hcl_corpus.json').read_text(encoding='utf-8')
)


def shape(value: Any) -> Any:
    """A value as the corpus records it, with each type tagged, so that 1, 1.0 and True differ."""
    if value is None:
        return ['n']
    if isinstance(value, bool):
        return ['b', value]
    if isinstance(value, int):
        return ['i', str(value)]
    if isinstance(value, float):
        return ['f', repr(value)]
    if isinstance(value, str):
        return ['s', value]
    if isinstance(value, list):
        return ['l', [shape(item) for item in value]]
    if isinstance(value, dict):
        return ['d', [[key, shape(item)] for key, item in value.items()]]
    if isinstance(value, hcl.Ref):
        return ['r', value.text]
    assert isinstance(value, hcl.Block)
    return [
        'B',
        value.type,
        list(value.labels),
        value.line,
        shape(value.arguments),
        [shape(inner) for inner in value.blocks],
    ]


def read(text: str) -> list[Any]:
    try:
        return ['ok', [shape(block) for block in hcl.parse(text)]]
    except hcl.HclError as error:
        return ['hcl', str(error), error.line]
    except RecursionError:
        return ['other', 'RecursionError', '']
    except ValueError as error:
        return ['other', 'ValueError', str(error)]


@pytest.mark.parametrize('case', CORPUS, ids=[f'{i}-{c["origin"]}' for i, c in enumerate(CORPUS)])
def test_the_core_reads_as_the_python_reader_did(case: dict[str, Any]) -> None:
    assert read(case['text']) == case['expected']


def test_the_corpus_has_each_kind_of_outcome() -> None:
    kinds = {case['expected'][0] for case in CORPUS}
    assert kinds == {'ok', 'hcl', 'other'}
    assert len(CORPUS) > 800


def test_a_text_that_nests_too_deeply_is_a_recursion_error() -> None:
    for text in (
        'x { y = ' + '[' * 5_000 + ']' * 5_000 + ' }',
        'x ' + '{ y ' * 5_000,
        'x { a = ' + '"${ ' * 5_000,
        'x { a = ' + 'jsonencode(' * 5_000,
    ):
        with pytest.raises(RecursionError):
            hcl.parse(text)


def test_nesting_to_a_few_hundred_levels_is_read() -> None:
    (block,) = hcl.parse('x { a = ' + '[' * 300 + ']' * 300 + ' }')
    value = block.arguments['a']
    for _ in range(299):
        (value,) = value
    assert value == []


def test_what_the_python_reader_read_at_depth_is_read() -> None:
    """The Python reader read blocks to about 990 levels and strings in ``${...}`` to about 900."""
    (block,) = hcl.parse('x ' + '{ y ' * 900 + '{ }' + ' }' * 900)
    for _ in range(900):
        (block,) = block.blocks
    interpolated = hcl.parse('x { a = ' + '"${ ' * 800 + '1' + ' }"' * 800 + ' }')
    assert interpolated[0].arguments['a'].startswith('${ "${ ')


def test_a_syntax_error_below_the_depth_limit_is_a_syntax_error() -> None:
    with pytest.raises(hcl.HclError) as caught:
        hcl.parse('x ' + '{ y ' * 500 + '}' * 500)
    assert str(caught.value) == "line 1: expected '{', found '}'"


@pytest.mark.timing
@pytest.mark.parametrize(
    'unit',
    [
        '/* ',
        '<<A\n',
        '"${ ',
        '${ ',
        '(',
        '[',
        'f(',
        'jsonencode(1 ',
        'x {',
        '/',
        '#',
        '.a',
        '<<-A\n  ',
        '"',
        '%{ ',
    ],
)
def test_a_hostile_text_costs_time_in_proportion_to_its_size(unit: str) -> None:
    """Each shape of a text that never closes, at the size discovery reads at most (2 MB), is read
    or refused in a moment; a search that began again at each opener would take minutes."""
    text = 'x { a = ' + unit * (2_000_000 // len(unit))
    started = time.process_time()
    with contextlib.suppress(hcl.HclError, RecursionError):
        hcl.parse(text)
    assert time.process_time() - started < 5


def test_a_lone_surrogate_is_read_as_the_character_it_is() -> None:
    (block,) = hcl.parse('x "\udc00" { a = "\ud800 b \udfff"\n "\udbff" = [ "\udc80" ] }')
    assert block.type == 'x'
    assert block.labels == ['\udc00']
    assert block.arguments['\udbff'] == ['\udc80']
    assert block.arguments['a'] == '\ud800 b \udfff'
    (ref_block,) = hcl.parse('x { a = f("\ud800") + 1 }')
    assert ref_block.arguments['a'] == hcl.Ref('f("\ud800") + 1')
    with pytest.raises(hcl.HclError) as caught:
        hcl.parse('x \udcff')
    assert str(caught.value) == "line 1: unexpected '\\udcff'"
    # The private-use characters that stand for surrogates are the text's own when it has them.
    (private,) = hcl.parse('x { a = "\U000f0000\udc00\U000f0001" }')
    assert private.arguments['a'] == '\U000f0000\udc00\U000f0001'


def test_a_text_over_the_size_limit_is_refused() -> None:
    with pytest.raises(MemoryError):
        hcl.parse(' ' * (16 * 1024 * 1024 + 1))
    assert hcl.parse(' ' * (16 * 1024 * 1024)) == []


def test_an_integer_past_pythons_digit_limit_is_refused_where_it_is_read() -> None:
    limit = sys.get_int_max_str_digits()
    text = 'x { a = ' + '9' * (limit + 1) + '\n b = ) }'
    with pytest.raises(ValueError, match='Exceeds the limit'):
        hcl.parse(text)
    # A float has no limit, and a text with no limit set reads any integer.
    assert hcl.parse('x { a = ' + '9' * (limit + 1) + '.5 }')[0].arguments['a'] > 0
    sys.set_int_max_str_digits(0)
    try:
        assert hcl.parse(text.replace('\n b = )', ''))[0].arguments['a'] == int('9' * (limit + 1))
    finally:
        sys.set_int_max_str_digits(limit)


def test_a_problem_names_its_line_and_never_a_string() -> None:
    with pytest.raises(hcl.HclError) as caught:
        hcl.parse('x {\n  a = { "hunter2" }\n}')
    assert caught.value.line == 2
    assert str(caught.value) == 'line 2: expected = after a string'
    assert isinstance(caught.value, ValueError)


def test_a_ref_is_a_frozen_value() -> None:
    ref = hcl.Ref('var.x')
    assert ref == hcl.Ref('var.x') != hcl.Ref('var.y')
    assert ref != 'var.x'
    assert hash(ref) == hash(hcl.Ref('var.x'))
    assert repr(ref) == "Ref(text='var.x')"
    assert pickle.loads(pickle.dumps(ref)) == ref
    with pytest.raises(AttributeError):
        ref.text = 'other'  # type: ignore[misc]


def test_the_records_are_dataclasses() -> None:
    (block,) = hcl.parse('a "l" { b = 1 }')
    objects: list[Any] = [block, hcl.Block, hcl.Ref]
    assert all(dataclasses.is_dataclass(o) for o in objects)
    assert [f.name for f in dataclasses.fields(hcl.Block)] == [
        'type',
        'labels',
        'line',
        'arguments',
        'blocks',
    ]
    assert [f.name for f in dataclasses.fields(hcl.Ref)] == ['text']
    assert hcl.Block.__match_args__ == ('type', 'labels', 'line', 'arguments', 'blocks')
    assert hcl.Ref.__match_args__ == ('text',)
    assert dataclasses.asdict(block)['arguments'] == {'b': 1}
    match block:
        case hcl.Block(type='a', labels=['l'], line=1):
            pass
        case _:
            pytest.fail('a block matches by keyword')
    made = hcl.Block(type='a', labels=('x', 'y'), line=3)
    assert made.labels == ['x', 'y'] and made.arguments == {} and made.blocks == []
    assert hcl.Block('a', iter(['x']), 1).labels == ['x']
    assert hcl.Ref(text='t') == hcl.Ref('t')


def test_a_block_is_a_record_of_python_collections() -> None:
    (block,) = hcl.parse('a "l" { b { c = 1 }\n b { c = 2 }\n d { } }')
    assert (block.type, block.labels, block.line) == ('a', ['l'], 1)
    assert block.block('b') is block.blocks[0]
    assert block.block('d') is block.blocks[2]
    assert block.block('missing') is None
    assert block.blocks[1].arguments == {'c': 2}
    block.labels.append('edited')
    assert block.labels == ['l', 'edited']
    assert copy.copy(block) == block
    assert copy.deepcopy(block) == block
    assert copy.deepcopy(block) is not block
    assert pickle.loads(pickle.dumps(block)) == block
    assert repr(block).startswith("Block(type='a', labels=['l', 'edited'], line=1, ")
    assert hcl.Block('a', [], 1) == hcl.Block('a', [], 1, {}, [])
    assert hcl.Block('a', [], 1) != hcl.Block('a', [], 2)
    assert hcl.Block('a', [], 1) != 'a'


def test_a_repeated_argument_keeps_its_place_and_its_last_value() -> None:
    (block,) = hcl.parse('x { a = 1\n b = 2\n a = 3 }')
    assert list(block.arguments.items()) == [('a', 3), ('b', 2)]


def test_files_are_read_from_several_threads() -> None:
    text = 'resource "a" "b" {\n  x = [for s in var.l : s]\n  y = { z = "${var.q}" }\n}\n' * 200
    expected = [shape(block) for block in hcl.parse(text)]
    results: list[Any] = []

    def work() -> None:
        results.append([shape(block) for block in hcl.parse(text)])

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [expected] * 4
