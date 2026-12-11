"""Measure Konstruct on generated dbt projects of increasing size.

Each project is the one tests/test_scale.py builds: models in layers, each joining two earlier
models through CTEs, with a manifest, a catalog and Airflow DAGs. For each size it records:

* a cold build (no cache), which parses every model and writes graph.json, REPORT.md and
  graph.html (including every column's composed formula);
* --update with nothing changed, and --update after editing one model in the middle;
* discovery: the time to find every input's files in the project, as a build does it, over one
  walk of the repository;
* the median time of an impact, a trace and an explain on the deepest model;
* the median time to render a large impact as text (``str()``, as a pipe gets it);
* the coding agent hook (`konstruct hook post-edit`) after an edit that changes nothing and after
  one that changes a model's filter, in a git repository of the project;
* the size of graph.json and graph.html;
* the questions the Rust core answers, on the graph as a command loads it: loading graph.json,
  the first impact and the first search (each also builds its index), then the median time of a
  search, a query, a path from the 11th model to the deepest and a describe of the deepest
  model, and one run of conflicts over every candidate column;
* ``Project.conform`` on a Snowflake semantic view with a table, two dimensions and a metric for
  each model: the read, the composition of every metric and the verdicts; and the gate's
  ``platform-definition-differs`` rule on the document recorded for two such views, whose metrics
  each conform to the other's;
* the formula identity test: translating every column's composed formula into the core's
  program, then fingerprinting all of them and grouping them by fingerprint;
* how long graph.html takes to show its overview and to draw its full lineage graph in headless
  Chromium, when Playwright's Chromium is installed;
* search by meaning: making its index on a loaded graph with no vectors.bin, in wall and CPU
  time (it uses several threads), the size of the vectors.bin it saves, and the median time of a
  search by meaning after it.

With ``--tables``, it measures conflicts and the gate on a repository of that many SQL tables with
the same five measures, each table reading its own source, so that every two tables conflict on
every measure (``make_measures`` in tests/test_scale.py): the CPU time of ``konstruct conflicts``
over every pair, and of the gate's checks after an edit to one measure of one table.

It also measures SQL over relations whose columns no warehouse or catalog lists: the median time
to analyse a chain of 20, 40 and 80 CTEs, each a ``SELECT *`` of the one before with a filter,
over a relation with unknown columns, selecting 20 of its columns at the end; and a cold build and
the best of three ``--update`` builds of a project of 400 SQL files with no warehouse. It times
statements that read one relation twice the same way, and both those and the chains also in CPU
time, the least of 25 runs (10 for a chain), which other work on the machine does not inflate.
It diffs a pull request that renames ten columns of a CSV file that 2,000 SQL files read, and one that
only changes a README. It builds 500 SQL files that each read a tracked CSV file by its path, in a repository that tracks
50,000 other files and in one that does not, and times the cold build of each.
On the largest size it builds the scale project again in a database whose name needs quotes
(``wh-1``) and in ``wh``, and times the cold build and, in CPU time, composing every column's
formula and the identity test of every formula in each.

For the dbt input it measures reading a manifest into a graph (``dbt.load``, with nothing rendered)
on the scale project, and, on a generated dbt project that dbt has only parsed (``dbt parse``, so
there is no compiled SQL and Konstruct renders the Jinja of every model itself), rendering every
model with the Jinja2 renderer kept in ``tests/jinja_oracle.py`` and with the renderer of the
core, and ``dbt.load`` with that rendering.

It also measures start-up: the CPU time of ``konstruct --help``, of ``konstruct status`` and of
``konstruct impact`` on a column on the largest project, each in a fresh process, and in the same way ``konstruct search`` with and
without ``--meaning``, which reads the saved vectors.bin.

With ``--yaml``, it measures YAML alone: the time to read the schema files of a project of that
many models (20 columns each, as the scale test builds them) with the core's reader
(``konstruct.core.yamlio.load``), with PyYAML's pure Python safe loader, and with libyaml's
(``CSafeLoader``), which is the fastest reader of YAML for Python besides the core. ``--old-yamlio
PATH`` adds a module to time as well: ``konstruct/core/yamlio.py`` as an earlier commit has it
(``git show d08c73d:konstruct/core/yamlio.py``), which read through PyYAML's pure Python loader.

With ``--oracles`` the dbt manifest reader and the Jinja renderer are the Python ones the Rust core
replaced (``tests/dbt_oracle.py`` and ``tests/jinja_oracle.py``), so that the same command measures
a build before and after that change.

Usage:
    uv run .kodex/scripts/benchmark.py                  # 100, 500, 1000 and 2000 models
    uv run .kodex/scripts/benchmark.py 2000 --oracles   # the same with the Python reader and Jinja2
    uv run .kodex/scripts/benchmark.py 300 3000 --json results.json
    uv run .kodex/scripts/benchmark.py --tables 100 400  # conflicts and the gate alone
    uv run .kodex/scripts/benchmark.py --yaml 2000       # the schema files of 2,000 models
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import orjson

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import Project, __version__  # noqa: E402
from konstruct.analysis import semantic  # noqa: E402
from konstruct.analysis.conflicts import find_conflicts  # noqa: E402
from konstruct.analysis.explain import Explainer  # noqa: E402
from konstruct.analysis.gate import gate  # noqa: E402
from konstruct.analysis.identity import Formulas  # noqa: E402
from konstruct.analysis.query import search  # noqa: E402
from konstruct.core import jsonio  # noqa: E402
from konstruct.core.graph import Graph  # noqa: E402
from konstruct.inputs import dbt  # noqa: E402
from konstruct.inputs.jinja import Renderer  # noqa: E402
from konstruct.interfaces import hook  # noqa: E402
from tests import jinja_oracle  # noqa: E402
from tests.conftest import dbt_executable  # noqa: E402
from tests.test_gate import git  # noqa: E402
from tests.test_jinja import write_dbt_project  # noqa: E402
from tests.test_scale import give_entities, make_measures, make_project  # noqa: E402

COLUMNS = 20
REPEAT = 5
CPU_REPEAT = 25
"""Runs of each query; its median is reported."""


def timed(func: Any, *args: Any, **kwargs: Any) -> tuple[float, Any]:
    started = time.perf_counter()
    result = func(*args, **kwargs)
    return time.perf_counter() - started, result


def least_cpu(func: Any, *args: Any, repeat: int = CPU_REPEAT) -> float:
    """The least CPU time of ``repeat`` runs of ``func``: what it costs, apart from what else the
    machine runs at the time."""
    best = float('inf')
    for _ in range(repeat):
        started = time.process_time()
        func(*args)
        best = min(best, time.process_time() - started)
    return best


def median_time(func: Any, *args: Any, repeat: int = REPEAT) -> float:
    times = []
    for _ in range(repeat):
        elapsed, _ = timed(func, *args)
        times.append(elapsed)
    return statistics.median(times)


def identity(graph: Graph) -> tuple[int, float, float]:
    """The formulas with an expression, the time to translate them, and the time to fingerprint
    and group them."""
    columns = [
        n for n in graph.nodes.values() if n.kind == 'column' and isinstance(n.attrs.get('expression'), str)
    ]
    started = time.perf_counter()
    formulas = Formulas(graph, fixed_key=True)
    definitions = [formulas.column(n) for n in columns]
    translated = time.perf_counter() - started
    started = time.perf_counter()
    groups: dict[str, list[str]] = {}
    for column, value in zip(columns, formulas.fingerprints(definitions), strict=True):
        groups.setdefault(value, []).append(column.id)
    return len(columns), translated, time.perf_counter() - started


def world_model(graph: Graph, models: int) -> dict[str, float]:
    """The world model's questions on ``graph`` once each model has an entity, a primary key on
    ``c00``, and a measure, a ``SUM`` around ``c02``: every metric (with a proposal from each
    model), one entity, how the middle model's entity relates to the 11th's, through the joins of
    the models that read them, and the middle model's measure compiled by a property of the 11th's."""
    from konstruct.analysis.compile import OntologyQuery, compile_query
    from konstruct.semantics import world
    from konstruct.semantics.ontology import derive

    give_entities(graph)
    ontology_s, ontology = timed(derive, graph)
    from konstruct.analysis.contract import check_contract
    from konstruct.outputs import odcs

    export_s, contracts = timed(odcs.export, graph, ontology, 'bench')
    check_s, checked = timed(check_contract, graph, contracts, ontology)
    assert not checked.findings, checked.findings[:3]
    last, eleventh = f'm{(models - 1) // 2:03}', f'm{min(10, models - 1):03}'
    metrics_s, found = timed(world.metrics, graph, None, ontology)
    named = f'{last}.c02'
    asked = OntologyQuery(named, by=[f'{eleventh}.c05'])
    compiled = compile_query(graph, asked, ontology=ontology)
    # A refusal returns early: the time is of SQL written across the joins, or it measures nothing.
    assert compiled.compiled and compiled.sql and len(compiled.path) > 1, compiled.refused
    return {
        'entities': len(ontology.entities),
        'relationships': len(ontology.relationships),
        'metrics': len(found.metrics),
        'ontology_s': round(ontology_s, 2),
        'odcs_contracts': checked.contracts,
        'odcs_export_s': round(export_s, 2),
        'odcs_check_s': round(check_s, 2),
        'metrics_s': round(metrics_s, 2),
        'metric_ms': round(1000 * median_time(world.metrics, graph, named, ontology), 1),
        'entity_ms': round(1000 * median_time(world.entity, graph, last, ontology), 1),
        'relate_ms': round(1000 * median_time(world.relate, graph, last, eleventh, ontology), 1),
        'relate_hops': len(world.relate(graph, last, eleventh, ontology).hops),
        'compile_ms': round(1000 * median_time(lambda: compile_query(graph, asked, ontology=ontology)), 1),
        'compile_hops': len(compiled.path),
    }


def conform_times(project: Project, root: Path, models: int) -> dict[str, float]:
    """``Project.conform`` on a Snowflake semantic view with a table, a primary key, three
    dimensions and a metric for each model, and on the same view with one metric of each table
    over two tables' columns: the read, the composition of every metric and the verdicts."""
    lines = ['CREATE OR REPLACE SEMANTIC VIEW bench', '  TABLES (']
    tables, dimensions, metrics = [], [], []
    for i in range(models):
        name = f'm{i:03}'
        relation = project.graph.nodes[f'model.big.{name}'].relation
        tables.append(f'    {name} AS {relation} PRIMARY KEY (c00)')
        dimensions += [f'    {name}.d{c} AS {name}.c{c:02}' for c in (0, 1)]
        metrics.append(f'    {name}.s{i:03} AS SUM({name}.c02)')
    lines += [',\n'.join(tables), '  )', '  DIMENSIONS (', ',\n'.join(dimensions), '  )']
    lines += ['  METRICS (', ',\n'.join(metrics), '  );']
    layer = root / 'bench_layer.sql'
    layer.write_text('\n'.join(lines))
    elapsed, result = timed(project.conform, [layer])
    # The gate rule re-reads the files the recorded conform.json lists, which it holds a metric to
    # only when it conformed: so a second view of the same metrics, which each agrees with.
    from konstruct.analysis.gate import PLATFORM_DEFINITION_DIFFERS
    from konstruct.core.formats import document
    from konstruct.plugins.api import CheckContext

    twin = root / 'bench_layer_twin.sql'
    twin.write_text('\n'.join(lines).replace('SEMANTIC VIEW bench', 'SEMANTIC VIEW bench_twin', 1))
    recorded = document(project.conform([layer, twin]))
    context = CheckContext(graph=project.graph, diff=None, conflicts=None, root=root, conform=recorded)  # type: ignore[arg-type]
    gate_elapsed, found = timed(PLATFORM_DEFINITION_DIFFERS.check, context)
    assert not found and recorded['summary']['conforms'] == 2 * models, recorded['summary']
    return {
        'metrics': result.summary['metrics'],
        'findings': len(result.findings),
        's': round(elapsed, 2),
        'gate_s': round(gate_elapsed, 2),
    }


