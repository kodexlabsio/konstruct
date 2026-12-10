"""The answer guard through its Python names: every number of an answer traced to a computed
value. The core's own tests are in src/guard/tests.rs."""

from __future__ import annotations

import pytest

from konstruct.analysis import guard

VALUES = [
    ('r1.month[1]', 202601.0),
    ('r1.revenue[1]', 308.37),
    ('r1.revenue[2]', 581.41),
    ('r1.orders[1]', 11.0),
    ('r2', 2339.76),
]


def test_references_are_rendered_and_arithmetic_is_recomputed() -> None:
    checked = guard.check(
        'Revenue rose from £{{r1.revenue[1] | number:2}} to £{{r1.revenue[2] | number:2}}, up '
        '{{(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1] | percent:1}}; order amount was {{r2 | compact:1}}.',
        '',
        VALUES,
    )
    assert checked.passed
    assert checked.rendered == 'Revenue rose from £308.37 to £581.41, up 88.5%; order amount was 2.3k.'
    growth = checked.references[2]
    assert growth.keys == ['r1.revenue[2]', 'r1.revenue[1]'] and growth.value == pytest.approx(
        0.8854, abs=1e-4
    )
    assert checked.rendered[growth.start : growth.end] == '88.5%'


def test_a_hallucinated_number_is_refused_with_the_reference_that_gives_it() -> None:
    checked = guard.check('Order amount was £2,339.76 over 40 orders.', '', VALUES)
    assert not checked.passed
    first, second = checked.refused
    assert (first.text, first.hint) == ('£2,339.76', '{{r2}}')
    assert second.text == '40' and second.hint is None
    assert 'no result Konstruct computed gives it' in second.reason


def test_percentages_points_and_units_are_numbers_the_guard_reads() -> None:
    for text in ('up 88.5%', 'up 3 pp', 'up 1.2x', 'about 2.3k', '£1.2m', '12 basis points'):
        assert not guard.check(text, '', VALUES).passed, text


def test_dates_years_and_names_are_not_metrics() -> None:
    checked = guard.check(
        'In March 2026, on 2026-03-14 at 09:30, Q1 and the 3rd region came first in FY2026.', '', VALUES
    )
    assert checked.passed, checked.refused
    assert {e['excluded'] for e in checked.excluded} >= {'date', 'year', 'identifier', 'ordinal'}


def test_a_number_the_question_states_may_be_quoted() -> None:
    assert guard.check('The top 5 regions:', 'Which are the top 5 regions?', VALUES).passed
    assert not guard.check('The top 6 regions:', 'Which are the top 5 regions?', VALUES).passed


def test_a_reference_names_results_only() -> None:
    [refused] = guard.check('{{r9.revenue}}', '', VALUES).refused
    assert 'no value of a result Konstruct computed' in refused.reason
    [literal] = guard.check('{{r2 * 1.2}}', '', VALUES).refused
    assert 'written by hand' in literal.reason


def test_trace_says_what_backs_each_number_of_a_plain_answer() -> None:
    claims = guard.trace('Revenue was 581.41, up 88.5%, from 1,000 orders in 2026.', VALUES)
    assert [(c.text, c.status) for c in claims] == [
        ('581.41', 'backed'),
        ('88.5%', 'derived'),
        ('1,000', 'unbacked'),
    ]
    assert claims[1].expression == '(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1]'
    assert claims[0].backed and not claims[2].backed


def test_the_guard_refuses_what_is_past_its_limits() -> None:
    with pytest.raises(ValueError):
        guard.check('x' * 1_000_001, '', VALUES)


def test_scan_says_why_a_token_states_no_quantity() -> None:
    found = {t['text']: t for t in guard.scan('Q1 2026 grew 12%')}
    assert found['12%']['kind'] == 'percent'
    assert found['Q1']['excluded'] == 'identifier'
