"""Measure how Konstruct reads Data Factory pipelines and SSIS packages.

It generates repositories from the fixtures in tests/fixtures (every pipeline, with its data flow
and datasets, or every package, under a new name) and reports the median of each step over several
runs:

* reading: the plan of every file, from its text, by the native core;
* the build: discovery, reading, and applying every plan to the graph.

Usage:
    uv run .kodex/scripts/microsoft_benchmark.py        # 500 pipelines and 500 packages
    uv run .kodex/scripts/microsoft_benchmark.py 100
"""

from __future__ import annotations

import argparse
import re
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import __version__  # noqa: E402
from konstruct.engine.build import Builder  # noqa: E402
from konstruct.engine.config import discover_adf_files, discover_ssis_files, load_config  # noqa: E402
from konstruct.inputs import adf, ssis  # noqa: E402

FIXTURES = ROOT / 'tests' / 'fixtures'
REPEAT = 5
RENAMED = ('DailyLoad', 'SalesFlow', 'StagingOrders', 'RawCustomers', 'MartSales', 'OrdersLandingCsv')


def median_of(function: Callable[[], Any]) -> tuple[float, Any]:
    times = []
    result = None
    for _ in range(REPEAT):
        started = time.perf_counter()
        result = function()
        times.append(time.perf_counter() - started)
    return statistics.median(times), result


def make_factory(root: Path, count: int) -> None:
    source = FIXTURES / 'adf_factory'
    for path in source.rglob('*.json'):
        relative = path.relative_to(source)
        text = path.read_text(encoding='utf-8')
        if path.parent.name == 'linkedService' or path.parent.name == 'trigger':
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8')
            continue
        for index in range(count):
            renamed = re.sub('|'.join(RENAMED), lambda m, i=index: f'{m[0]}{i}', text)
            name = re.sub('|'.join(RENAMED), lambda m, i=index: f'{m[0]}{i}', path.stem)
            target = root / relative.parent / f'{name}.json'
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(renamed, encoding='utf-8')


def make_project(root: Path, count: int) -> None:
    source = FIXTURES / 'ssis_project'
    text = (source / 'LoadSales.dtsx').read_text(encoding='utf-8')
    for index in range(count):
        renamed = text.replace('LoadSales', f'LoadSales{index}')
        (root / f'LoadSales{index}.dtsx').write_text(renamed, encoding='utf-8')
    for name in ('Sales.dtproj', 'Warehouse.conmgr'):
        (root / name).write_bytes((source / name).read_bytes())


def read_all(function: Callable[[list[tuple[str, str]]], Any], files: list[Path]) -> Any:
    return function([(path.name, path.read_text(encoding='utf-8')) for path in files])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument('count', nargs='?', type=int, default=500, help='pipelines and packages (500)')
    count = parser.parse_args().count
    with tempfile.TemporaryDirectory(prefix='konstruct-microsoft-') as directory:
        factory, project = Path(directory) / 'factory', Path(directory) / 'project'
        factory.mkdir()
        project.mkdir()
        make_factory(factory, count)
        make_project(project, count)
        factory_files = discover_adf_files(load_config(factory))
        package_files = [p for p in discover_ssis_files(load_config(project)) if p.suffix == '.dtsx']
        reading_factory, plan = median_of(lambda: read_all(adf.read, factory_files))
        reading_packages, packages = median_of(lambda: read_all(ssis.read, package_files))
        building_factory, _ = median_of(lambda: Builder(load_config(factory), update=False).run())
        building_packages, _ = median_of(lambda: Builder(load_config(project), update=False).run())
    pipelines, activities = len(plan['pipelines']), sum(len(p['tasks']) for p in plan['pipelines'])
    tasks = sum(len(p['tasks']) for p in packages['pipelines'])
    print(f'konstruct {__version__}, Python {sys.version.split()[0]}\n')
    print('| Input | Files | Reading | Per second | Build | Per second |')
    print('|---|---:|---:|---:|---:|---:|')
    print(
        f'| Pipelines | {len(factory_files):,} | {reading_factory:.3f} s | {pipelines / reading_factory:,.0f} '
        f'| {building_factory:.3f} s | {pipelines / building_factory:,.0f} |'
    )
    print(
        f'| Packages | {len(package_files):,} | {reading_packages:.3f} s '
        f'| {len(package_files) / reading_packages:,.0f} | {building_packages:.3f} s '
        f'| {len(package_files) / building_packages:,.0f} |'
    )
    print(f'\n{pipelines:,} pipelines ({activities:,} activities) and {tasks:,} package tasks read.')


if __name__ == '__main__':
    main()