def render_times(page_path: Path) -> tuple[float | None, float | None]:
    """Seconds for graph.html to show its overview, and its full lineage graph, in headless
    Chromium (medians of three loads); None when Playwright's Chromium is not installed."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        return None, None
    opened: list[float] = []
    drawn: list[float] = []
    with sync_playwright() as playwright:
        try:
            # KONSTRUCT_BROWSER_CHANNEL=chrome uses an installed Google Chrome, as the tests do.
            browser = playwright.chromium.launch(channel=os.environ.get('KONSTRUCT_BROWSER_CHANNEL') or None)
        except Error:
            return None, None
        for _ in range(3):
            page = browser.new_page(viewport={'width': 1600, 'height': 900})
            started = time.perf_counter()
            page.goto(page_path.as_uri())
            page.wait_for_selector('#page h1', timeout=120_000)
            opened.append(time.perf_counter() - started)
            page.close()
            page = browser.new_page(viewport={'width': 1600, 'height': 900})
            started = time.perf_counter()
            page.goto(page_path.as_uri() + '#/lineage')
            page.wait_for_selector('#nodes [data-id]', timeout=120_000)
            drawn.append(time.perf_counter() - started)
            page.close()
        browser.close()
    return statistics.median(opened), statistics.median(drawn)


def discover_everything(config: Any) -> None:
    """Every discovery a build makes, over the one walk it shares."""
    from konstruct.engine import config as discovery

    with config.shared_walk():
        projects = discovery.dbt_projects(config)
        discovery.discover_dag_files(config)
        discovery.discover_dagster_files(config)
        discovery.discover_spark_files(config)
        discovery.discover_looker_files(config)
        discovery.discover_powerbi_files(config)
        discovery.discover_definitions_files(config)
        discovery.discover_ossie_files(config)
        discovery.discover_ingestion_files(config)
        discovery.discover_sql_files(config, projects, set())
        discovery.discover_warehouses(config, projects)


def load_manifest(root: Path) -> float:
    """The median time of ``dbt.load`` on the project at ``root``, the nodes, columns and edges of
    its manifest and catalog put in a graph, over three loads."""
    project = dbt.find_projects(root)[0]
    times = []
    for _ in range(3):
        graph = Graph()
        graph.meta['root'] = str(root)
        elapsed, loaded = timed(dbt.load, project, graph, dialect=None)
        assert loaded is not None
        times.append(elapsed)
    return statistics.median(times)


def measure_dbt_read(models: int) -> dict[str, Any]:
    """Rendering and reading the manifest of a dbt project of ``models`` models that dbt has only
    parsed: the Jinja2 renderer against the renderer of the core, and ``dbt.load`` with it."""
    if dbt_executable() is None:
        return {}
    with tempfile.TemporaryDirectory(prefix='konstruct-bench-dbt-') as directory:
        root = Path(directory)
        write_dbt_project(root, models)
        parse, _ = timed(
            subprocess.run,
            [dbt_executable() or 'dbt', 'parse', '--quiet', '--no-version-check'],
            cwd=root,
            env={**os.environ, 'DBT_PROFILES_DIR': str(root), 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false'},
            check=True,
        )
        manifest = json.loads((root / 'target' / 'manifest.json').read_text())
        raws = [
            n['raw_code']
            for n in manifest['nodes'].values()
            if n.get('resource_type') == 'model' and n.get('raw_code')
        ]
        macros = [root / 'macros']

        def jinja2_renders() -> list[str]:
            renderer = jinja_oracle.Renderer(root, manifest, macro_paths=macros)
            return [renderer.render(raw) for raw in raws]

        def core_renders() -> list[str]:
            renderer = Renderer(root, manifest, macro_paths=macros)
            return [renderer.render(raw) for raw in raws]

        old, expected = timed(jinja2_renders)
        new = min(timed(core_renders)[0] for _ in range(5))
        assert core_renders() == expected, 'the renderers differ'
        return {
            'dbt_models': models,
            'dbt_parse_s': round(parse, 1),
            'dbt_manifest_mb': round((root / 'target' / 'manifest.json').stat().st_size / 1e6, 1),
            'jinja2_render_s': round(old, 3),
            'core_render_s': round(new, 3),
            'dbt_load_parsed_s': round(load_manifest(root), 3),
        }


def measure(models: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix='konstruct-bench-') as directory:
        root = Path(directory)
        make_project(root, models=models, columns_per_model=COLUMNS)
        project = Project(root)
        cold, result = timed(project.build, run_dbt=False, warehouses=False)
        graph = result.graph
        unchanged, _ = timed(project.build, update=True, run_dbt=False, warehouses=False)
        manifest_load = load_manifest(root)
        discovery = min(timed(discover_everything, project.config())[0] for _ in range(3))
        middle = root / 'models' / f'm{models // 2:03}.sql'
        middle.write_text(middle.read_text().replace('where b.c01 > 0', 'where b.c01 > 1'))
        manifest = root / 'target' / 'manifest.json'
        data = json.loads(manifest.read_text())
        node = data['nodes'][f'model.big.m{models // 2:03}']
        node['compiled_code'] = node['raw_code'] = middle.read_text()
        node['checksum']['checksum'] = 'edited'
        manifest.write_text(json.dumps(data))
        one_edit, _ = timed(project.build, update=True, run_dbt=False, warehouses=False)
        hook_unchanged, hook_edit = hook_latency(root, middle)
        deepest = f'm{models - 1:03}'
        load, loaded = timed(Graph.read, project.graph_path)
        # The built graph, written again to a file beside the real one.
        write = median_time(graph.write, root / 'rewritten.json')
        # The way graph.json was written before the graph wrote itself: to_dict, then orjson.
        options = orjson.OPT_NON_STR_KEYS | orjson.OPT_INDENT_2
        baseline = median_time(
            lambda: jsonio.write_text(
                root / 'baseline.json', orjson.dumps(graph.to_dict(), option=options).decode() + '\n'
            )
        )
        first_impact, _ = timed(loaded.impact, loaded.resolve('m010.c01')[0])
        first_search, _ = timed(search, loaded, 'm010 c01')
        conflicts, _ = timed(project.conflicts)
        walk = project.impact('raw_m008' if models > 8 else 'raw_m000')
        startup = {} if models != max(SIZES) else measure_startup(root)
        formulas, translate, fingerprint = identity(loaded)
        opened, drawn = render_times(project.out_dir / 'graph.html')
        unindexed = Graph.read(project.graph_path)
        cpu = time.process_time()
        index_build, _ = timed(semantic.vector_index, unindexed, project.out_dir)
        index_cpu = time.process_time() - cpu
        # With vectors.bin saved, as every search by meaning after the first finds it.
        fresh = {} if models != max(SIZES) else measure_fresh_search(root)
        meaning = median_time(search, unindexed, 'customer lifetime value', 20, None, 'semantic')
        modelled = {f'world_{k}': v for k, v in world_model(Graph.read(project.graph_path), models).items()}
        modelled |= {f'conform_{k}': v for k, v in conform_times(Project(root), root, models).items()}
        return {
            'models': models,
            'columns': sum(1 for n in graph.nodes.values() if n.kind == 'column'),
            'column_edges': sum(1 for e in graph.edges if e.kind == 'derived_from'),
            'warnings': len(graph.warnings),
            'cold_build_s': round(cold, 2),
            'update_unchanged_s': round(unchanged, 2),
            'dbt_load_s': round(manifest_load, 3),
            'discovery_ms': round(1000 * discovery),
            'update_one_model_s': round(one_edit, 2),
            'hook_unchanged_s': round(hook_unchanged, 2),
            'hook_one_model_s': round(hook_edit, 2),
            'impact_ms': round(1000 * median_time(project.impact, 'm010.c01'), 1),
            'trace_ms': round(1000 * median_time(project.trace, f'{deepest}.c00'), 1),
            'explain_ms': round(1000 * median_time(project.explain, f'{deepest}.c01'), 1),
            'render_ms': round(1000 * median_time(str, walk), 1),
            'render_lines': str(walk).count('\n') + 1,
            **startup,
            'graph_json_mb': round((project.out_dir / 'graph.json').stat().st_size / 1e6, 1),
            'graph_html_mb': round((project.out_dir / 'graph.html').stat().st_size / 1e6, 1),
            'load_s': round(load, 3),
            'write_s': round(write, 3),
            'write_orjson_s': round(baseline, 3),
            'first_impact_ms': round(1000 * first_impact, 1),
            'first_search_ms': round(1000 * first_search, 1),
            'search_ms': round(1000 * median_time(project.search, 'm010 c01'), 1),
            'query_ms': round(1000 * median_time(project.query, 'which models use m010'), 1),
            'path_ms': round(1000 * median_time(project.path_between, 'm010.c01', f'{deepest}.c00'), 1),
            'describe_ms': round(1000 * median_time(project.describe, deepest), 1),
            'conflicts_s': round(conflicts, 2),
            'formulas': formulas,
            'identity_translate_s': round(translate, 2),
            'identity_fingerprint_ms': round(1000 * fingerprint, 1),
            'viewer_open_s': None if opened is None else round(opened, 2),
            'viewer_lineage_s': None if drawn is None else round(drawn, 2),
            'vector_index_s': round(index_build, 2),
            'vector_index_cpu_s': round(index_cpu, 2),
            'vectors_bin_mb': round((project.out_dir / semantic.VECTOR_FILE).stat().st_size / 1e6, 1),
            'meaning_ms': round(1000 * meaning, 1),
            **fresh,
            **modelled,
        }


SIZES: list[int] = []


def schema_files(models: int, columns: int = COLUMNS) -> list[bytes]:
    """The schema files of a dbt project of ``models`` models, one for each group of 50: the
    shape people write, with descriptions in quotes and folded blocks, tests with arguments,
    tags, metadata, and anchors for what models share."""
    files = []
    for group in range(0, models, 50):
        lines = ['version: 2', '', 'x-owner: &owner', '  team: data-platform', '  oncall: "#data-oncall"', '']
        lines += ['x-config: &config', '  materialized: table', '  tags: [daily, "pii: no"]', '']
        lines += ['models:']
        for index in range(group, min(group + 50, models)):
            lines += [
                f'  - name: m{index:03}',
                f'    description: "Model {index} of group {group // 50}: one row per order, joined to its customer."',
                '    config:',
                '      <<: *config',
                f'      alias: group{group // 50}',
                '    meta:',
                '      owner: *owner',
                '      contains_pii: false',
                '    columns:',
            ]
            for column in range(columns):
                lines += [
                    f'      - name: c{column:02}',
                    '        description: >',
                    f'          The value of column {column}, as the model above it lands it.',
                    '          It is null before 2024-01-01 and never negative.',
                    '        data_type: integer',
                    '        data_tests:',
                    '          - not_null',
                    '          - unique' if column == 0 else '          - dbt_utils.accepted_range:',
                ]
                if column:
                    lines += ['              min_value: 0', '              max_value: 1000000']
        files.append(('\n'.join(lines) + '\n').encode())
    return files


def cpu_time(read: Any, files: list[bytes]) -> float:
    began = time.process_time()
    for data in files:
        read(data)
    return time.process_time() - began


def measure_yaml(models: int, old: Path | None) -> dict[str, Any]:
    """CPU seconds to read the schema files of ``models`` models with each reader, the best of
    several runs, on the bytes of the files already read. CPU time, so that a busy machine
    changes it little; each reader is one thread."""
    import importlib.util

    import yaml

    from konstruct.core import yamlio

    files = schema_files(models)
    readers: dict[str, Any] = {
        'yamlio.load (the core)': yamlio.load,
        'PyYAML, SafeLoader': lambda data: yaml.load(data, yaml.SafeLoader),
        'PyYAML, CSafeLoader (libyaml)': lambda data: yaml.load(data, yaml.CSafeLoader),
    }
    if old is not None:
        spec = importlib.util.spec_from_file_location('old_yamlio', old)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        readers['yamlio.load before the core'] = module.load
    expected = [yaml.load(data, yaml.CSafeLoader) for data in files]
    size = sum(len(data) for data in files)
    results: dict[str, Any] = {'models': models, 'files': len(files), 'megabytes': round(size / 1e6, 1)}
    for name, read in readers.items():
        assert [read(data) for data in files] == expected, name
        # The readers in Python take seconds; one run of them is enough.
        runs = 1 if name in {'PyYAML, SafeLoader', 'yamlio.load before the core'} else 5
        best = min(cpu_time(read, files) for _ in range(runs))
        results[name] = {'seconds': round(best, 3), 'mb_per_s': round(size / 1e6 / best, 1)}
    return results


def measure_measures(tables: int) -> dict[str, Any]:
    """CPU time of conflicts over every pair of a repository of ``tables`` tables of the same
    measures, and of the gate's checks (given the diff) after an edit to one measure."""
    with tempfile.TemporaryDirectory(prefix='konstruct-bench-') as directory:
        root = Path(directory) / 'repository'
        make_measures(root, tables)
        git(root, 'init', '-q', '-b', 'main')
        git(root, 'add', '-A')
        git(root, 'commit', '-qm', 'base')
        project = Project(root)
        graph = project.build(run_dbt=False, warehouses=False).graph
        cpu = time.process_time()
        found = find_conflicts(graph)
        every = time.process_time() - cpu
        edited = root / 't7.sql'
        edited.write_text(edited.read_text().replace('* 1 as m0', '* 10 as m0'))
        graph = project.build(update=True, run_dbt=False, warehouses=False).graph
        diff = project.diff(base='HEAD')
        cpu = time.process_time()
        result = gate(graph, diff)
        checks = time.process_time() - cpu
        return {
            'tables': tables,
            'conflicts': len(found.conflicts),
            'conflicts_cpu_s': round(every, 2),
            'gate_findings': len(result.findings),
            'gate_checks_cpu_s': round(checks, 2),
        }


