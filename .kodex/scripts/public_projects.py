"""Write docs/guide/public-projects.md: what Konstruct finds in large public dbt projects.

The projects are listed in docs/guide/public-projects.txt. A ``project`` line names the repository,
the commit, the dbt project's directory in it and the project's name; the lines after it, each one
sentence written by hand, are ``about`` (what the project is), ``finding`` (what the build's first
finding is, read against the project's SQL), ``conflicts`` (what the first pairs ``konstruct
conflicts`` lists are), and the URLs of merged pull requests, each followed by what its change does.
A line starting with ``#`` is a comment.

For each project it fetches the commit alone into ``--work``, and in the dbt project's directory
runs ``konstruct build --no-warehouse --no-dbt`` (Konstruct reads the models from their files and
renders their Jinja in its sandbox; nothing from the repository runs), then ``konstruct conflicts``,
and ``konstruct review URL`` for each pull request. It writes the size of the graph, the build's
wall time, the first finding, the first line of the conflicts listing, the start of BRIEF.md and the
first line of each review, as Konstruct printed them. Regenerating the page needs network access;
building the documentation does not.

Usage:
    uv run .kodex/scripts/public_projects.py --work /tmp/public-projects
    uv run .kodex/scripts/public_projects.py --work DIR --projects LIST --out PAGE
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PROJECTS = ROOT / 'docs' / 'guide' / 'public-projects.txt'
PAGE = ROOT / 'docs' / 'guide' / 'public-projects.md'

REPOSITORY = re.compile(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)')
PULL = re.compile(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)')
SHA = re.compile(r'[0-9a-f]{40}')
BUILD = ('build', '--no-warehouse', '--no-dbt')
# The brief entries shown for a project, from the start of BRIEF.md.
BRIEF_ENTRIES = 2


@dataclass
class Project:
    """A project to build, with the sentences written about it."""

    url: str
    commit: str
    directory: str
    title: str
    about: str = ''
    finding: str = ''
    conflicts: str = ''
    pulls: list[tuple[str, str]] = field(default_factory=list)

    @property
    def repository(self) -> str:
        match = REPOSITORY.fullmatch(self.url)
        assert match
        return match.group(1)


@dataclass
class Measured:
    """What Konstruct printed and wrote for one project."""

    summary: dict[str, Any]
    seconds: float
    brief: str
    conflicts: str
    reviews: dict[str, str]


def parse(text: str) -> list[Project]:
    """The projects a list file names, each with its sentences and pull requests."""
    projects: list[Project] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        word, _, rest = line.partition(' ')
        rest = rest.strip()
        if word == 'project':
            parts = rest.split(' ', 3)
            if len(parts) < 4 or not REPOSITORY.fullmatch(parts[0]) or not SHA.fullmatch(parts[1]):
                raise ValueError(
                    f'line {number}: expected a repository URL, a full commit, a directory and a name'
                )
            projects.append(Project(parts[0], parts[1], parts[2], parts[3]))
            continue
        if not projects:
            raise ValueError(f'line {number}: {word} comes before any project')
        project = projects[-1]
        if not rest:
            raise ValueError(f'line {number}: {word} has no sentence')
        if word in ('about', 'finding', 'conflicts'):
            setattr(project, word, rest)
        elif (match := PULL.fullmatch(word)) and match.group(1) == project.repository:
            project.pulls.append((word, rest))
        else:
            raise ValueError(
                f'line {number}: expected about, finding, conflicts or a pull request of {project.url}'
            )
    if not projects:
        raise ValueError('the list names no project')
    for project in projects:
        missing = [k for k in ('about', 'finding', 'conflicts') if not getattr(project, k)]
        if missing:
            raise ValueError(f'{project.title}: no {", ".join(missing)} line')
    return projects


def brief_excerpt(text: str, entries: int = BRIEF_ENTRIES) -> str:
    """The first ``entries`` terms of a brief, each its heading and the lines under it."""
    kept: list[str] = []
    seen = 0
    for line in text.splitlines():
        if line.startswith('### '):
            seen += 1
            if seen > entries:
                break
        if seen:
            kept.append(line)
    return '\n'.join(kept).strip()


def brief_terms(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.startswith('### '))


def _fence(body: str) -> str:
    longest = max((len(m) for m in re.findall(r'`+', body)), default=0)
    return '`' * max(3, longest + 1)


def _block(body: str) -> list[str]:
    fence = _fence(body)
    return [f'{fence}text', body, fence, '']


def _count(value: int) -> str:
    return f'{value:,}'


def section(project: Project, measured: Measured) -> list[str]:
    """The page's section on one project."""
    summary = measured.summary
    nodes = summary.get('nodes') or {}
    edges = sum((summary.get('edges') or {}).values())
    lineage = summary.get('lineage') or {}
    covered, columns = lineage.get('covered', 0), lineage.get('columns', 0)
    share = f'{covered / columns:.0%}' if columns else 'none'
    terms = brief_terms(measured.brief)
    directory = '' if project.directory == '.' else f', in `{project.directory}`'
    lines = [
        f'## {project.title}',
        '',
        f'[{project.repository}]({project.url}) at '
        f'[`{project.commit[:12]}`]({project.url}/tree/{project.commit}){directory}. {project.about}',
        '',
        '| Models | Columns | Edges | Business terms | Columns with lineage | Build |',
        '|-------:|--------:|------:|---------------:|---------------------:|------:|',
        f'| {_count(nodes.get("model", 0))} | {_count(nodes.get("column", 0))} | {_count(edges)} '
        f'| {_count(nodes.get("term", 0))} | {_count(covered)} of {_count(columns)} ({share}) '
        f'| {measured.seconds:.1f} s |',
        '',
    ]
    findings = summary.get('findings') or []
    if findings:
        first = findings[0]
        printed = f'{first["kind"]}  {first["text"]}'
        lines += ['The build leads with:', '', *_block(f'$ konstruct {" ".join(BUILD)}\n...\n{printed}')]
    lines += [project.finding, '']
    lines += [*_block(f'$ konstruct conflicts\n{measured.conflicts}'), project.conflicts, '']
    if terms:
        lines += [
            f'BRIEF.md holds {terms} terms, {_count(len(measured.brief))} characters. Its first entries:',
            '',
            *_block(brief_excerpt(measured.brief)),
        ]
    else:
        lines += [
            'The project declares no business terms of its own (no semantic layer, `definitions.yml` or '
            'Ossie model), so BRIEF.md says so and holds none.',
            '',
        ]
    if project.pulls:
        lines += ['Reviews of merged pull requests, the first line of each:', '']
        for url, change in project.pulls:
            match = PULL.fullmatch(url)
            assert match
            name = f'{match.group(1)}#{match.group(2)}'
            lines += [
                f'[{name}]({url}): {change}',
                '',
                *_block(f'$ konstruct review {url}\n{measured.reviews[url]}'),
            ]
    return lines


