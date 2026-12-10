"""Build the definition atlas (konstruct/semantics/atlas/atlas.json.gz) from public dbt projects.

A contributor script, not shipped behaviour. It finds public dbt projects on GitHub through the REST
API (``gh api``), keeps those under a permissive licence, builds each with Konstruct's own bounded
GitHub fetch (a blobless shallow clone; nothing from the repository runs), reads the features of
every metric and measure (:func:`konstruct.analysis.atlas.definitions`) and writes the atlas and
the licence files. No SQL text is kept, only structure: the aggregation, the conditions in a
normalised form (a column named by its words, a literal value), the grain and a fingerprint (see
:mod:`konstruct.analysis.atlas`). The licence of each repository is read at the commit that was built;
a repository whose licence text cannot be captured, with its copyright line, is left out.

Stages, each resumable from the work directory:

    discover  find candidates by topic and their licences -> WORK/candidates.json
    find      add the repositories that hold a dbt_project.yml -> WORK/candidates.json
    extract   build each and read its definitions         -> WORK/records/OWNER__REPO.json
    licences  capture each licence text at its commit     -> WORK/licences.json
    settle    read the atlas and its sources as the files hold them and drop the copies
              the atlas itself shows            -> atlas and licences
    assemble  group the records by concept and write      -> the atlas and the licence files

Usage:
    uv run .kodex/scripts/build_atlas.py discover --work /var/tmp/atlas-work
    uv run .kodex/scripts/build_atlas.py find --work /var/tmp/atlas-work
    uv run .kodex/scripts/build_atlas.py extract --work /var/tmp/atlas-work --workers 3
    uv run .kodex/scripts/build_atlas.py licences --work /var/tmp/atlas-work
    uv run .kodex/scripts/build_atlas.py assemble --work /var/tmp/atlas-work
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
ATLAS = ROOT / 'konstruct' / 'semantics' / 'atlas' / 'atlas.json.gz'
SOURCES = ROOT / 'licenses' / 'atlas-sources.txt'
TEXTS = ROOT / 'licenses' / 'atlas-sources-licences.txt'
APACHE = ROOT / 'licenses' / 'atlas-sources-apache-2.0.txt'
NOTICES = ROOT / 'licenses' / 'atlas-sources-notices.txt'
LICENCES = {
    'MIT': 'MIT',
    'Apache-2.0': 'Apache-2.0',
    'BSD-3-Clause': 'BSD-3-Clause',
}
SEARCHES = [
    'topic:dbt',
    'topic:dbt-core',
    'topic:dbt-project',
    'topic:analytics-engineering',
    'topic:data-warehouse',
    'topic:dbt-snowflake',
    'topic:dbt-bigquery',
    'topic:dbt-duckdb',
    'topic:dbt-postgres',
    'topic:data-modeling',
    'dbt in:name',
    'dbt project in:description',
    'dbt models in:readme',
]
PER_PROJECT = 900
MIN_PROJECTS = 3
SHARED = 6
FLOOR = 2
IDENTICAL = 3
CONTAINED = 0.5
"""A project is of the template family of an earlier, better starred project when they define the same
concepts and define them the same way. Each definition is a mark: its concept, its formula's
fingerprint and the column it is read at (``customers.customer_lifetime_value``). Two projects are
of one family when they share at least ``min(SHARED, n)`` concepts (never fewer than ``FLOOR``),
where n is the smaller project's, which are at least ``CONTAINED`` of each of the two (a project is
never a copy of one much smaller than itself, nor the other way round); at least
``min(IDENTICAL, n)`` of their marks are identical, and they are at least half of the shared
concepts. A copy of a template (a course's or a starter's), whole, inside a larger project or
altered, keeps the names, columns and most of the formulas of its metrics, which two independent
projects that track the same KPIs do not. A template inside a large project takes in the standalone
copies of it, as the other way round, where three of its metrics are read at the same columns (which only a
build knows) by the same formulas; a few concepts that projects happen to share, each with another
column or formula, are not a copy."""
COMMON = 40
"""A mark that more projects than this have is what every project has (a revenue summed from an amount),
and is no evidence of a copy."""
MAX_WORDS = 5
COPIED = '    not counted, a copy of its template: '
"""The most words of a concept's name: a longer one is a column that is not a metric's name."""
SIZES = [
    0,
    200,
    300,
    400,
    500,
    600,
    700,
    800,
    900,
    1000,
    1200,
    1400,
    1700,
    2000,
    2500,
    3000,
    4000,
    6000,
    10000,
]
"""The byte sizes that split the search for ``dbt_project.yml`` files: one query returns at most 1000."""


def gh(path: str, **params: Any) -> Any:
    """A GET on GitHub's REST API, with a pause when the rate limit asks for one."""
    command = ['gh', 'api', '-X', 'GET', path]
    for key, value in params.items():
        command += ['-f', f'{key}={value}']
    for attempt in range(4):
        done = subprocess.run(command, capture_output=True, text=True, timeout=120)
        if done.returncode == 0:
            return json.loads(done.stdout)
        if 'rate limit' in done.stderr.lower() or 'secondary' in done.stderr.lower():
            time.sleep(30 * (attempt + 1))
            continue
        return None
    return None