def cpu_ms(args: list[str], cwd: Path, repeat: int = 7) -> float:
    """The median CPU time of ``konstruct <args>`` in a fresh process, which wall time on a busy
    machine would not show reliably."""
    times = []
    for _ in range(repeat):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        subprocess.run(
            [sys.executable, '-m', 'konstruct.interfaces.cli', *args],
            cwd=cwd,
            capture_output=True,
            check=False,
            env={**os.environ, 'PYTHONPATH': str(ROOT)},
        )
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        times.append((after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime))
    return round(1000 * statistics.median(times), 1)


def measure_startup(root: Path) -> dict[str, float]:
    return {
        'help_cpu_ms': cpu_ms(['--help'], root),
        'status_cpu_ms': cpu_ms(['status'], root),
        'impact_cpu_ms': cpu_ms(['impact', 'm010.c01'], root),
    }


def hook_latency(root: Path, middle: Path) -> tuple[float, float]:
    """The hook's time, after a first run, for an edit that changes no column (a blank line added)
    and for one that changes a model's filter: the time an agent waits for the gate's answer,
    less the interpreter's start."""
    git = [
        'git',
        '-C',
        str(root),
        '-c',
        'user.name=b',
        '-c',
        'user.email=b@example.com',
        '-c',
        'commit.gpgsign=false',
    ]
    (root / '.gitignore').write_text('konstruct-out/\n')
    for command in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-q', '-m', 'benchmark']):
        subprocess.run([*git, *command], check=True, capture_output=True)
    event = {'cwd': str(root), 'tool_input': {'file_path': str(middle)}}
    # The first run copies the build cache into .hook and builds there once; time what follows.
    hook.post_edit(event)
    middle.write_text(middle.read_text() + '\n')
    unchanged, _ = timed(hook.post_edit, event)
    middle.write_text(middle.read_text().replace('where b.c01 > 1', 'where b.c01 > 2'))
    edited, _ = timed(hook.post_edit, event)
    return unchanged, edited


