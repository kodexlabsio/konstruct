"""Times the world's facts (konstruct/semantics/world_facts.py and its Rust core, src/facts/) on a
generated project of ``--models`` models, each with an entity and a measure (the project of
tests/test_scale.py): the digests of every column's composed formula, the world of the graph
(``world_of``, with and without the texts of formulas), and the comparison of that world with one in which a tenth of the metrics changed,
a tenth were renamed, and some were added and removed (``world_diff``). Each is the median of
``--repeat`` runs of CPU time, in milliseconds.

``--old FILE`` times the module as an earlier commit has it, to put beside the present one:

    git show 6aa3f44:konstruct/semantics/world_facts.py > /tmp/old_world_facts.py
    uv run .kodex/scripts/world_facts_benchmark.py --models 500 --old /tmp/old_world_facts.py

Usage:
    uv run .kodex/scripts/world_facts_benchmark.py                 # 20 models and 2000
    uv run .kodex/scripts/world_facts_benchmark.py --example       # examples/jaffle_shop
    uv run .kodex/scripts/world_facts_benchmark.py --models 300 --repeat 7
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import Project  # noqa: E402
from konstruct.core.graph import Graph  # noqa: E402
from konstruct.semantics import world_facts  # noqa: E402
from konstruct.semantics.ontology import derive  # noqa: E402
from tests.test_scale import give_entities, make_project  # noqa: E402


def load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location('old_world_facts', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules['old_world_facts'] = module
    spec.loader.exec_module(module)
    return module


def median_ms(run: Any, repeat: int) -> float:
    times = []
    for _ in range(repeat):
        started = time.process_time()
        run()
        times.append(1000 * (time.process_time() - started))
    return statistics.median(times)


def changed(world: Any) -> Any:
    """``world`` with a tenth of its metrics changed, a tenth renamed, some removed and some added."""
    data = copy.deepcopy(world.to_dict())
    names = sorted(data['metrics'])
    for index, name in enumerate(names):
        facts = data['metrics'][name]
        if index % 10 == 0:
            facts['formula'] = f'{facts["formula"]} + 1'
        elif index % 10 == 1:
            data['metrics'][f'{name} renamed'] = data['metrics'].pop(name)
            data['metrics'][f'{name} renamed']['name'] = f'{name} renamed'
        elif index % 10 == 2:
            del data['metrics'][name]
        elif index % 10 == 3:
            data['metrics'][f'{name} new'] = {**facts, 'name': f'{name} new', 'columns': ['new.' + name]}
    for index, name in enumerate(sorted(data['entities'])):
        if index % 20 == 0:
            data['entities'][name]['description'] = 'changed'
    return type(world).from_dict(data)


def generated(models: int) -> tuple[Graph, Path]:
    """The project of ``models`` models of tests/test_scale.py, built, with an entity and a measure
    in each model."""
    root = Path(tempfile.mkdtemp()) / 'big'
    make_project(root, models=models)
    graph: Graph = Project(root).build(run_dbt=False, warehouses=False).graph
    give_entities(graph)
    return graph, root


def example() -> tuple[Graph, Path]:
    """examples/jaffle_shop, built from its files."""
    root = Path(tempfile.mkdtemp()) / 'jaffle_shop'
    shutil.copytree(ROOT / 'examples' / 'jaffle_shop', root, ignore=shutil.ignore_patterns('target', 'logs'))
    return Project(root).build(run_dbt=False, warehouses=False).graph, root


def measure(
    graph: Graph, root: Path, repeat: int, old: ModuleType | None, name: str
) -> list[tuple[str, float, float | None]]:
    ontology = derive(graph)
    columns = [n for n in graph.nodes.values() if n.kind == 'column']
    rows: list[tuple[str, float, float | None]] = []

    def digests(module: ModuleType) -> Any:
        def run() -> None:
            formulas = module.Formulas(graph)
            for column in columns:
                formulas.digest(column)

        return run

    def world(module: ModuleType) -> Any:
        return lambda: module.world_of(graph, ontology, root)

    def world_without_texts(module: ModuleType) -> Any:
        return lambda: module.world_of(graph, ontology, root, every=False)

    now = world_facts.world_of(graph, ontology, root)
    other = changed(now)
    assert world_facts.world_diff(now, other), 'the changed world differs'

    def diff(module: ModuleType) -> Any:
        a, b = module.World.from_dict(now.to_dict()), module.World.from_dict(other.to_dict())
        return lambda: module.world_diff(a, b)

    label = f'{name}: {len(columns)} columns, {len(now.entities)} entities, {len(now.metrics)} metrics'
    for what, make in (
        ('digest of every column', digests),
        ('world_of', world),
        ('world_of without formula texts (every=False)', world_without_texts),
        ('world_diff', diff),
    ):
        new = median_ms(make(world_facts), repeat)
        was = median_ms(make(old), repeat) if old is not None else None
        rows.append((f'{label}: {what}', new, was))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('--models', type=int, action='append', help='models in the project (repeatable)')
    parser.add_argument('--example', action='store_true', help='examples/jaffle_shop as well')
    parser.add_argument('--repeat', type=int, default=5)
    parser.add_argument('--old', type=Path, help="an earlier commit's world_facts.py to time as well")
    args = parser.parse_args()
    old = load(args.old) if args.old else None
    print('| Run | Now (ms) | Before (ms) |\n|---|---:|---:|')
    worlds = [('examples/jaffle_shop', *example())] if args.example else []
    for models in args.models or ([] if args.example else [20, 2000]):
        worlds.append((f'{models} models', *generated(models)))
    for name, graph, root in worlds:
        for row, new, was in measure(graph, root, args.repeat, old, name):
            print(f'| {row} | {new:.1f} | {"" if was is None else f"{was:.1f}"} |')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