def _keep(row: dict[str, Any], found: dict[str, dict[str, Any]]) -> None:
    spdx = (row.get('license') or {}).get('spdx_id')
    if spdx in LICENCES and not row.get('archived') and not row.get('fork'):
        found[row['full_name']] = {
            'licence': LICENCES[spdx],
            'stars': row['stargazers_count'],
            'size': row['size'],
        }


def discover(work: Path) -> None:
    found: dict[str, dict[str, Any]] = {}
    path = work / 'candidates.json'
    if path.exists():
        found = json.loads(path.read_text())
    for term in SEARCHES:
        for licence in LICENCES:
            for stars in ('>=20', '5..19', '1..4', '0'):
                for page in (1, 2, 3):
                    items = gh(
                        'search/repositories',
                        q=f'{term} license:{licence.lower()} stars:{stars} fork:false',
                        per_page=100,
                        page=page,
                        sort='stars',
                    )
                    time.sleep(2.2)
                    rows = (items or {}).get('items') or []
                    for row in rows:
                        _keep(row, found)
                    if len(rows) < 100:
                        break
                print(f'{term} {licence} {stars}: {len(found)}', flush=True)
                path.write_text(json.dumps(found, indent=1))
    path.write_text(json.dumps(found, indent=1))
    print(f'{len(found)} candidates')


def find(work: Path) -> None:
    """Repositories that hold a dbt project whatever their topics say: found by the file, then looked
    up (in batches, by repository search, which gives each one's licence and stars) and added to the
    candidates."""
    path = work / 'candidates.json'
    found: dict[str, dict[str, Any]] = json.loads(path.read_text()) if path.exists() else {}
    listed = work / 'with-dbt-project.json'
    unknown: set[str] = set(json.loads(listed.read_text())) if listed.exists() else set()
    if not unknown:
        for low, high in zip(SIZES, [*SIZES[1:], 100000], strict=True):
            for page in range(1, 11):
                items = gh(
                    'search/code', q=f'filename:dbt_project.yml size:{low}..{high}', per_page=100, page=page
                )
                time.sleep(6.5)
                rows = (items or {}).get('items') or []
                unknown |= {r['repository']['full_name'] for r in rows}
                if len(rows) < 100:
                    break
            print(f'dbt_project.yml {low}..{high}: {len(unknown)} repositories', flush=True)
        listed.write_text(json.dumps(sorted(unknown)))
    todo = sorted(unknown - set(found))
    for start in range(0, len(todo), 25):
        batch = todo[start : start + 25]
        items = gh('search/repositories', q=' '.join(f'repo:{n}' for n in batch), per_page=100)
        time.sleep(2.2)
        for row in (items or {}).get('items') or []:
            _keep(row, found)
        print(f'{start + len(batch)} of {len(todo)} looked up: {len(found)} candidates', flush=True)
        path.write_text(json.dumps(found, indent=1))
    print(f'{len(found)} candidates')


