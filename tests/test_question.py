"""``konstruct brief``: what one question needs, with terms hidden on request."""

from __future__ import annotations

import json
import textwrap
from typing import Any

import duckdb
import pytest

from konstruct import Project, QueryError
from konstruct.engine.trust import trusting
from konstruct.interfaces.cli import main

DEFINITIONS = """
terms:
  - name: Revenue
    synonyms: [turnover]
    definition: Money in from completed orders.
    columns: [revenue.revenue]
    status: approved
    owner: Finance
    approved: 2026-01-01
  - name: Margin
    definition: A fifth of revenue.
    columns: [margin.margin]
    status: approved
    owner: Finance
    approved: 2026-01-01
  - name: Signal-to-Noise Quality Indicator (SNQI)
    definition: How clean an order is.
    columns: [orders.status]
  - name: Profit Rate
    definition: Margin over revenue.
    columns: [rate.profit_rate]
"""


@pytest.fixture(scope='module')
def shop(tmp_path_factory: pytest.TempPathFactory) -> Project:
    root = tmp_path_factory.mktemp('shop')
    con = duckdb.connect(str(root / 'shop.duckdb'))
    con.execute(
        'create table regions (id int unique, name varchar);'
        'create table orders (id int, amount int, status varchar, region_id int, '
        'foreign key (region_id) references regions(id));'
        'create table lonely (id int);'
    )
    con.execute("insert into regions values (1, 'North'), (2, 'South')")
    con.execute(
        "insert into orders select g, g * 10, case when g % 4 = 0 then 'cancelled' else 'done' end, "
        '1 + g % 2 from range(1, 41) t(g)'
    )
    con.close()
    (root / 'report.sql').write_text(
        textwrap.dedent(
            """
            create table main.revenue as select id, region_id, amount as revenue from main.orders where status = 'done';
            create table main.margin as select id, region_id, revenue * 0.2 as margin from main.revenue;
            create table main.rate as select id, margin / revenue as profit_rate
              from main.margin join main.revenue using (id);
            """
        )
    )
    (root / 'definitions.yml').write_text(textwrap.dedent(DEFINITIONS))
    (root / 'konstruct.toml').write_text('[categories]\ncolumns = ["orders.status"]\n')
    with trusting(True):
        project = Project(root)
        project.build()
    return project


def names(brief) -> list[str]:  # type: ignore[no-untyped-def]
    return [t.name for t in brief.terms]


def test_a_question_finds_terms_by_name_synonym_acronym_and_meaning(shop: Project) -> None:
    assert names(shop.brief('what was the turnover last year'))[0] == 'Revenue'
    # By meaning alone: nothing in the question is a name, an acronym or an initial of one.
    assert shop.brief('how clean is an order').terms[0].matched == 'meaning'
    assert names(shop.brief('average SNQI by channel'))[0] == 'Signal-to-Noise Quality Indicator (SNQI)'
    brief = shop.brief('what is the margin by region')
    assert brief.terms[0].name == 'Margin' and brief.terms[0].matched == 'named'
    # What a term is built from follows it, through the lineage of the columns that hold them.
    assert (brief.terms[0].name, brief.terms[0].matched) == ('Margin', 'named')
    assert ('Revenue', 'built from') in [(t.name, t.matched) for t in brief.terms]
    assert brief.terms[0].built_from == ['Revenue']
    assert brief.terms[0].formula == 'orders.amount * 0.2'
    assert brief.terms[0].columns == ['margin.margin']


def test_the_closure_follows_what_the_terms_are_built_from_to_the_end(shop: Project) -> None:
    brief = shop.brief('profit rate')
    assert names(brief) == ['Profit Rate', 'Margin', 'Revenue']
    assert brief.terms[0].built_from == ['Margin', 'Revenue']


def test_tables_hold_meanings_values_foreign_keys_and_joins(shop: Project) -> None:
    brief = shop.brief('average SNQI by region')
    orders = next(t for t in brief.tables if t.name == 'orders')
    status = next(c for c in orders.columns if c.name == 'status')
    assert status.values == [{'value': 'done', 'count': 30}, {'value': 'cancelled', 'count': 10}]
    assert next(c for c in orders.columns if c.name == 'region_id').refers_to == ['regions(id)']
    assert any(t.name == 'regions' for t in brief.tables)
    (joined,) = [j for j in brief.joins if {j.start, j.end} == {'orders', 'regions'}]
    assert joined.join is not None and 'ON regions.id = orders.region_id' in joined.join
    assert all('lonely' not in t.name for t in brief.tables)


def test_hiding_a_term_removes_it_and_keeps_back_the_formula_of_what_is_built_from_it(shop: Project) -> None:
    brief = shop.brief('profit rate', hide=['Revenue'])
    assert brief.hidden == ['Revenue']
    assert names(brief)[:2] == ['Profit Rate', 'Margin'] and 'Revenue' not in names(brief)
    for term in brief.terms:
        assert term.formula is None and term.formula_hidden is True
        assert 'Revenue' not in term.built_from
    # Named by a synonym, and not told apart by case.
    assert shop.brief('margin', hide=['TURNOVER']).hidden == ['Revenue']
    assert 'Revenue' not in names(shop.brief('margin', hide=['TURNOVER']))
    # A term built from nothing hidden keeps its formula.
    # By the acronym in a name too; a term built from nothing hidden keeps its formula.
    kept = shop.brief('margin', hide=['SNQI'])
    assert kept.hidden == ['Signal-to-Noise Quality Indicator (SNQI)']
    assert kept.terms[0].formula == 'orders.amount * 0.2'
    with pytest.raises(QueryError, match="no term called 'Nonesuch'"):
        shop.brief('margin', hide=['Nonesuch'])


