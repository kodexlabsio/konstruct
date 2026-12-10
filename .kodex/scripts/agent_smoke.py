"""Ask Claude one question about the plain SQL fixture with ``konstruct ask``, for real.

The tests run the loop with recorded turns; this runs it once against the Claude API, to see the
SDK, the request settings, the tools and the answer guard work together with a model. It needs the
``ai`` extra and credentials (``ANTHROPIC_API_KEY``, or a profile from ``ant auth login``), spends
tokens, and is never run in CI. Without credentials it says so and exits 0.

Usage:
    uv run .kodex/scripts/agent_smoke.py
    uv run .kodex/scripts/agent_smoke.py --model claude-sonnet-5-5 --effort low
    uv run .kodex/scripts/agent_smoke.py "How did revenue change from January to February?"
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHOP = ROOT / 'tests' / 'fixtures' / 'ask_shop'
QUESTION = 'What was revenue in February 2026, and how did it compare with January?'


def project(directory: Path) -> Path:
    """The fixture copied into ``directory``, committed (data file columns come from git's
    listing) and built."""
    from konstruct import Project

    root = directory / 'shop'
    shutil.copytree(SHOP, root)
    environment = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    base = ['git', '-c', 'user.name=smoke', '-c', 'user.email=smoke@localhost', '-c', 'commit.gpgsign=false']
    for args in (['init', '--quiet'], ['add', '--all'], ['commit', '--quiet', '-m', 'fixture']):
        subprocess.run([*base, *args], cwd=root, env=environment, check=True, capture_output=True)
    Project(root).build(run_dbt=False, warehouses=False)
    return root


def main() -> int:
    from konstruct import Project
    from konstruct.interfaces.claude import (
        DEFAULT_EFFORT,
        DEFAULT_MODEL,
        EFFORTS,
        ClaudeError,
        ClaudeUnavailable,
    )

    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('question', nargs='?', default=QUESTION)
    parser.add_argument('--model', default=DEFAULT_MODEL)
    parser.add_argument('--effort', default=DEFAULT_EFFORT, choices=EFFORTS)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='konstruct-smoke-') as directory:
        root = project(Path(directory))
        try:
            answer = Project(root).ask(args.question, model=args.model, effort=args.effort)
        except ClaudeUnavailable as error:
            print(f'skipped: {error}')
            return 0
        except ClaudeError as error:
            print(f'failed: {error}', file=sys.stderr)
            return 1
        print(answer.text())
        print(f'\nstatus: {answer.status}')
        return 0 if answer.verified else 1


if __name__ == '__main__':
    sys.exit(main())
