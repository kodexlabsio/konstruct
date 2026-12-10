"""The answer guard: every number in an answer traced to a value Konstruct computed.

The guard is the Rust core's (``src/guard/``); this module gives its names and the records its
results are read into.

:func:`check` reads an answer a model wrote with references to computed results in place of
numbers (``{{r1.revenue}}``, ``{{(r1.revenue - r2.revenue) / r2.revenue | percent}}``). Each
reference is evaluated over the values Konstruct computed and written in the format it asks for:
``number`` and ``number:N`` (N decimal places), ``int``, ``percent`` and ``percent:N`` (times 100,
with a percent sign) and ``compact`` (with a k, m or bn suffix). A reference names results only,
at most 64 of them, joined by ``+``, ``-``, ``*``, ``/``, ``abs`` and parentheses: no number written
by hand, and no expression whose value does not depend on a value it names (``r1 / r1``). Nothing
written against a reference may change the number it shows: digits, a sign or dash, a decimal
point or another reference touching it, letters, a scale word or a percent after it.

The text is read as NFKC, so fullwidth and superscript digits are the digits they are and an
invisible character does not split a number; a numeral of another script, digits written into a
word (``USD581``, ``p95``) and a number in English words from eleven up are refused as quantities.
Every number left in the prose is refused unless it states no quantity or is written in the
question. What states none: an ISO date (``2026-03-01``, ``2026-03``), a time (``10:30``, ``9am``),
a year from 1900 to 2100 after a word that names a time (``in 2026``, ``March 2026``, ``between
2024 and 2025``, ``the end of 2025``), an ordinal to the 31st, a list marker of one or two digits,
and a few names: ``Q1`` to ``Q4``, ``H1``, ``H2``, ``FY2026``, ``r3``, ``v1.2.3`` and a word with one
digit. Each refusal names the reference that would give it when a computed value, or two values of
one column combined, does, and otherwise says to compute it. A reference to a value that is a
constant of its query (``constants``) is refused unless the question states it.

:func:`trace` reads a text with ordinary numbers, as another agent's answer is written, and says
of each which computed value backs it at the precision it is written to (``1.2m`` is any value from
1,150,000 to 1,250,000, and ``12.5%`` a fraction of 0.125 or a value of 12.5). A difference, sum,
ratio or relative change of two values of one column is ``derived``, which is weaker than
``backed``; values of different columns are never combined. A number that is a constant of its
query is ``constant``, not backed.

The guarantee is about numbers: each number shown was computed by Konstruct, or recomputed from
values it computed. The prose around the numbers, and so the reasoning, is not checked; numbers
in words up to ten (``two thirds``, ``doubled``) are not read; and a unit or currency written
beside a reference is the writer's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from konstruct import _core

__all__ = ['Checked', 'Claim', 'Refusal', 'Rendered', 'check', 'scan', 'trace']


@dataclass
class Rendered:
    """A reference written into the answer as its value."""

    start: int
    """Where its text starts in the rendered answer, in characters."""
    end: int
    text: str
    """The value as written."""
    source: str
    """The reference as the model wrote it, between the braces."""
    expression: str
    """The expression as read."""
    keys: list[str]
    """The values it read (``r1.revenue``)."""
    value: float


@dataclass
class Refusal:
    """A number the guard would not let through."""

    text: str
    reason: str
    hint: str | None = None
    """The reference that would give it, when a computed value does."""
    start: int = 0
    end: int = 0


@dataclass
class Checked:
    """An answer read by :func:`check`."""

    rendered: str
    """The answer with each reference written as its value."""
    references: list[Rendered] = field(default_factory=list)
    refused: list[Refusal] = field(default_factory=list)
    excluded: list[dict[str, Any]] = field(default_factory=list)
    """Tokens that look like numbers and state no quantity, each with ``excluded``: why."""
    quoted: list[dict[str, Any]] = field(default_factory=list)
    """Numbers written in the question and quoted from it."""

    @property
    def passed(self) -> bool:
        """Whether every number traced: nothing was refused."""
        return not self.refused


@dataclass
class Claim:
    """A number of a text and what backs it."""

    text: str
    start: int
    end: int
    value: float | None
    """What it states, with its suffix applied (``1.2m`` is 1,200,000; ``12.5%`` is 12.5); None for
    a quantity the guard does not read (a numeral of another script, a number in words)."""
    kind: str
    """``number``, ``percent``, ``points`` or ``multiple``."""
    status: str
    """``backed`` (a computed value), ``derived`` (a difference, sum, ratio or relative change of
    two values of one column: weaker than backed), ``constant`` (a number a query states, not a
    value read from the data), ``quoted`` (written in the question) or ``unbacked``."""
    precision: float = 0.0
    """The step of its last written digit, in the units of ``value``."""
    currency: str | None = None
    keys: list[str] = field(default_factory=list)
    """The values that back it."""
    expression: str | None = None
    computed: float | None = None
    """The value Konstruct computed for it."""
    magnitude: bool = False
    """Whether it matched only with its sign turned (a fall written as ``fell by 12%``)."""

    @property
    def backed(self) -> bool:
        """Whether a computed value or the question gives it. A derivation is not counted: two
        values of one column combined are still a choice of which two."""
        return self.status in ('backed', 'quoted')

    def to_dict(self) -> dict[str, Any]:
        return {
            'text': self.text,
            'value': self.value,
            'kind': self.kind,
            'currency': self.currency,
            'status': self.status,
            'keys': self.keys,
            'expression': self.expression,
            'computed': self.computed,
            'magnitude': self.magnitude,
        }


def check(
    template: str,
    question: str,
    values: Sequence[tuple[str, float]],
    constants: Sequence[str] = (),
) -> Checked:
    """Read an answer written with references to ``values`` (``('r1.revenue', 1234.5)``):
    render each reference and refuse each number written by hand that ``question`` does not hold,
    and each reference to one of ``constants`` (the keys of values their query states) whose value
    the question does not state.

    Raises:
        ValueError: The answer or the question is longer than the guard reads, or the answer holds
            too many references.
    """
    found = _core.guard_check(template, question, list(values), list(constants))
    return Checked(
        rendered=found['rendered'],
        references=[Rendered(**r) for r in found['references']],
        refused=[Refusal(**r) for r in found['refused']],
        excluded=list(found['excluded']),
        quoted=list(found['quoted']),
    )


def trace(
    text: str,
    values: Sequence[tuple[str, float]],
    question: str = '',
    constants: Sequence[str] = (),
) -> list[Claim]:
    """What backs each number of ``text``: one of ``values``, a difference, sum, ratio or relative
    change of two values of one column, one of ``constants`` (the keys of values their query
    states), ``question``, or nothing.

    Raises:
        ValueError: The text or the question is longer than the guard reads.
    """
    return [Claim(**c) for c in _core.guard_trace(text, question, list(values), list(constants))]


def scan(text: str) -> list[dict[str, Any]]:
    """Every token of ``text`` that looks like a number: what it states, or why it states none."""
    return list(_core.guard_scan(text))