def test_hiding_a_term_hides_it_even_when_the_question_names_it(shop: Project) -> None:
    brief = shop.brief('revenue and margin', hide=['revenue'])
    assert names(brief)[0] == 'Margin' and 'Revenue' not in names(brief)


def test_the_command_prints_json_and_text_and_exits_3_for_an_unknown_term(
    shop: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(shop.path)
    assert main(['brief', 'margin', 'by', 'region', '--hide', 'Revenue', '--json', '-C', root]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['hidden'] == ['Revenue']
    assert data['terms'][0]['name'] == 'Margin' and 'Revenue' not in [t['name'] for t in data['terms']]
    assert data['terms'][0]['formula_hidden'] is True
    assert main(['brief', 'margin', '-C', root]) == 0
    text = capsys.readouterr().out
    assert text.startswith('Brief for margin') and 'built from   Revenue' in text
    assert main(['brief', 'margin', '--hide', 'Nonesuch', '-C', root]) == 3


LEAKY = """
terms:
  - name: Order Completion Rate
    synonyms: [finish rate]
    definition: The share of orders whose status is done.
    columns: [orders.status]
  - name: Average Order Value
    definition: Mean amount of an order.
    columns: [orders.amount]
  - name: Clean Margin
    definition: Margin kept from completed orders.
    columns: [cleaned.margin]
  - name: Churn Likelihood
    definition: How likely a customer is to leave.
    columns: [scores.band]
"""


@pytest.fixture(scope='module')
def leaky(tmp_path_factory: pytest.TempPathFactory) -> Project:
    root = tmp_path_factory.mktemp('leaky')
    con = duckdb.connect(str(root / 'shop.duckdb'))
    con.execute('create table orders (id int, amount int, status varchar, region_id int)')
    con.execute(
        "insert into orders select g, g * 10, case when g % 4 = 0 then 'cancelled' else 'done' end, "
        '1 + g % 2 from range(1, 41) t(g)'
    )
    con.execute('create table scores (id int, band varchar)')
    con.execute("comment on column orders.status is 'Order completion rate: orders whose status is done'")
    con.close()
    (root / 'report.sql').write_text(
        "create table main.cleaned as select id, case when status = 'done' then amount end as margin "
        'from main.orders'
    )
    (root / 'definitions.yml').write_text(textwrap.dedent(LEAKY))
    (root / 'konstruct.toml').write_text('[categories]\ncolumns = ["orders.status"]\n')
    with trusting(True):
        project = Project(root)
        project.build()
    return project


def test_a_hidden_term_is_named_by_its_initials(leaky: Project) -> None:
    assert leaky.brief('mean order amount', hide=['OCR']).hidden == ['Order Completion Rate']
    assert leaky.brief('mean order amount', hide=['finish rate']).hidden == ['Order Completion Rate']


def test_nothing_a_hidden_term_says_comes_out_through_its_columns(
    leaky: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    question = 'mean order amount and clean margin by region'
    visible = leaky.brief(question)
    status = next(c for t in visible.tables for c in t.columns if c.name == 'status')
    assert status.meaning and status.values  # what hiding must take away
    brief = leaky.brief(question, hide=['OCR'])
    assert 'Average Order Value' in names(brief)
    assert 'Clean Margin' in names(brief) and brief.terms[0].formula_hidden is True
    data = brief.to_dict()
    data.pop('hidden')
    document = json.dumps(data).lower()
    text = brief.text().lower()
    text = '\n'.join(line for line in text.splitlines() if not line.strip().startswith('hidden'))
    for said in ('completion rate', 'whose status is done', 'finish rate', 'cancelled', '"done"'):
        assert said not in document, said
    for said in ('completion rate', 'whose status is done', 'finish rate', 'cancelled'):
        assert said not in text, said
    assert main(['brief', question, '--hide', 'OCR', '--json', '-C', str(leaky.path)]) == 0
    printed = json.loads(capsys.readouterr().out)
    printed.pop('hidden')
    assert 'completion rate' not in json.dumps(printed).lower()


def test_a_table_that_only_a_hidden_term_holds_is_left_out(leaky: Project) -> None:
    assert [t.name for t in leaky.brief('churn likelihood').tables] == ['scores']
    assert leaky.brief('churn likelihood', hide=['Churn Likelihood']).tables == []


def test_the_formulas_are_read_once_for_a_brief(shop: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    from konstruct.analysis import question
    from konstruct.semantics import world

    calls: list[object] = []
    real = world.all_metrics

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs.get('names'))
        return real(*args, **kwargs)

    monkeypatch.setattr(world, 'all_metrics', counted)
    brief = question.brief(shop.graph, 'profit rate')
    assert len(brief.terms) == 3 and brief.terms[1].formula == 'orders.amount * 0.2'
    assert len(calls) == 1


def test_an_unknown_term_suggests_only_names_that_are_close(shop: Project) -> None:
    with pytest.raises(QueryError) as caught:
        shop.brief('margin', hide=['Nonesuch'])
    assert caught.value.suggestions == []
    with pytest.raises(QueryError) as caught:
        shop.brief('margin', hide=['Marginn'])
    assert caught.value.suggestions == ['Margin']
