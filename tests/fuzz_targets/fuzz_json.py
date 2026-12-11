"""Fuzz the core's JSON reader and encoder behind ``konstruct.core.jsonio``: for any bytes,
``loads`` returns a value or raises ``json.JSONDecodeError``, never anything else, a hang or a
crash; what it returns holds only JSON's own values (integers within 64 bits, finite floats,
strings Python can encode); and it is written by ``dumps``, compact, indented and sorted, as text that
reads back as the same value.

Run with ``uv run --with atheris==3.1.0 python tests/fuzz_targets/fuzz_json.py -max_total_time=60``; see
docs/development.md.
"""

from __future__ import annotations

import json
import sys

import atheris

with atheris.instrument_imports(include=['konstruct']):
    from konstruct.core import jsonio


@atheris.instrument_func  # type: ignore[untyped-decorator]
def walk(value: object, depth: int = 0) -> None:
    """Visits ``value`` by its kind: the reader is native code the fuzzer cannot see, so what it
    read, by shape, is the coverage that guides the inputs."""
    if isinstance(value, dict):
        for key, item in value.items():
            assert isinstance(key, str)
            walk(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            walk(item, depth + 1)
    elif isinstance(value, bool):
        pass
    elif isinstance(value, int):
        assert -(2**63) <= value < 2**64
    elif isinstance(value, float):
        assert value == value and abs(value) != float('inf')
    elif isinstance(value, str):
        value.encode()
    else:
        assert value is None


def test_one_input(data: bytes) -> None:
    provider = atheris.FuzzedDataProvider(data)
    as_text = provider.ConsumeBool()
    rest = provider.ConsumeBytes(len(data))
    given: str | bytes = rest.decode('utf-8', 'replace') if as_text else rest
    try:
        value = jsonio.loads(given)
    except json.JSONDecodeError:
        return
    walk(value)
    for indent in (False, True):
        for sort_keys in (False, True):
            text = jsonio.dumps(value, indent=indent, sort_keys=sort_keys)
            assert jsonio.loads(text) == value


if __name__ == '__main__':
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