def one(name: str, licence: str) -> dict[str, Any]:
    """The worker: build ``name`` and print its record as JSON. Run in its own process."""
    from konstruct.analysis.atlas import definitions
    from konstruct.engine.build import build
    from konstruct.engine.config import load_config
    from konstruct.interfaces import github
    from konstruct.interfaces.project import Project

    repository = github.parse(name)
    assert repository is not None
    out = Path(os.environ['ATLAS_OUT'])
    with (
        github.time_limit(github.TIMEOUT, name),
        github.fetch(repository, timeout=github.TIMEOUT) as checkout,
    ):
        config = load_config(checkout.root, out, trusted=False)
        config.override(
            run_dbt=False, warehouses=False, dialect=None, plugins=False, packages=True, vars=None
        )
        build(config, conflicts=False)
        project = Project(checkout.root, out_dir=out, plugins=False)
        rows = list(definitions(project.graph, project.metric().metrics))[:PER_PROJECT]
        return {
            'name': name,
            'licence': licence,
            'commit': checkout.commit,
            'directory': checkout.project,
            'definitions': rows,
        }


def extract(work: Path, workers: int, limit: int | None) -> None:
    records = work / 'records'
    records.mkdir(parents=True, exist_ok=True)
    (work / 'tmp').mkdir(exist_ok=True)
    found: dict[str, dict[str, Any]] = json.loads((work / 'candidates.json').read_text())
    names = [n for n, _ in sorted(found.items(), key=lambda kv: -kv[1]['stars'])]
    todo = [n for n in names if not (records / f'{n.replace("/", "__")}.json').exists()]
    if limit:
        todo = todo[:limit]

    def run(name: str) -> None:
        target = records / f'{name.replace("/", "__")}.json'
        out = work / 'tmp' / name.replace('/', '__')
        env = {**os.environ, 'TMPDIR': str(work / 'tmp'), 'ATLAS_OUT': str(out)}
        started = time.time()
        try:
            done = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), 'worker', name, found[name]['licence']],
                capture_output=True,
                text=True,
                timeout=900,
                env=env,
            )
            text = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ''
            record = json.loads(text) if done.returncode == 0 and text.startswith('{') else None
            error = None if record else (done.stderr.strip().splitlines() or ['failed'])[-1][:200]
        except Exception as caught:
            record, error = None, f'{type(caught).__name__}: {caught}'[:200]
        target.write_text(json.dumps(record if record else {'name': name, 'error': error}))
        count = len(record['definitions']) if record else 0
        print(f'{name}: {count} definitions in {time.time() - started:.0f}s {error or ""}', flush=True)
        subprocess.run(['rm', '-rf', str(out)], check=False)

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(run, todo))


COPYRIGHT = re.compile(r'^\s*(?:copyright\s+(?:\(c\)\s*)?|\u00a9\s*|\(c\)\s+)(?:\d{4}|[A-Z])', re.IGNORECASE)
NOT_A_HOLDER = re.compile(
    r'\b(notice|licen[cs]e|owner|holders?|must|work|source|your|name of|yyyy)\b|[\[\]<>{}]',
    re.IGNORECASE,
)


def copyright_lines(text: str) -> list[str]:
    """The lines of a licence text that name who holds the copyright (``Copyright (c) 2020 A Name``),
    not the licence's own sentences about copyright notices."""
    lines = (' '.join(x.split()) for x in text.splitlines() if COPYRIGHT.match(x))
    return [x for x in lines if not NOT_A_HOLDER.search(x)][:6]


LICENCE_FILE = re.compile(r'^(licen[cs]e|copying|unlicense)(\.(md|txt|rst|markdown))?$', re.IGNORECASE)
MARKS = {
    'MIT': ('permission is hereby granted, free of charge',),
    'Apache-2.0': ('apache license', 'version 2.0'),
    'BSD-3-Clause': ('redistribution and use in source and binary forms', 'neither the name'),
}
NOTICE_FILE = re.compile(r'^notice(\.(md|txt|rst|markdown))?$', re.IGNORECASE)


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ['git', '-C', str(repo), *args], capture_output=True, text=True, timeout=180, check=True
    )
    return done.stdout