def measure_fresh_search(root: Path) -> dict[str, float]:
    return {
        'search_cpu_ms': cpu_ms(['search', 'revenue'], root),
        'meaning_cpu_ms': cpu_ms(['search', '--meaning', 'revenue'], root),
    }


def star_chain(length: int, width: int = 20) -> str:
    """A chain of ``length`` CTEs, each a ``SELECT *`` of the one before, over raw.src."""
    ctes = ['c0 as (select * from raw.src)'] + [
        f'c{i} as (select * from c{i - 1} where k{i % width} > 0)' for i in range(1, length)
    ]
    columns = ', '.join(f'k{j}' for j in range(width))
    return f'with {", ".join(ctes)} select {columns} from c{length - 1}'


def measure_star_chains() -> tuple[dict[int, float], dict[int, float]]:
    """Milliseconds to analyse each chain of stars over unknown columns: the median, and the least
    CPU time."""
    from konstruct.core.sql import analyse

    def run(sql: str) -> None:
        analyse(sql, dialect='duckdb', schema={})

    chains = {length: star_chain(length) for length in (20, 40, 80)}
    return (
        {length: round(1000 * median_time(run, sql), 1) for length, sql in chains.items()},
        {length: round(1000 * least_cpu(run, sql, repeat=10), 1) for length, sql in chains.items()},
    )


