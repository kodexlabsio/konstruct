"""Measure the HCL reader: how long it takes to read a tree of Terraform files.

It generates Terraform for Airbyte and Fivetran (sources, destinations, connections with a stream
list, connectors with a nested configuration, schema configurations with a map of tables, and now
and then a heredoc, an interpolated string and an expression Terraform evaluates), in files of
about 100 resources, and reports the median CPU time of reading every file over several runs. The
reader is one thread.

``--old-hcl PATH`` adds a ``hcl.py`` to time as well, here the Python reader that was on main at
6aa3f44, before the reader was part of the core:

    git show 6aa3f44:konstruct/inputs/hcl.py > /tmp/old_hcl.py
    uv run .kodex/scripts/hcl_benchmark.py --old-hcl /tmp/old_hcl.py

Usage:
    uv run .kodex/scripts/hcl_benchmark.py                 # 200 and 10000 resources
    uv run .kodex/scripts/hcl_benchmark.py 500 20000 --runs 7
"""

from __future__ import annotations

import argparse
import importlib.util
import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct.inputs import hcl  # noqa: E402

PER_FILE = 100


def resources(n: int) -> str:
    """Terraform for one pipeline: a source, a destination and a connection, and a Fivetran
    connector with its schema configuration."""
    streams = ',\n'.join(
        f'    {{\n      name = "table_{n}_{k}"\n      sync_mode = "incremental_deduped_history"\n'
        f'      selected_fields = [{{ field_path = ["id"] }}, {{ field_path = ["updated_at"] }}]\n    }}'
        for k in range(6)
    )
    schemas = '\n'.join(
        f'      table_{n}_{k} = {{\n        enabled = true\n        columns = {{ id = {{ enabled = true }}, '
        f'secret = {{ enabled = false, hashed = true }} }}\n      }}'
        for k in range(4)
    )
    return f'''# Pipeline {n}
resource "airbyte_source_postgres" "src_{n}" {{
  name         = "orders-{n}"
  workspace_id = var.workspace_id
  configuration = {{
    host     = "db-{n}.internal.example.com"
    port     = 5432
    database = "app_{n}"
    schemas  = ["public", "billing"]
    username = var.db_user
    password = var.db_password
    tunnel_method = {{ no_tunnel = {{}} }}
  }}
}}

resource "airbyte_destination_snowflake" "dst_{n}" {{
  name         = "warehouse-{n}"
  workspace_id = var.workspace_id
  configuration = {{
    host      = "acme.snowflakecomputing.com"
    role      = "LOADER"
    schema    = "RAW_{n}"
    warehouse = var.warehouse
  }}
}}

resource "airbyte_connection" "conn_{n}" {{
  name           = "orders-to-warehouse-{n}"
  source_id      = airbyte_source_postgres.src_{n}.source_id
  destination_id = airbyte_destination_snowflake.dst_{n}.destination_id
  schedule = {{
    schedule_type   = "cron"
    cron_expression = "0 */{n % 24 + 1} * * * ?"
  }}
  configurations = {{
    streams = [
{streams}
    ]
  }}
  tags = [for t in var.tags : upper(t)]
  enabled = var.enabled ? true : false
}}

resource "fivetran_connector" "fc_{n}" {{
  group_id = fivetran_group.main.id
  service  = "postgres"
  destination_schema {{
    name = "pg_{n}"
  }}
  config {{
    host     = "db-{n}.internal.example.com"
    port     = 5432
    user     = "fivetran"
    password = var.password
    database = "app_{n}"
    description = <<-EOT
      Replica {n} of the application database.
      Owner: ${{var.owner}}
    EOT
  }}
  timeouts {{
    create = "{n % 60 + 1}m"
  }}
}}

resource "fivetran_connector_schema_config" "sc_{n}" {{
  connector_id    = fivetran_connector.fc_{n}.id
  schema_change_handling = "ALLOW_ALL"
  schemas = {{
    public = {{
      enabled = true
      tables = {{
{schemas}
      }}
    }}
  }}
}}
'''


def tree(count: int) -> list[str]:
    """Files of PER_FILE resources each, five resources to a pipeline."""
    pipelines = max(1, count // 5)
    per_file = max(1, PER_FILE // 5)
    return [
        '\n'.join(resources(n) for n in range(start, min(start + per_file, pipelines)))
        for start in range(0, pipelines, per_file)
    ]


def median(work: Callable[[], object], runs: int) -> float:
    times = []
    for _ in range(runs):
        started = time.process_time()
        work()
        times.append(time.process_time() - started)
    return statistics.median(times)


def reading(module: ModuleType, files: list[str]) -> Callable[[], object]:
    """Reading every file with ``module``'s reader."""
    return lambda: [module.parse(f) for f in files]


def load_old(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location('old_hcl', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules['old_hcl'] = module
    spec.loader.exec_module(module)
    return module


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument('sizes', nargs='*', type=int, default=[200, 10_000], help='resources to generate')
    parser.add_argument('--runs', type=int, default=5)
    parser.add_argument('--old-hcl', type=Path, help='a hcl.py of an earlier Konstruct to time as well')
    args = parser.parse_args()
    old = load_old(args.old_hcl) if args.old_hcl else None

    print(
        f'{"Resources":>10} {"Files":>6} {"MB":>7} {"Reader":<18} {"Median":>9} {"MB/s":>8} {"Against the core":>17}'
    )
    for size in args.sizes:
        files = tree(size)
        megabytes = sum(len(f.encode()) for f in files) / 1e6
        blocks = sum(len(hcl.parse(f)) for f in files)
        assert blocks >= size, (blocks, size)
        rows: list[tuple[str, float]] = [('the core', median(reading(hcl, files), args.runs))]
        if old is not None:
            runs = max(1, args.runs if size <= 1_000 else min(args.runs, 3))
            old_blocks = sum(len(old.parse(f)) for f in files)
            assert old_blocks == blocks
            rows.append(('Python reader', median(reading(old, files), runs)))
        core = rows[0][1]
        for name, seconds in rows:
            ratio = '1.0x' if name == 'the core' else f'{seconds / core:.1f}x slower'
            print(
                f'{size:>10,} {len(files):>6} {megabytes:>7.2f} {name:<18} {seconds * 1000:>7.1f}ms '
                f'{megabytes / seconds:>8.1f} {ratio:>17}'
            )


if __name__ == '__main__':
    main()