def files_of(name: str, commit: str, scratch: Path) -> tuple[str, str]:
    """The licence file and, if there is one, the NOTICE file at the root of ``name`` at ``commit``,
    from git's objects (the repository's REST licence endpoint is not what was built). A repository
    whose licence cannot be read, or whose NOTICE exists and cannot be, gives no licence text."""
    repo = scratch / name.replace('/', '__')
    try:
        subprocess.run(['git', 'init', '-q', str(repo)], check=True, capture_output=True, timeout=60)
        url = f'https://github.com/{name}.git'
        _git(repo, 'fetch', '-q', '--depth', '1', '--filter=blob:none', url, commit)
        names = _git(repo, 'ls-tree', '--name-only', 'FETCH_HEAD').splitlines()

        def shown(pattern: re.Pattern[str]) -> str:
            files = sorted(f for f in names if pattern.match(f))
            text = _git(repo, 'show', f'FETCH_HEAD:{files[0]}') if files else ''
            return '\n'.join(x.rstrip() for x in text.replace('\r\n', '\n').strip().splitlines())

        return shown(LICENCE_FILE), shown(NOTICE_FILE)
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError):
        return '', ''
    finally:
        subprocess.run(['rm', '-rf', str(repo)], check=False)


def _licence(record: dict[str, Any], scratch: Path) -> dict[str, Any]:
    text, notice = files_of(record['name'], record['commit'], scratch)
    spdx = record['licence']
    lines = copyright_lines(text)
    said = all(m in ' '.join(text.lower().split()) for m in MARKS.get(spdx, ('\0',)))
    # A copyright line is not asked of Apache-2.0, whose text names no holder; its NOTICE, if any, is kept.
    if text and said and (spdx == 'Apache-2.0' or lines):
        return {
            'licence': spdx,
            'text': text,
            'copyright': lines,
            'notice': notice if spdx == 'Apache-2.0' else '',
        }
    return {'dropped': f'{spdx}: licence text not captured or not the licence listed'}


def licences(work: Path, workers: int) -> None:
    """Read each extracted repository's licence file at the commit built and keep it only when its
    text is the licence the repository is listed under and, outside Apache-2.0, carries a copyright
    line: a repository whose licence text cannot be captured is left out."""
    found: dict[str, Any] = {}
    path = work / 'licences.json'
    if path.exists():
        found = json.loads(path.read_text())
    scratch = work / 'tmp'
    scratch.mkdir(exist_ok=True)
    records = [json.loads(f.read_text()) for f in sorted((work / 'records').glob('*.json'))]
    todo = [r for r in records if r.get('definitions') and r['name'] not in found]
    lock = threading.Lock()

    def run(record: dict[str, Any]) -> None:
        held = _licence(record, scratch)
        with lock:
            found[record['name']] = held
            path.write_text(json.dumps(found))
        print(f'{record["name"]}: {"kept" if "text" in held else "dropped"} {record["licence"]}', flush=True)

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(run, todo))
    print(f'{sum("text" in v for v in found.values())} of {len(found)} licences captured')


def families(marks: dict[str, set[tuple[str, str, str]]], order: list[str]) -> dict[str, str]:
    """The template family of each project, from its marks (a concept, a fingerprint, a column): the first
    project, in ``order`` (best starred first), that it is a copy of (see ``SHARED``), or itself. A
    project joins the family of the first project that fits and never one of its members, so a chain
    of overlaps does not join families."""
    names = {p: {mark[0] for mark in found} for p, found in marks.items()}
    held = Counter(mark for found in marks.values() for mark in found)
    leaders: list[str] = []
    family: dict[str, str] = {}
    for project in order:
        for leader in leaders:
            shared = len(names[project] & names[leader])
            smaller = min(len(names[project]), len(names[leader]))
            larger = max(len(names[project]), len(names[leader]))
            # The marks that are not what every project has.
            same = len({m for m in marks[project] & marks[leader] if held[m] <= COMMON})
            same_columns = len({m for m in marks[project] & marks[leader] if m[2] and held[m] <= COMMON})
            # Three metrics read at the same columns by the same formulas are a template's, whatever else
            # the project holds; fewer are told by how much of both projects they are.
            if same_columns >= IDENTICAL or (
                shared >= max(FLOOR, min(SHARED, smaller))
                and shared >= CONTAINED * larger
                and same >= min(IDENTICAL, smaller)
                and 2 * same >= shared
            ):
                family[project] = leader
                break
        else:
            leaders.append(project)
            family[project] = project
    return family