def self_joins() -> dict[str, tuple[str, dict[str, dict[str, str]]]]:
    """Statements that read one relation twice, with their schemas: the scale test's model template
    over one model joined to itself, 400 columns of one table set against its parent row's, and
    the same through a CTE that each side of a LEFT JOIN references, and through a CTE of a UNION
    ALL of the table with itself."""
    model = {f'c{j:02}': 'int' for j in range(COLUMNS)}
    picks = ', '.join(
        f'a.{c}' if j % 3 == 0 else (f'b.{c} * 2 as {c}' if j % 3 == 1 else f'coalesce(a.{c}, b.{c}) as {c}')
        for j, c in enumerate(model)
    )
    template = (
        'with a as (select * from wh.analytics.m), b as (select * from wh.analytics.m), '
        f'joined as (select {picks} from a join b on a.c00 = b.c00 where b.c01 > 0) select * from joined'
    )
    wide = {'id': 'int', 'parent_id': 'int', **{f'c{j}': 'int' for j in range(400)}}
    differences = ', '.join(f'a.c{j} - b.c{j} as d{j}' for j in range(400))
    joined = f'select a.id, {differences} from r a left join r b on b.parent_id = a.id'
    union = 'q as (select * from raw.wide union all select * from raw.wide), r as (select * from q)'
    return {
        'template': (template, {'wh.analytics.m': model}),
        'wide': (
            f'select a.id, {differences} from raw.wide a join raw.wide b on b.parent_id = a.id',
            {'raw.wide': wide},
        ),
        'cte': (f'with r as (select * from raw.wide) {joined}', {'raw.wide': wide}),
        'union': (f'with {union} {joined}', {'raw.wide': wide}),
    }


def measure_self_joins() -> tuple[dict[str, float], dict[str, float]]:
    """Milliseconds to analyse each statement of :func:`self_joins`: the median, and the least CPU
    time."""
    from konstruct.core.sql import analyse

    def run(sql: str, known: dict[str, dict[str, str]]) -> None:
        analyse(sql, dialect='duckdb', schema=known)

    statements = self_joins()
    return (
        {name: round(1000 * median_time(run, *statement), 1) for name, statement in statements.items()},
        {name: round(1000 * least_cpu(run, *statement), 1) for name, statement in statements.items()},
    )


