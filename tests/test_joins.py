"""`konstruct joins`: joins found in the data, read-only, with the evidence for each."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import duckdb
import pytest

from konstruct import Project
from konstruct.analysis.query import QueryError
from konstruct.interfaces.cli import main


def shop(root: Path) -> Path:
    """A warehouse with no declared keys: customers, orders (many to one customer), payments (many
    to one order), a status code that happens to fit inside the keys, and an unrelated table."""
    root.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(root / 'shop.duckdb'))
    con.execute("create table customers as select i as id, 'c' || i as name from range(1, 401) t(i)")
    con.execute(
        'create table orders as select i as id, 1 + (i * 7) % 347 as customer_id, 1 + i % 3 as status '
        'from range(1, 2001) t(i)'
    )
    con.execute(
        'create table payments as select i as id, 1 + (i * 11) % 2000 as order_id from range(1, 3001) t(i)'
    )
    con.execute('create table audit as select i as id, i * 1000 + 17 as ref from range(1, 500) t(i)')
    con.close()
    (root / 'konstruct.toml').write_text('[[warehouse]]\ntype = "duckdb"\npath = "shop.duckdb"\n')
    assert main(['build', str(root), '-q', '--no-dbt']) == 0
    return root


def pairs(result: object, status: str | None = None) -> dict[tuple[str, str], object]:
    return {
        (
            f'{j.referring.relation.split(".")[-1]}.{j.referring.name}',
            f'{j.key.relation.split(".")[-1]}.{j.key.name}',
        ): j
        for j in result.joins  # type: ignore[attr-defined]
        if status in (None, j.status)
    }


def test_a_foreign_key_is_found_with_its_evidence(tmp_path: Path) -> None:
    found = pairs(Project(shop(tmp_path)).joins())
    join = found['orders.customer_id', 'customers.id']
    assert join.cardinality == 'many-to-one'  # type: ignore[attr-defined]
    assert join.confidence == 'high'  # type: ignore[attr-defined]
    assert join.exact and join.containment == 1.0 and join.error == 0.0  # type: ignore[attr-defined]
    assert join.referring.distinct == 347 and join.key.distinct == 400 and join.key.unique  # type: ignore[attr-defined]
    assert join.coverage == pytest.approx(347 / 400)  # type: ignore[attr-defined]
    assert join.status == 'new'  # type: ignore[attr-defined]
    assert ('payments.order_id', 'orders.id') in found
    # The keys of customers and orders nest by their numbers alone, but nothing else supports it.
    weak = found.get(('customers.id', 'orders.id'))
    assert weak is None or weak.confidence != 'high'  # type: ignore[attr-defined]
    assert ('audit.ref', 'customers.id') not in found


def test_a_dense_key_does_not_vouch_for_a_column_of_small_numbers(tmp_path: Path) -> None:
    found = pairs(Project(shop(tmp_path)).joins())
    status = found.get(('orders.status', 'customers.id'))
    assert status is None or status.confidence == 'low'  # type: ignore[attr-defined]


def test_the_warehouse_is_only_read(tmp_path: Path) -> None:
    root = shop(tmp_path)
    before = hashlib.sha256((root / 'shop.duckdb').read_bytes()).hexdigest()
    Project(root).joins()
    assert hashlib.sha256((root / 'shop.duckdb').read_bytes()).hexdigest() == before


def test_a_row_limit_marks_a_key_as_read_in_part(tmp_path: Path) -> None:
    result = Project(shop(tmp_path)).joins(rows=300)
    join = pairs(result).get(('orders.customer_id', 'customers.id'))
    # customers has 400 rows, so its first 300 lack values orders refer to: not a join at 95%.
    assert join is None


def test_the_cli_prints_text_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = shop(tmp_path)
    assert main(['joins', '-C', str(root)]) == 0
    text = capsys.readouterr().out
    assert 'orders.customer_id = customers.id' in text
    assert main(['joins', '-C', str(root), '--json', '--status', 'new']) == 0
    document = json.loads(capsys.readouterr().out)
    assert document['format_version'] == 1
    assert document['counts']['new'] == len(document['joins'])
    assert {'containment', 'low', 'high', 'sample', 'exact', 'confidence', 'status', 'evidence'} <= set(
        document['joins'][0]
    )
    assert document['stats']['compared'] <= document['stats']['pairs']


def test_seed_files_are_read_when_there_is_no_warehouse(tmp_path: Path) -> None:
    seeds = tmp_path / 'seeds'
    seeds.mkdir()
    (seeds / 'raw_customers.csv').write_text('id,name\n' + ''.join(f'{i},"n, {i}"\n' for i in range(1, 51)))
    (seeds / 'raw_orders.csv').write_text(
        'id,user_id\n' + ''.join(f'{i},{1 + i % 40}\n' for i in range(1, 201))
    )
    (tmp_path / 'dbt_project.yml').write_text("name: p\nversion: '1'\nprofile: p\nseed-paths: ['seeds']\n")
    assert main(['build', str(tmp_path), '-q', '--no-warehouse', '--no-dbt']) == 0
    result = Project(tmp_path).joins()
    assert result.source == '2 seed files'
    join = pairs(result)['raw_orders.user_id', 'raw_customers.id']
    assert join.containment == 1.0 and join.referring.distinct == 40  # type: ignore[attr-defined]


def test_no_data_to_read_is_an_error(tmp_path: Path) -> None:
    (tmp_path / 'orders.sql').write_text('select 1 as id')
    assert main(['build', str(tmp_path), '-q', '--no-warehouse', '--no-dbt']) == 0
    with pytest.raises(QueryError):
        Project(tmp_path).joins()
    assert main(['joins', '-C', str(tmp_path)]) == 3


def test_a_proposal_says_how_the_graph_stands_with_it(tmp_path: Path) -> None:
    seeds = tmp_path / 'seeds'
    seeds.mkdir()
    (seeds / 'raw_customers.csv').write_text('id,name\n' + ''.join(f'{i},n{i}\n' for i in range(1, 51)))
    (seeds / 'raw_orders.csv').write_text(
        'id,user_id\n' + ''.join(f'{i},{1 + i % 40}\n' for i in range(1, 201))
    )
    (seeds / 'raw_items.csv').write_text(
        'id,order_id\n' + ''.join(f'{i},{1 + i % 200}\n' for i in range(1, 401))
    )
    (seeds / 'schema.yml').write_text(
        'version: 2\n'
        'seeds:\n'
        '  - name: raw_customers\n'
        '    columns:\n'
        '      - name: id\n'
        '        tests: [unique, not_null]\n'
        '  - name: raw_orders\n'
        '    columns:\n'
        '      - name: id\n'
        '        tests:\n'
        '          - unique\n'
        '          - not_null\n'
        '          - relationships: {to: "ref(\'raw_customers\')", field: id}\n'
        '  - name: raw_items\n'
        '    columns:\n'
        '      - name: id\n'
        '        tests: [unique, not_null]\n'
        '      - name: order_id\n'
        '        tests:\n'
        '          - relationships: {to: "ref(\'raw_orders\')", field: id}\n'
    )
    (tmp_path / 'dbt_project.yml').write_text("name: p\nversion: '1'\nprofile: p\nseed-paths: ['seeds']\n")
    assert main(['build', str(tmp_path), '-q', '--no-warehouse', '--no-dbt']) == 0
    result = Project(tmp_path).joins(min_confidence='low')
    found = pairs(result)
    assert found['raw_items.order_id', 'raw_orders.id'].status == 'known'  # type: ignore[attr-defined]
    # Customers' ids are all order ids, and the graph declares the reverse (orders refer to customers).
    reverse = found['raw_customers.id', 'raw_orders.id']
    assert reverse.status == 'contradicts'  # type: ignore[attr-defined]
    assert 'the graph declares the reverse' in ' '.join(reverse.evidence)  # type: ignore[attr-defined]
    # The declared relationship holds 50 of the 200 order ids in customers.
    assert [c.relationship for c in result.contradicted] == ['raw_orders.id = raw_customers.id']
    assert result.contradicted[0].containment == pytest.approx(0.25)
    assert result.counts()['known'] >= 1 and result.counts()['contradicts'] >= 1