def settle(
    projects: list[dict[str, Any]], concepts: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """The atlas as it would be read back: no project in it a copy of another by what the atlas itself
    holds. ``assemble`` clusters projects by every definition they have; a definition that no
    concept of three projects keeps is gone from the atlas, so a copy that showed too few shared names
    then shows enough now. Each project (``projects`` is best starred first) is tested against the
    earlier ones by its marks in the atlas, a member leaves, the concepts that fall below
    ``MIN_PROJECTS`` leave with it, and this repeats until no project is a copy of another. Returns
    the projects, the concepts, and for each project the projects of its template that were left out."""
    copies: dict[str, list[str]] = {}
    while True:
        marks: dict[str, set[tuple[str, str, str]]] = {p['u']: set() for p in projects}
        for concept in concepts:
            for d in concept['d']:
                if d['i']:
                    marks[projects[d['p']]['u']].add((concept['k'], d['i'], ''))
        family = families(marks, [p['u'] for p in projects])
        gone = {u for u, leader in family.items() if u != leader}
        if not gone:
            return projects, concepts, copies
        for u in gone:
            leader = family[u]
            copies.setdefault(leader, []).append(u)
            copies.setdefault(leader, []).extend(copies.pop(u, []))
        left = [
            {'k': c['k'], 'd': [d for d in c['d'] if projects[d['p']]['u'] not in gone]} for c in concepts
        ]
        left = [c for c in left if len({d['p'] for d in c['d']}) >= MIN_PROJECTS]
        used = sorted({d['p'] for c in left for d in c['d']})
        remap = {old: new for new, old in enumerate(used)}
        concepts = [{'k': c['k'], 'd': [{**d, 'p': remap[d['p']]} for d in c['d']]} for c in left]
        projects = [projects[i] for i in used]
        copies = {k: v for k, v in copies.items() if k not in gone}


def assemble(work: Path) -> None:
    from konstruct import _core
    from konstruct.analysis.atlas import NOT_DEFINED

    stars = {n: c['stars'] for n, c in json.loads((work / 'candidates.json').read_text()).items()}
    owned = json.loads((work / 'licences.json').read_text())
    for held in owned.values():
        if 'text' in held:
            held['copyright'] = copyright_lines(held['text'])
            if not held['copyright'] and held['licence'] != 'Apache-2.0':
                held.pop('text')
    loaded = [json.loads(p.read_text()) for p in (work / 'records').glob('*.json')]
    # Konstruct's own repository holds the example this atlas is tried on: no independent opinion.
    loaded = [
        r
        for r in loaded
        if r.get('definitions')
        and 'text' in owned.get(r['name'], {})
        and not r['name'].lower().startswith('kodexlabsio/')
    ]
    loaded.sort(key=lambda r: (-stars.get(r['name'], 0), r['name']))
    by_name: dict[str, dict[str, Any]] = {}
    for record in loaded:
        # What is no project's definition of a metric (a count of an entity's keys, a flag) and what is
        # not a measure at all (a dimension, a row-level column) is left out.
        rows = [r for r in record['definitions'] if r['s'] not in NOT_DEFINED and r['a'] != 'none']
        if rows and record['licence'] == owned[record['name']]['licence']:
            by_name[record['name']] = {**record, 'definitions': rows}
    family = families(
        {
            n: {
                (k, r['i'], r.get('col', ''))
                for r in v['definitions']
                if (k := _core.atlas_key(r['n'])) and r['i']
            }
            for n, v in by_name.items()
        },
        sorted(by_name, key=lambda n: (-stars.get(n, 0), n)),
    )
    projects: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    concepts: dict[str, list[dict[str, Any]]] = {}
    # By concept, the best-starred project of each family speaks for it; the others are its copies.
    speaker: dict[tuple[str, str], str] = {}
    for name in by_name:
        for row in by_name[name]['definitions']:
            key = _core.atlas_key(row['n'])
            if key and len(key.split()) <= MAX_WORDS:
                speaker.setdefault((key, family[name]), name)
    for name, record in by_name.items():
        for row in record['definitions']:
            key = _core.atlas_key(row['n'])
            if not key or len(key.split()) > MAX_WORDS or speaker[(key, family[name])] != name:
                continue
            if name not in index:
                index[name] = len(projects)
                projects.append(
                    {
                        'u': f'https://github.com/{name}',
                        'c': record['commit'],
                        'l': record['licence'],
                        'd': record['directory'] if record['directory'] != '.' else '',
                    }
                )
            # The column is evidence of a copy, not part of a definition.
            concepts.setdefault(key, []).append(
                {**{k: v for k, v in row.items() if k != 'col'}, 'p': index[name]}
            )
    # Fewer projects than src/atlas/model.rs MIN_PROJECTS cannot say what is usual and are not kept;
    # nor is a project none of whose metrics is one that enough projects define.
    concepts = {k: v for k, v in concepts.items() if len({d['p'] for d in v}) >= MIN_PROJECTS}
    used = sorted({d['p'] for v in concepts.values() for d in v})
    remap = {old: new for new, old in enumerate(used)}
    listed, rows, copies = settle(
        [projects[i] for i in used],
        [{'k': k, 'd': [{**d, 'p': remap[d['p']]} for d in v]} for k, v in sorted(concepts.items())],
    )
    # What each template family's leader stood for, by name, so the sources say what was not counted.
    for name, leader in family.items():
        if name != leader:
            copies.setdefault(f'https://github.com/{leader}', []).append(f'https://github.com/{name}')
    save(listed, rows, copies, owned)
    total = sum(len(c['d']) for c in rows)
    print(f'{len(by_name)} projects built and read in {len(set(family.values()))} families')
    print(f'{len(listed)} projects, {len(rows)} concepts, {total} definitions, {ATLAS.stat().st_size} bytes')


def save(
    listed: list[dict[str, Any]],
    concepts: list[dict[str, Any]],
    copies: dict[str, list[str]],
    owned: dict[str, Any],
) -> None:
    body = {'format': 1, 'built': date.today().isoformat(), 'projects': listed, 'concepts': concepts}
    ATLAS.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(body, separators=(',', ':'), sort_keys=True).encode()
    with gzip.GzipFile(ATLAS, 'wb', mtime=0) as handle:
        handle.write(data)
    write_licences(listed, owned, copies)


def reread() -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]], dict[str, Any]]:
    """The atlas and its sources as the files hold them, to settle without the corpus."""
    with gzip.open(ATLAS) as handle:
        body = json.loads(handle.read())
    rule = '=' * 100
    texts = {
        m[1]: m[3].rstrip('\n')
        for m in re.finditer(
            rf'{rule}\n(\S+) \((.+?)\) at \w+\n{rule}\n\n(.*?)(?=\n\n{rule}\n|\Z)', TEXTS.read_text(), re.S
        )
    }
    notices = {
        m[1]: m[2].rstrip('\n')
        for m in re.finditer(
            rf'{rule}\n(\S+) at \w+\n{rule}\n\n(.*?)(?=\n\n{rule}\n|\Z)', NOTICES.read_text(), re.S
        )
    }
    apache = APACHE.read_text().rstrip('\n')
    owned: dict[str, Any] = {}
    copies: dict[str, list[str]] = {}
    name = ''
    for line in SOURCES.read_text().splitlines():
        if line.startswith('https://'):
            url, licence, _ = line.split()
            name = url.removeprefix('https://github.com/')
            owned[name] = {
                'licence': licence,
                'copyright': [],
                'text': apache if licence == 'Apache-2.0' else texts[url],
            }
            if url in notices:
                owned[name]['notice'] = notices[url]
        elif line.startswith(COPIED):
            copies.setdefault(f'https://github.com/{name}', []).append(line.removeprefix(COPIED))
        elif line.startswith('    '):
            owned[name]['copyright'].append(line.strip())
    return body['projects'], body['concepts'], copies, owned