def sql_files_project(root: Path, files: int = 400) -> None:
    """``files`` SQL files and no warehouse: each table joins the one before to a raw relation,
    filters it, and every tenth selects through a star, so the columns the build lists grow as the
    files are read."""
    for i in range(files):
        source = f'main.t{i - 1:03}' if i else 'raw.src'
        select = 'a.*' if i % 10 == 5 else ', '.join(f'a.c{j}' for j in range(10))
        (root / f'f{i:03}.sql').write_text(
            f'create table main.t{i:03} as select {select}, s.k{i % 7} as extra from {source} a '
            f'join raw.side{i % 20} s on s.id = a.c0 where s.k{i % 5} > 0\n'
        )


def compose_all(graph: Graph, columns: list[Any]) -> list[str | None]:
    """Every column's formula composed with short qualified names by one explainer, as the
    graph's outputs compose them."""
    explainer = Explainer(graph, qualified=True)
    return [explainer.composed_text(column) for column in columns]


def measure_quoted(models: int) -> dict[str, float]:
    """Seconds for a cold build, and CPU seconds (the least of three runs) for composing every
    column's formula and translating and fingerprinting every formula for the identity test, for
    the scale project in a database whose name needs quotes (``wh-1``) and in one whose name does
    not (``wh``)."""
    found: dict[str, float] = {}
    for label, database in (('plain', 'wh'), ('quoted', 'wh-1')):
        with tempfile.TemporaryDirectory(prefix='konstruct-bench-quoted-') as directory:
            root = Path(directory)
            make_project(root, models=models, columns_per_model=COLUMNS, database=database)
            cold, result = timed(Project(root).build, run_dbt=False, warehouses=False)
            graph = result.graph
            columns = [n for n in graph.nodes.values() if n.kind == 'column']
            # In CPU time, the least of three runs, each with a new explainer, which composes each
            # column once.
            composed = least_cpu(lambda g=graph, cs=columns: compose_all(g, cs), repeat=3)
            translated = least_cpu(lambda g=graph: identity(g), repeat=3)
            found |= {
                f'{label}_cold_build_s': round(cold, 2),
                f'{label}_compose_s': round(composed, 2),
                f'{label}_identity_s': round(translated, 2),
            }
    return found


def data_files_project(root: Path, models: int, filler: int) -> None:
    """``models`` SQL files that each read a CSV file the repository tracks by a literal path
    (``read_csv('data/f<i>.csv')``, five columns), in a git repository that tracks ``filler``
    other files as well, as a large repository does."""
    (root / 'data').mkdir()
    (root / 'pad').mkdir()
    for i in range(models):
        (root / 'data' / f'f{i}.csv').write_text('id,a,b,c,d\n1,2,3,4,5\n')
        (root / f'm{i}.sql').write_text(
            f"create table main.m{i} as select id, a, b from read_csv('data/f{i}.csv')\n"
        )
    for i in range(filler):
        (root / 'pad' / f'p{i}.txt').write_text('x')
    subprocess.run(['git', '-C', str(root), 'init', '-q'], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)


def measure_data_files(models: int = 500, filler: int = 50_000) -> dict[str, float]:
    """Seconds for a cold build of a project of SQL files that each read a tracked CSV file, in a
    repository that tracks ``filler`` more files, and in one that tracks none besides: the cost of
    the list of tracked files is the difference."""
    found: dict[str, float] = {'data_file_models': models, 'data_file_tracked': filler + 2 * models}
    for label, extra in (('small', 0), ('large', filler)):
        with tempfile.TemporaryDirectory(prefix='konstruct-bench-data-') as directory:
            root = Path(directory)
            data_files_project(root, models, extra)
            cold, _ = timed(Project(root).build, run_dbt=False, warehouses=False)
        found[f'data_file_{label}_cold_build_s'] = round(cold, 2)
    return found


def data_file_fan(root: Path, models: int, columns: int = 20) -> None:
    """A repository on ``main`` with one CSV file of ``columns`` columns and ``models`` SQL files that
    each read five of them (and one in ten ``select *``), and a branch ``pr`` that renames the
    header of ten columns in the CSV file, and one ``readme`` that only changes a README."""
    (root / 'data').mkdir()
    (root / 'data' / 'x.csv').write_text(
        ','.join(f'c{j}' for j in range(columns)) + '\n' + '1,' * (columns - 1) + '1\n'
    )
    for i in range(models):
        picked = ', '.join(f'c{(i + j) % columns}' for j in range(5))
        select = '*' if i % 10 == 9 else picked
        (root / f'm{i}.sql').write_text(
            f"create table main.m{i} as select {select} from read_csv('data/x.csv')\n"
        )
    (root / 'README.md').write_text('readme\n')
    git = ['git', '-C', str(root), '-c', 'user.email=t@t', '-c', 'user.name=t', '-c', 'commit.gpgsign=false']
    subprocess.run(['git', '-C', str(root), 'init', '-q', '-b', 'main'], check=True)
    subprocess.run([*git, 'add', '-A'], check=True)
    subprocess.run([*git, 'commit', '-qm', 'base'], check=True)
    subprocess.run([*git, 'checkout', '-qb', 'readme'], check=True)
    (root / 'README.md').write_text('readme\nmore\n')
    subprocess.run([*git, 'commit', '-qam', 'readme'], check=True)
    subprocess.run([*git, 'checkout', '-qb', 'pr', 'main'], check=True)
    renamed = [f'r{j}' if j < 10 else f'c{j}' for j in range(columns)]
    (root / 'data' / 'x.csv').write_text(','.join(renamed) + '\n' + '1,' * (columns - 1) + '1\n')
    subprocess.run([*git, 'commit', '-qam', 'rename ten headers'], check=True)


