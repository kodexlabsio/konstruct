"""The shipped definition atlas: that the figures the docs state are its own, and that every project
it is read from is under a licence the package declares and carries a text of."""

from __future__ import annotations

import gzip
import importlib.util
import json
import re
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

from konstruct.analysis import atlas as atlas_module

ROOT = Path(__file__).parent.parent


def build_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        'build_atlas', ROOT / '.kodex' / 'scripts' / 'build_atlas.py'
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def shipped() -> dict[str, Any]:
    result: dict[str, Any] = json.loads(gzip.decompress(atlas_module.PACKAGED.read_bytes()))
    return result


def test_the_figures_the_docs_state_are_those_of_the_shipped_atlas() -> None:
    body = shipped()
    projects, concepts = len(body['projects']), len(body['concepts'])
    definitions_held = sum(len(c['d']) for c in body['concepts'])
    kib = round(atlas_module.PACKAGED.stat().st_size / 1024)
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    guide = (ROOT / 'docs' / 'guide' / 'benchmark.md').read_text(encoding='utf-8')
    performance = (ROOT / 'docs' / 'performance.md').read_text(encoding='utf-8')
    assert f'how {projects} public dbt projects' in readme
    assert f'atlas of {projects} public projects and {definitions_held} definitions' in guide
    assert f'It holds {definitions_held} definitions of {concepts} metric concepts' in guide
    assert f'read from {projects} public dbt projects' in guide
    assert (
        f'{projects} projects, {concepts} concepts and {definitions_held} definitions ({kib} KiB'
        in performance
    )


def test_every_source_of_the_atlas_is_under_a_licence_the_package_declares_and_carries() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        'build_atlas', ROOT / '.kodex' / 'scripts' / 'build_atlas.py'
    )
    assert spec and spec.loader
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    expression = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['license']
    declared = set(expression.split(' AND '))
    body = shipped()
    held = {p['l'] for p in body['projects']}
    assert held <= set(builder.LICENCES.values()) and held <= declared, (held, expression)
    assert set(builder.LICENCES.values()) == {'MIT', 'Apache-2.0', 'BSD-3-Clause'}
    sources = (ROOT / 'licenses' / 'atlas-sources.txt').read_text(encoding='utf-8')
    texts = (ROOT / 'licenses' / 'atlas-sources-licences.txt').read_text(encoding='utf-8')
    for project in body['projects']:
        assert f'{project["u"]}  {project["l"]}  {project["c"][:12]}' in sources, project['u']
        if project['l'] == 'Apache-2.0':
            continue
        # The licence of each repository is kept in full, with the copyright line it carries.
        assert f'{project["u"]} ({project["l"]}) at {project["c"][:12]}' in texts, project['u']
        block = sources.split(f'{project["u"]}  ')[1].split('\n', 1)[1]
        assert block.startswith('    '), f'{project["u"]} has no copyright line'
    apache = (ROOT / 'licenses' / 'atlas-sources-apache-2.0.txt').read_text(encoding='utf-8')
    assert ('Apache-2.0' in held) == ('Apache License' in apache)
    # Every licence of the expression is one the package carries a text of.
    citation = (ROOT / 'CITATION.cff').read_text(encoding='utf-8')
    assert all(f'- {licence}' in citation for licence in declared)


def marks(*names: str, same: int | None = None, tag: str = 't') -> set[tuple[str, str, str]]:
    """The marks (a concept, a fingerprint and a column) of a project: ``same`` of its first names
    carry the template's fingerprint and column, and the others one of its own."""
    kept = len(names) if same is None else same
    return {
        (n, f'fp {n}', f'template.{n}') if i < kept else (n, f'{tag} fp {n}', f'{tag}.{n}')
        for i, n in enumerate(names)
    }


def test_copies_of_a_template_are_one_family() -> None:
    families = build_script().families
    template = [f'metric {i}' for i in range(8)]
    projects = {
        'o/template': marks(*template),
        'o/copy': marks(*template),
        # Altered: six names, of which half keep the template's formula and column.
        'o/altered': marks(*template[:6], same=3, tag='altered'),
        # Inside a larger project of its own metrics.
        'o/inside': marks(*template, *[f'own {i}' for i in range(10)], same=8, tag='inside'),
        # A template of five metrics is copied whole.
        'o/small-template': marks('a1', 'a2', 'a3', 'a4', 'a5'),
        'o/small-copy': marks('a1', 'a2', 'a3', 'a4', 'a5'),
    }
    family = families(projects, ['o/template', 'o/small-template', *sorted(projects)])
    assert {family[n] for n in ('o/template', 'o/copy', 'o/altered', 'o/inside')} == {'o/template'}
    assert family['o/small-copy'] == 'o/small-template'


