"""Count the conflicting-definition findings the gate gives on a public dbt project.

Builds ``OWNER/REPO@SHA`` with ``konstruct build`` (from its files, as the command builds a
repository it fetches), then runs the gate's conflicting-definition check as if a change altered:

* ``all``: every column of the graph, the most the check can report;
* ``staging``: the columns of the model ``--staging`` names and every column downstream of them,
  as an edit to that staging model does;
* ``mart``: the same for the model ``--mart`` names.

The check is the gate's own (``konstruct.analysis.gate._conflicting``), given those columns as
the ones the change alters in place of a diff, over the conflicts ``find_conflicts`` finds among
them. Run it with each version of Konstruct to compare, with the same SHA and models.

Usage:
    uv run .kodex/scripts/gate_noise.py fivetran/dbt_stripe@348c895 \\
        --staging stg_stripe__balance_transaction --mart stripe__invoice_details
    uv run .kodex/scripts/gate_noise.py fivetran/dbt_stripe@348c895 --out /tmp/stripe --json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct.analysis import gate  # noqa: E402
from konstruct.analysis.conflicts import find_conflicts  # noqa: E402
from konstruct.analysis.query import load_graph  # noqa: E402
from konstruct.core.graph import Graph  # noqa: E402
from konstruct.plugins.api import CheckContext  # noqa: E402


def downstream(graph: Graph, model: str) -> set[str]:
    """The columns of ``model`` and every column derived from them."""
    [relation] = [n for n in graph.nodes.values() if n.kind == 'model' and n.name == model] or [None]
    if relation is None:
        raise SystemExit(f'no model named {model}')
    reached = {c.id for c in graph.columns_of(relation.id)}
    frontier = list(reached)
    while frontier:
        for edge in graph.in_edges(frontier.pop(), 'derived_from'):
            if edge.source not in reached:
                reached.add(edge.source)
                frontier.append(edge.source)
    return reached


def findings(graph: Graph, changed: set[str]) -> dict[str, Any]:
    """The check's findings when the change alters ``changed``, counted by kind of pair."""
    altered = {column: SimpleNamespace(path='(changed)') for column in changed}
    gate._changed_columns = lambda graph, diff: altered  # type: ignore[assignment]
    conflicts = find_conflicts(graph, touching=changed)
    context = CheckContext(graph=graph, diff=None, conflicts=conflicts, laws=None, root=None, conform=None)  # type: ignore[arg-type]
    found = gate._conflicting(context)
    return {'findings': len(found), 'kinds': dict(Counter(key[0] for _, key in found))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('target', help='OWNER/REPO@SHA, or a directory holding a built graph.json')
    parser.add_argument('--staging', help='the staging model a change edits')
    parser.add_argument('--mart', help='the mart a change edits')
    parser.add_argument('--out', type=Path, help='where to build (default: a temporary directory)')
    parser.add_argument('--json', action='store_true', help='print the counts as JSON')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='konstruct-noise-') as scratch:
        out = Path(args.target) if Path(args.target).is_dir() else (args.out or Path(scratch) / 'out')
        if not (out / 'graph.json').is_file():
            command = [
                sys.executable,
                '-m',
                'konstruct.interfaces.cli',
                'build',
                args.target,
                '--out',
                str(out),
            ]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
        graph = load_graph(out)
        scenarios = {'all': {n.id for n in graph.nodes.values() if n.kind == 'column'}}
        for name, model in (('staging', args.staging), ('mart', args.mart)):
            if model:
                scenarios[name] = downstream(graph, model)
        counts = {name: findings(graph, changed) for name, changed in scenarios.items()}
    if args.json:
        print(json.dumps({'target': args.target, **counts}, indent=2))
        return
    for name, count in counts.items():
        kinds = ', '.join(f'{kind} {n}' for kind, n in sorted(count['kinds'].items()))
        print(f'{args.target}  {name:<8} {count["findings"]:>5}  {kinds}')


if __name__ == '__main__':
    main()