def measure_data_file_fan(models: int = 2000) -> dict[str, float]:
    """Seconds for the diff of a pull request that renames ten of the columns of a CSV file that
    ``models`` SQL files read, and of one that only changes a README, on the same project."""
    with tempfile.TemporaryDirectory(prefix='konstruct-bench-fan-') as directory:
        root = Path(directory)
        data_file_fan(root, models)
        project = Project(root)
        project.build(run_dbt=False, warehouses=False)
        subprocess.run(['git', '-C', str(root), 'checkout', '-q', 'readme'], check=True)
        readme, _ = timed(project.diff, base='main')
        subprocess.run(['git', '-C', str(root), 'checkout', '-q', 'pr'], check=True)
        renamed, change = timed(project.diff, base='main')
    assert any(c.breaks for r in change.relations for c in r.columns)
    return {
        'fan_models': models,
        'fan_readme_diff_s': round(readme, 2),
        'fan_rename_diff_s': round(renamed, 2),
    }


def measure_sql_files(files: int = 400) -> dict[str, float]:
    """Seconds for a cold build and the best of three ``--update`` builds of a project of SQL files."""
    with tempfile.TemporaryDirectory(prefix='konstruct-bench-sql-') as directory:
        root = Path(directory)
        sql_files_project(root, files)
        project = Project(root)
        cold, _ = timed(project.build)
        update = min(timed(project.build, update=True)[0] for _ in range(3))
    return {'sql_files': files, 'sql_cold_build_s': round(cold, 2), 'sql_update_s': round(update, 2)}