def test_three_metrics_of_a_template_in_a_project_of_its_own_are_a_copy_of_it() -> None:
    families = build_script().families
    template = marks('customer lifetime value', 'order count', 'coupon amount', 'gift card amount', 'x', 'y')
    shared = {m for m in template if m[0] in ('customer lifetime value', 'order count', 'coupon amount')}
    projects = {
        'o/template': template,
        'o/subset': shared | marks('own a', 'own b', 'own c', tag='subset'),
        # The same formulas read at columns of its own are two projects that happen to agree.
        'o/agreeing': {(n, fp, f'agreeing.{n}') for n, fp, _ in shared} | marks('own d', tag='agreeing'),
    }
    family = families(projects, ['o/template', 'o/subset', 'o/agreeing'])
    assert family['o/subset'] == 'o/template'
    assert family['o/agreeing'] == 'o/agreeing'


def test_projects_that_name_the_same_metrics_but_define_them_differently_are_independent() -> None:
    families = build_script().families
    kpis = [f'kpi {i}' for i in range(6)]
    projects = {
        'a/one': marks(*kpis, same=0, tag='one'),
        'b/two': marks(*kpis, same=0, tag='two'),
        # Two of six formulas alike is not a copy.
        'c/three': marks(*kpis, same=2, tag='three'),
        # Names every project has, with the same formula and column, and one of their own.
        **{f'g/{i}': marks('revenue', 'order count', 'churn', 'profit', f'mine {i}') for i in range(120)},
    }
    family = families(projects, sorted(projects))
    assert len({family[n] for n in ('a/one', 'b/two', 'c/three')}) == 3
    assert len({family[f'g/{i}'] for i in range(120)}) == 120


def test_a_template_inside_a_large_project_takes_in_the_standalone_copies() -> None:
    families = build_script().families
    template = [f'metric {i}' for i in range(7)]
    projects = {
        'big/repo': marks(*template, *[f'own {i}' for i in range(90)], same=7, tag='big'),
        'small/copy': marks(*template),
        'small/other-copy': marks(*template),
    }
    family = families(projects, ['big/repo', 'small/copy', 'small/other-copy'])
    assert {family[n] for n in projects} == {'big/repo'}
    # The other way round, the standalone copy is the better starred and the large project joins it.
    family = families(projects, ['small/copy', 'big/repo', 'small/other-copy'])
    assert {family[n] for n in projects} == {'small/copy'}


def test_a_project_is_not_a_copy_of_one_much_smaller_than_itself() -> None:
    families = build_script().families
    # The marks as the atlas holds them: a concept and a fingerprint, with no column.
    generic = {('order count', 'generic', ''), ('payment value', 'generic', '')}

    def plain(own: int, tag: str) -> set[tuple[str, str, str]]:
        return generic | {(f'{tag} {i}', f'{tag} fp {i}', '') for i in range(own)}

    projects = {
        # Two concepts with formulas that every project has...
        'small/leader': plain(0, 'small'),
        # ...inside a project of twenty-one: not a copy of it.
        'large/project': plain(19, 'large'),
        'mid/project': plain(9, 'mid'),
    }
    order = ['small/leader', 'large/project', 'mid/project']
    assert families(projects, order) == {n: n for n in order}
    # Nor is the large one the leader of the small one.
    order = ['large/project', 'mid/project', 'small/leader']
    assert families(projects, order) == {n: n for n in order}


def test_projects_that_share_only_counts_of_rows_are_independent() -> None:
    families = build_script().families
    counts = ['order count', 'seller count', 'product count']

    def project(own: int, tag: str) -> set[tuple[str, str, str]]:
        shared = {(c, 'count rows', '') for c in counts}
        return shared | {(f'{tag} {i}', f'{tag} fp {i}', '') for i in range(own)}

    # Three of eleven shared names, with the formula every project has, and a few other holders of them.
    projects = {
        'a/one': project(13, 'a'),
        'b/two': project(8, 'b'),
        **{f'c/{i}': project(2, f'c{i}') for i in range(5)},
        # Every project has these three; one that has nothing else is no copy of any.
        **{f'e/{i}': project(1, f'e{i}') for i in range(45)},
        # Nothing but the three counts.
        'd/bare': project(0, 'd'),
    }
    family = families(projects, sorted(projects))
    assert family == {n: n for n in projects}