def settle_files() -> None:
    projects, concepts, copies, owned = reread()
    listed, rows, more = settle(projects, concepts)
    for leader, names in more.items():
        copies.setdefault(leader, []).extend(names)
    save(listed, rows, copies, owned)
    print(f'{len(projects)} projects settled into {len(listed)}: {len(projects) - len(listed)} were copies')


def write_licences(listed: list[dict[str, Any]], owned: dict[str, Any], copies: dict[str, list[str]]) -> None:
    """The sources list, with each copyright line, and the licence texts as the ontology packs keep
    theirs: every text but Apache-2.0 in full under its repository, Apache-2.0 once."""
    rule = '=' * 100
    lines = [
        'The definition atlas (konstruct/semantics/atlas/atlas.json.gz) holds the structure of metric',
        'definitions read from the public dbt projects below, each under the licence listed, at the',
        'commit listed, with the copyright lines its licence text names. It holds no SQL text of theirs:',
        'only the aggregation, the conditions in a normalised form (column names and literal values),',
        'the grain and a fingerprint. The licence texts are in atlas-sources-licences.txt, Apache-2.0 in',
        'atlas-sources-apache-2.0.txt, and the NOTICE files of the Apache-2.0 sources in',
        'atlas-sources-notices.txt.',
        '',
    ]
    texts: list[str] = []
    notices: list[str] = []
    apache: str | None = None
    # Trailing spaces are not part of a licence, and the repository's hooks remove them.
    owned = {
        n: {**h, 'text': '\n'.join(x.rstrip() for x in h['text'].splitlines())}
        for n, h in owned.items()
        if 'text' in h
    }
    for p in listed:
        name = p['u'].removeprefix('https://github.com/')
        held = owned[name]
        lines.append(f'{p["u"]}  {p["l"]}  {p["c"][:12]}')
        lines += [f'    {c}' for c in held['copyright']]
        lines += [f'{COPIED}{c}' for c in sorted(set(copies.get(p['u'], [])))]
        if p['l'] == 'Apache-2.0':
            apache = apache or held['text']
            if held.get('notice'):
                notices.append(f'{rule}\n{p["u"]} at {p["c"][:12]}\n{rule}\n\n{held["notice"]}')
        else:
            texts.append(f'{rule}\n{p["u"]} ({p["l"]}) at {p["c"][:12]}\n{rule}\n\n{held["text"]}')
    SOURCES.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    TEXTS.write_text(
        'The licences of the repositories the definition atlas is read from, other than those under the\n'
        'Apache License 2.0 (atlas-sources-apache-2.0.txt), as atlas-sources.txt lists them.\n\n'
        + '\n\n'.join(texts)
        + '\n',
        encoding='utf-8',
    )
    APACHE.write_text((apache or '') + '\n', encoding='utf-8')
    NOTICES.write_text(
        'The NOTICE files of the Apache-2.0 repositories the definition atlas is read from, at the commits\n'
        'atlas-sources.txt lists, as Apache-2.0 section 4(d) asks them to be reproduced.\n\n'
        + '\n\n'.join(notices)
        + '\n',
        encoding='utf-8',
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        'stage', choices=('discover', 'find', 'extract', 'licences', 'assemble', 'settle', 'worker')
    )
    parser.add_argument('extra', nargs='*')
    parser.add_argument('--work', type=Path, default=Path('/var/tmp/atlas-work'))
    parser.add_argument('--workers', type=int, default=3)
    parser.add_argument('--limit', type=int, default=None)
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    if args.stage == 'worker':
        print(json.dumps(one(args.extra[0], args.extra[1]), separators=(',', ':')))
    elif args.stage == 'licences':
        licences(args.work, max(1, args.workers))
    elif args.stage == 'find':
        find(args.work)
    elif args.stage == 'discover':
        discover(args.work)
    elif args.stage == 'extract':
        extract(args.work, max(1, args.workers), args.limit)
    elif args.stage == 'settle':
        settle_files()
    else:
        assemble(args.work)
    return 0


if __name__ == '__main__':
    sys.exit(main())
