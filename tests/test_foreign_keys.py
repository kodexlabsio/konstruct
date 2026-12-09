"""``relate`` over declared foreign keys: tables the ontology has no entity for."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from konstruct import Project, QueryError

# Unique, not primary, keys: a primary key makes an entity, and these tables have none.
WAREHOUSE = """
create table regions (id int unique, name varchar);
create table sites (id int unique, region_id int, foreign key (region_id) references regions(id));
create table readings (id int, site_id int, kind varchar, foreign key (site_id) references sites(id));
create table pairs (a int, b int, unique (a, b));
create table pair_notes (a int, b int, note varchar, foreign key (a, b) references pairs(a, b));
create table lonely (id int);
"""


@pytest.fixture
def project(tmp_path: Path) -> Project:
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute(WAREHOUSE)
    con.close()
    (tmp_path / 'report.sql').write_text('create table main.report as select id from main.lonely')
    project = Project(tmp_path)
    project.build()
    return project


def test_the_warehouse_foreign_keys_are_recorded(project: Project) -> None:
    sites = project.graph.resolve('sites')[0]
    (key,) = sites.attrs['foreign_keys']
    assert key['columns'] == ['region_id'] and key['references'] == ['id']
    assert key['table'].endswith('.main.regions')


def test_relate_joins_tables_with_no_entity_over_their_foreign_keys(project: Project) -> None:
    assert not project.ontology().entities or all(
        e.name not in ('region', 'site', 'reading') for e in project.ontology().entities
    )
    connection = project.relate('readings', 'regions')
    assert connection.found
    assert [(h.start, h.end) for h in connection.hops] == [('readings', 'sites'), ('sites', 'regions')]
    assert [h.cardinality for h in connection.hops] == ['many-to-one', 'many-to-one']
    assert connection.cardinality == 'many-to-one'
    assert connection.confidence == 'declared'
    assert connection.join is not None
    assert connection.join.splitlines() == [
        'FROM shop.main.readings AS readings',
        'JOIN shop.main.sites AS sites ON sites.id = readings.site_id',
        'JOIN shop.main.regions AS regions ON regions.id = sites.region_id',
    ]
    # Walked the other way, the path fans out.
    back = project.relate('regions', 'readings')
    assert back.cardinality == 'one-to-many'
    assert [(h.start, h.end) for h in back.hops] == [('regions', 'sites'), ('sites', 'readings')]


def test_a_foreign_key_of_several_columns_joins_on_all_of_them(project: Project) -> None:
    connection = project.relate('pair_notes', 'pairs')
    assert connection.join is not None
    assert connection.join.count(' AND ') == 1
    assert connection.hops[0].via == 'pair_notes.a = pairs.a AND pair_notes.b = pairs.b'


def test_no_chain_of_keys_is_not_found_and_an_unknown_name_is_an_error(project: Project) -> None:
    assert not project.relate('readings', 'lonely').found
    with pytest.raises(QueryError, match='no entity called'):
        project.relate('readings', 'nothing_like_it')
    assert project.relate('sites', 'sites').found


def test_a_relation_number_out_of_range_is_an_error_not_an_abort() -> None:
    from konstruct import _core

    assert _core.shortest_key_path([(0, 1)], [0], [1]) == [(0, True)]
    with pytest.raises(ValueError, match='out of range'):
        _core.shortest_key_path([(0, 1)], [0], [4_000_000_000])
    with pytest.raises(ValueError, match='out of range'):
        _core.shortest_key_path([(0, 7)], [0], [1])