def markdown(rows: list[dict[str, Any]]) -> str:
    lines = [
        '| Models | Columns | Column edges | Cold build | `--update`, no change | `--update`, one model edited '
        '| impact | trace | explain | text of a large impact | graph.html | Hook, no change '
        '| Hook, one model edited | Page opens | Full lineage drawn |',
        '|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]

    def seconds(value: float | None) -> str:
        return 'n/a' if value is None else f'{value} s'

    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["columns"]:,} | {r["column_edges"]:,} | {r["cold_build_s"]} s '
            f'| {r["update_unchanged_s"]} s | {r["update_one_model_s"]} s | {r["impact_ms"]} ms '
            f'| {r["trace_ms"]} ms | {r["explain_ms"]} ms | {r["render_ms"]} ms ({r["render_lines"]:,} lines) '
            f'| {r["graph_html_mb"]} MB | {r["hook_unchanged_s"]} s | {r["hook_one_model_s"]} s '
            f'| {seconds(r["viewer_open_s"])} | {seconds(r["viewer_lineage_s"])} |'
        )
    lines += [
        '',
        '| Models | Load graph.json | Write graph.json | Write, to_dict and orjson | First impact '
        '| First search | search | query | path '
        '| describe | conflicts |',
        '|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["load_s"]} s | {r["write_s"]} s | {r["write_orjson_s"]} s '
            f'| {r["first_impact_ms"]} ms '
            f'| {r["first_search_ms"]} ms '
            f'| {r["search_ms"]} ms | {r["query_ms"]} ms | {r["path_ms"]} ms | {r["describe_ms"]} ms '
            f'| {r["conflicts_s"]} s |'
        )
    startup = next((r for r in rows if 'help_cpu_ms' in r), None)
    if startup:
        lines += [
            '',
            f'Start-up (CPU time, {startup["models"]:,} models): `konstruct --help` {startup["help_cpu_ms"]} ms, '
            f'`konstruct status` {startup["status_cpu_ms"]} ms, `konstruct impact m010.c01` '
            f'{startup["impact_cpu_ms"]} ms.',
        ]
    lines += [
        '',
        '| Models | Formulas | Translate | Fingerprint and group |',
        '|---:|---:|---:|---:|',
    ]
    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["formulas"]:,} | {r["identity_translate_s"]} s '
            f'| {r["identity_fingerprint_ms"]} ms |'
        )
    lines += [
        '',
        '| Models | Index, made | Index, CPU | vectors.bin | Search by meaning |',
        '|---:|---:|---:|---:|---:|',
    ]
    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["vector_index_s"]} s | {r["vector_index_cpu_s"]} s '
            f'| {r["vectors_bin_mb"]} MB | {r["meaning_ms"]} ms |'
        )
    lines += [
        '',
        '| Models | Entities | Relationships | Metrics | Ontology | Every metric | One metric | One entity '
        '| relate | compile-metric |',
        '|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["world_entities"]:,} | {r["world_relationships"]:,} '
            f'| {r["world_metrics"]:,} | {r["world_ontology_s"]} s | {r["world_metrics_s"]} s '
            f'| {r["world_metric_ms"]} ms '
            f'| {r["world_entity_ms"]} ms | {r["world_relate_ms"]} ms ({r["world_relate_hops"]} relationships) '
            f'| {r["world_compile_ms"]} ms ({r["world_compile_hops"]} relationships) |'
        )
    lines += ['', '| Models | Contracts | `export odcs` | `contract check` |', '|---:|---:|---:|---:|']
    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["world_odcs_contracts"]:,} | {r["world_odcs_export_s"]} s '
            f'| {r["world_odcs_check_s"]} s |'
        )
    lines += [
        '',
        '| Models | Metrics checked | `konstruct conform` | Gate rule (2 views) |',
        '|---:|---:|---:|---:|',
    ]
    for r in rows:
        lines.append(
            f'| {r["models"]:,} | {r["conform_metrics"]:,} | {r["conform_s"]} s | {r["conform_gate_s"]} s |'
        )
    fresh = next((r for r in rows if 'meaning_cpu_ms' in r), None)
    if fresh:
        lines += [
            '',
            f'Search in a fresh process (CPU time, {fresh["models"]:,} models): `konstruct search revenue` '
            f'{fresh["search_cpu_ms"]} ms, `konstruct search --meaning revenue` {fresh["meaning_cpu_ms"]} ms.',
        ]
    return '\n'.join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('sizes', nargs='*', type=int, help='models (default: 100, 500, 1000 and 2000)')
    parser.add_argument(
        '--tables', nargs='+', type=int, default=[], help='also measure conflicts and the gate at these sizes'
    )
    parser.add_argument(
        '--yaml',
        nargs='+',
        type=int,
        default=[],
        help='also time reading the schema files of this many models',
    )
    parser.add_argument('--old-yamlio', type=Path, help='a yamlio.py to time beside the core with --yaml')
    parser.add_argument('--json', type=Path, help='also write the results as JSON')
    parser.add_argument(
        '--oracles',
        action='store_true',
        help='read manifests and render Jinja with the Python code the Rust core replaced',
    )
    args = parser.parse_args()
    if args.oracles:
        from tests import dbt_oracle

        dbt_oracle.Renderer = jinja_oracle.Renderer
        dbt.load = dbt_oracle.load
        globals()['Renderer'] = jinja_oracle.Renderer
    # Without sizes, every size is measured, unless --tables or --yaml ask for theirs alone.
    sizes = args.sizes or ([] if args.tables or args.yaml else [100, 500, 1000, 2000])
    SIZES.extend(sizes)
    rows = []
    for size in sizes:
        row = measure(size)
        rows.append(row)
        print(f'{size} models: {row}', file=sys.stderr)
    yaml_rows = []
    for models in args.yaml:
        row = measure_yaml(models, args.old_yamlio)
        yaml_rows.append(row)
        print(f'{models} models of YAML: {row}', file=sys.stderr)
    measured = []
    for tables in args.tables:
        row = measure_measures(tables)
        measured.append(row)
        print(f'{tables} tables: {row}', file=sys.stderr)
    # SQL over unknown columns is measured with the model sizes, as it was before --tables.
    chains, chains_cpu = measure_star_chains() if rows else ({}, {})
    joined, joined_cpu = measure_self_joins() if rows else ({}, {})
    sql_files = measure_sql_files() if rows else {}
    data_files = measure_data_files() if rows else {}
    fan = measure_data_file_fan() if rows else {}
    quoted = measure_quoted(max(sizes)) if rows else {}
    dbt_read = measure_dbt_read(max(sizes)) if rows else {}
    machine = (
        f'{platform.machine()}, {platform.system()} {platform.release()}, Python {platform.python_version()}'
    )
    print(f'konstruct {__version__} on {machine}\n')
    if rows:
        print(f'{COLUMNS} columns per model\n')
        print(markdown(rows))
        print(
            '\nA chain of CTEs, each a SELECT * of the one before, over unknown columns: '
            + ', '.join(f'{length} CTEs {ms} ms' for length, ms in chains.items())
            + '.'
        )
        print(
            f'A model of the scale test joined to itself: {joined["template"]} ms; 400 columns of a table set '
            f"against its parent row's: {joined['wide']} ms, through a CTE each side of a LEFT JOIN reads "
            f'{joined["cte"]} ms, and through a CTE of a UNION ALL {joined["union"]} ms.'
        )
        print(
            f'In CPU time, the least of {CPU_REPEAT} runs (10 for a chain): the model joined to itself '
            f'{joined_cpu["template"]} ms, the 400 columns {joined_cpu["wide"]} ms, through a CTE '
            f'{joined_cpu["cte"]} ms, through a CTE of a UNION ALL {joined_cpu["union"]} ms; '
            + ', '.join(f'{length} CTEs {ms} ms' for length, ms in chains_cpu.items())
            + '.'
        )
        print(
            'Discovery of every input: '
            + ', '.join(f'{r["models"]} models {r["discovery_ms"]} ms' for r in rows)
            + '.'
        )
        print(
            'Reading the manifest and catalog into a graph (`dbt.load`): '
            + ', '.join(f'{r["models"]} models {r["dbt_load_s"]} s' for r in rows)
            + '.'
        )
        if dbt_read:
            print(
                f'A dbt project of {dbt_read["dbt_models"]} models that dbt has only parsed '
                f'(`dbt parse` {dbt_read["dbt_parse_s"]} s, manifest {dbt_read["dbt_manifest_mb"]} MB): '
                f'rendering every model takes {dbt_read["jinja2_render_s"]} s with Jinja2 and '
                f'{dbt_read["core_render_s"]} s in the core; `dbt.load`, rendering included, '
                f'{dbt_read["dbt_load_parsed_s"]} s.'
            )
        print(
            f'{sql_files["sql_files"]} SQL files and no warehouse: cold build {sql_files["sql_cold_build_s"]} s, '
            f'`--update` {sql_files["sql_update_s"]} s.'
        )
        print(
            f'{data_files["data_file_models"]} SQL files that each read a tracked CSV file by its path: cold '
            f'build {data_files["data_file_small_cold_build_s"]} s, and {data_files["data_file_large_cold_build_s"]} s '
            f'in a repository that tracks {data_files["data_file_tracked"]:,} files.'
        )
        print(
            f'The diff of a pull request that renames ten columns of a CSV file {fan["fan_models"]} SQL files read: '
            f'{fan["fan_rename_diff_s"]} s, against {fan["fan_readme_diff_s"]} s for one that only changes a README.'
        )
        print(
            f'In a database whose name needs quotes (`wh-1`, against `wh`), {max(sizes)} models: cold build '
            f'{quoted["quoted_cold_build_s"]} s ({quoted["plain_cold_build_s"]} s); in CPU time, the least of '
            f'three runs, composing every formula {quoted["quoted_compose_s"]} s ({quoted["plain_compose_s"]} '
            f's), the identity test of every formula {quoted["quoted_identity_s"]} s '
            f'({quoted["plain_identity_s"]} s).'
        )
    for r in yaml_rows:
        print(f'\nThe schema files of {r["models"]:,} models: {r["files"]} files, {r["megabytes"]} MB\n')
        print('| Reader | CPU seconds | MB/s | Time, against the core |')
        print('|---|---:|---:|---:|')
        core = r['yamlio.load (the core)']['seconds']
        for name, value in r.items():
            if isinstance(value, dict):
                print(
                    f'| {name} | {value["seconds"]} | {value["mb_per_s"]} | {value["seconds"] / core:.1f}x |'
                )
    if measured:
        print('\n| Tables | Conflicts | conflicts, CPU | Gate checks after one edit, CPU |')
        print('|---:|---:|---:|---:|')
        for r in measured:
            print(
                f'| {r["tables"]:,} | {r["conflicts"]:,} | {r["conflicts_cpu_s"]} s '
                f'| {r["gate_checks_cpu_s"]} s ({r["gate_findings"]} findings) |'
            )
    if args.json:
        data = {
            'konstruct': __version__,
            'machine': machine,
            'results': rows,
            'tables': measured,
            'yaml': yaml_rows,
            'dbt_read': dbt_read,
            'star_chains_ms': chains,
            'self_joins_ms': joined,
            'star_chains_cpu_ms': chains_cpu,
            'self_joins_cpu_ms': joined_cpu,
            **sql_files,
            **data_files,
            **fan,
            **quoted,
        }
        args.json.write_text(json.dumps(data, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