def test_a_copy_of_a_small_template_is_one_family_by_the_atlas_alone() -> None:
    families = build_script().families
    template = [f'metric {i}' for i in range(3)]

    def plain(*names: str) -> set[tuple[str, str, str]]:
        return {(n, f'fp {n}', '') for n in names}

    projects = {
        'o/template': plain(*template),
        'o/copy': plain(*template),
        'p/pair': plain('pair a', 'pair b'),
        'p/pair-copy': plain('pair a', 'pair b'),
        'o/other': plain('something', 'else'),
    }
    family = families(projects, ['o/template', 'o/copy', 'p/pair', 'p/pair-copy', 'o/other'])
    assert family['o/copy'] == 'o/template'
    assert family['p/pair-copy'] == 'p/pair'
    assert family['o/other'] == 'o/other'
    assert family['p/pair'] == 'p/pair'


def test_a_copyright_line_names_a_holder_and_not_a_placeholder() -> None:
    lines = build_script().copyright_lines
    assert lines('MIT License\n\nCopyright (c) 2020 Ada Lovelace\n') == ['Copyright (c) 2020 Ada Lovelace']
    for placeholder in (
        'Copyright (c) <YOUR FULL NAME>',
        'Copyright (c) YOUR FULL NAME',
        'Copyright (c) 2021 [name of copyright owner]',
        'Copyright (c) <year> <copyright holders>',
    ):
        assert lines(placeholder) == [], placeholder


def test_the_notice_of_every_apache_source_is_shipped_with_its_licence() -> None:
    notices = (ROOT / 'licenses' / 'atlas-sources-notices.txt').read_text(encoding='utf-8')
    apache = [p for p in shipped()['projects'] if p['l'] == 'Apache-2.0']
    assert apache
    rule = '=' * 100
    listed = set(
        re.findall(rf'^{rule}\n(https://github\.com/\S+) at [0-9a-f]{{12}}\n{rule}$', notices, re.MULTILINE)
    )
    assert listed <= {p['u'] for p in apache}
    assert len(listed) >= 1, 'a source with a NOTICE file is listed with it'


def test_no_project_of_the_shipped_atlas_is_a_copy_of_another_by_what_the_atlas_holds() -> None:
    # The build reads copies by every definition a project has; what is kept must hold no more of them
    # when it is read again by the definitions it kept, with the columns the atlas does not carry.
    body = shipped()
    urls = [p['u'] for p in body['projects']]
    marks: dict[str, set[tuple[str, str, str]]] = {u: set() for u in urls}
    for concept in body['concepts']:
        for d in concept['d']:
            if d['i']:
                marks[urls[d['p']]].add((concept['k'], d['i'], ''))
    family = build_script().families(marks, urls)
    assert {u: leader for u, leader in family.items() if u != leader} == {}


def test_settling_drops_a_copy_that_only_the_atlas_shows() -> None:
    builder = build_script()

    def project(name: str) -> dict[str, str]:
        return {'u': f'https://github.com/{name}', 'c': 'c', 'l': 'MIT', 'd': ''}

    def definition(at: int, fingerprint: str) -> dict[str, Any]:
        return {'p': at, 'i': fingerprint}

    names = [f'metric{n}' for n in range(7)]
    concepts: list[dict[str, Any]] = [
        {
            'k': name,
            'd': [
                definition(0, name),
                definition(1, name),
                definition(2, f'other{n}'),
                definition(3, f'another{n}'),
            ],
        }
        for n, name in enumerate(names)
    ]
    # The second project holds the first's seven metrics, six of them as it defines them.
    concepts[6]['d'][1] = definition(1, 'changed')
    listed = [project(name) for name in ('a/a', 'b/b', 'c/c', 'd/d')]
    projects, kept, copies = builder.settle(listed, concepts)
    assert [p['u'] for p in projects] == [f'https://github.com/{n}' for n in ('a/a', 'c/c', 'd/d')]
    assert copies == {'https://github.com/a/a': ['https://github.com/b/b']}
    # The concepts that three projects still define stay, and point at the projects that are left.
    assert len(kept) == 7
    assert all(sorted(d['p'] for d in c['d']) == [0, 1, 2] for c in kept)