def page(projects: list[Project], measured: dict[str, Measured], cpus: int | None) -> str:
    """The page: a summary table, then a section for each project."""
    lines = [
        '% Written by .kodex/scripts/public_projects.py from public-projects.txt; do not edit by hand.',
        '',
        '# Konstruct on public dbt projects',
        '',
        'This page shows what Konstruct finds when it builds large public dbt projects. Each finding '
        "below is read against the project's SQL.",
        '',
        "Each project is built at the commit named, in its dbt project's directory, with "
        f'`konstruct {" ".join(BUILD)}`. There is no warehouse and no `dbt deps`: Konstruct reads the '
        'models from their files and renders their Jinja in its sandbox, and nothing from the '
        'repository runs.',
        '',
        'A macro of a package that is not installed becomes a function call that keeps its arguments '
        '(see [Reading dbt projects](inputs-dbt.md#what-the-sandbox-renders)). A project whose staging '
        'models fill their columns with such a macro therefore has fewer columns with lineage.',
        '',
        'Each section shows, as Konstruct printed them:',
        '',
        '- the size of the graph;',
        '- what the build leads with;',
        '- the first line of `konstruct conflicts`;',
        '- the start of BRIEF.md;',
        '- the first line of `konstruct review` on merged pull requests.',
        '',
        '`uv run .kodex/scripts/public_projects.py --work DIR` fetches each commit and pull request '
        'again and rewrites this page. Build times are the wall time of one build with no earlier '
        f'output, on a machine with {cpus or "an unknown number of"} CPUs.',
        '',
        '| Project | Models | Columns | Business terms | Columns with lineage | Build |',
        '|---------|-------:|--------:|---------------:|---------------------:|------:|',
    ]
    for project in projects:
        summary = measured[project.url + project.directory].summary
        nodes = summary.get('nodes') or {}
        lineage = summary.get('lineage') or {}
        columns = lineage.get('columns', 0)
        share = f'{lineage.get("covered", 0) / columns:.0%}' if columns else 'none'
        anchor = re.sub(r'[^a-z0-9]+', '-', project.title.lower()).strip('-')
        lines.append(
            f'| [{project.title}](#{anchor}) | {_count(nodes.get("model", 0))} '
            f'| {_count(nodes.get("column", 0))} | {_count(nodes.get("term", 0))} | {share} '
            f'| {measured[project.url + project.directory].seconds:.1f} s |'
        )
    lines.append('')
    for project in projects:
        lines += section(project, measured[project.url + project.directory])
    return '\n'.join(lines).rstrip() + '\n'


def _run(command: list[str], cwd: Path, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def _konstruct() -> str:
    found = shutil.which('konstruct')
    if found is None:
        raise SystemExit('konstruct is not on PATH; run this with uv run')
    return found


def fetch(project: Project, work: Path) -> Path:
    """The project's commit alone, checked out in a folder of ``work``, without running anything
    from it."""
    checkout = work / project.repository.replace('/', '__')
    shutil.rmtree(checkout, ignore_errors=True)
    checkout.mkdir(parents=True)
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_LFS_SKIP_SMUDGE': '1'}
    for command in (
        ['git', 'init', '-q'],
        ['git', 'fetch', '-q', '--depth', '1', project.url, project.commit],
        ['git', '-c', 'core.hooksPath=/dev/null', 'checkout', '-q', 'FETCH_HEAD'],
    ):
        done = subprocess.run(command, cwd=checkout, capture_output=True, text=True, env=env, check=False)
        if done.returncode != 0:
            raise SystemExit(f'{" ".join(command)} failed for {project.url}:\n{done.stderr}')
    return checkout


def measure(project: Project, work: Path) -> Measured:
    """Build the project and run the commands the page shows."""
    konstruct = _konstruct()
    checkout = fetch(project, work)
    directory = checkout / project.directory
    started = time.perf_counter()
    built = _run([konstruct, *BUILD, '--json', '-q'], directory)
    seconds = time.perf_counter() - started
    if built.returncode != 0:
        raise SystemExit(f'konstruct build failed for {project.title}:\n{built.stderr}')
    summary = json.loads(built.stdout)
    brief = (directory / 'konstruct-out' / 'BRIEF.md').read_text(encoding='utf-8')
    listed = _run([konstruct, 'conflicts', '--no-build', '--no-write'], directory)
    reviews: dict[str, str] = {}
    for url, _ in project.pulls:
        with tempfile.TemporaryDirectory(prefix='konstruct-public-') as empty:
            done = _run([konstruct, 'review', url], Path(empty))
        if done.returncode != 0 or not done.stdout.strip():
            raise SystemExit(f'konstruct review {url} exited with {done.returncode}:\n{done.stderr}')
        reviews[url] = done.stdout.strip().splitlines()[0]
    shutil.rmtree(checkout, ignore_errors=True)
    return Measured(summary, seconds, brief, listed.stdout.strip().splitlines()[0], reviews)


def main(argv: list[str] | None = None, run: Callable[[Project, Path], Measured] = measure) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--work', type=Path, required=True, help='where each commit is fetched')
    parser.add_argument('--projects', type=Path, default=PROJECTS, help='the list of projects')
    parser.add_argument('--out', type=Path, default=PAGE, help='the page to write')
    args = parser.parse_args(argv)
    projects = parse(args.projects.read_text(encoding='utf-8'))
    measured: dict[str, Measured] = {}
    for project in projects:
        print(f'konstruct: measuring {project.title}', file=sys.stderr)
        measured[project.url + project.directory] = run(project, args.work)
    args.out.write_text(page(projects, measured, os.cpu_count()), encoding='utf-8')
    print(f'konstruct: wrote {args.out}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
