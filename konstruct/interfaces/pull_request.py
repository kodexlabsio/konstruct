"""A public pull request on GitHub, read from its git objects into a temporary clone.

``konstruct review https://github.com/OWNER/REPO/pull/N`` reviews a pull request without a clone
of the user's own. The repository is cloned without its file contents (a blobless partial clone,
``--filter=blob:none --no-checkout``), the pull request's head is fetched from ``pull/N/head``, and
only the dbt project's directory is checked out, at the base and then at the head, so git fetches
the contents of that directory alone. The base is the merge base of the head with the pull
request's base branch, which the GitHub REST API names (with ``GITHUB_TOKEN`` when it is set);
without the API, the default branch is the base branch. Nothing from the repository is run: no
dbt, no package installation, no hook (a clone carries none), and Git LFS files stay pointers.
The clone is bounded in size and time and removed afterwards.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

SITE = 'https://github.com'
"""Where repositories are cloned from."""

API = 'https://api.github.com'
"""The GitHub REST API, which names a pull request's base branch."""

MAX_SIZE = 500
"""The default limit on the temporary clone, in megabytes."""

TIMEOUT = 600
"""The default limit on fetching the pull request, in seconds."""

_NAME = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})'
_REPO = r'[A-Za-z0-9._-]{1,100}'
_URL = re.compile(
    rf'^(?:https?://)?(?:www\.)?github\.com/(?P<owner>{_NAME})/(?P<repo>{_REPO})/pulls?/(?P<number>\d+)(?:[/?#].*)?$'
)
_SHORT = re.compile(rf'^(?P<owner>{_NAME})/(?P<repo>{_REPO})#(?P<number>\d+)$')
_PRIVATE = (
    'repository not found',
    'could not read username',
    'authentication failed',
    'terminal prompts disabled',
    'access denied',
    'could not read from remote repository',
)
_SKIP = frozenset({'dbt_packages', 'dbt_modules', 'node_modules', '.venv', 'venv', 'target', 'site-packages'})


class PullRequestError(Exception):
    """The pull request could not be fetched or holds nothing to review."""


@dataclass(frozen=True)
class PullRequest:
    """A pull request on GitHub, by repository and number."""

    owner: str
    repo: str
    number: int

    @property
    def name(self) -> str:
        """``OWNER/REPO#N``."""
        return f'{self.owner}/{self.repo}#{self.number}'

    @property
    def url(self) -> str:
        """The pull request's page."""
        return f'https://github.com/{self.owner}/{self.repo}/pull/{self.number}'


def parse(text: str) -> PullRequest | None:
    """The pull request ``text`` names, as ``https://github.com/OWNER/REPO/pull/N`` (with or
    without the scheme, and with anything after the number, such as ``/files``) or
    ``OWNER/REPO#N``; None when it names none."""
    found = _URL.match(text.strip()) or _SHORT.match(text.strip())
    if not found:
        return None
    repo = found['repo'].removesuffix('.git')
    if repo in ('', '.', '..') or int(found['number']) == 0:
        return None
    return PullRequest(found['owner'], repo, int(found['number']))


@dataclass(frozen=True)
class Fetched:
    """The pull request in its temporary clone: the dbt project's directory checked out at the head."""

    root: Path
    """The dbt project's directory in the clone."""
    project: str
    """That directory, relative to the repository (``.`` for the top)."""
    base: str
    """The merge base of the head with the base branch, as a full hash."""
    head: str
    """The pull request's head commit, as a full hash."""
    others: tuple[str, ...] = ()
    """The other dbt projects whose SQL the pull request changes."""


class _Git:
    """git in the clone, bounded by a deadline and by the size of the clone's directory."""

    def __init__(self, directory: Path, max_bytes: int, deadline: float, pull: PullRequest) -> None:
        self.directory = directory
        self.max_bytes = max_bytes
        self.deadline = deadline
        self.pull = pull
        # No prompt for a password (a private repository fails instead), and Git LFS files are
        # kept as the pointers the commit holds rather than downloaded.
        self.env = {
            **os.environ,
            'GIT_TERMINAL_PROMPT': '0',
            'GCM_INTERACTIVE': 'never',
            'GIT_LFS_SKIP_SMUDGE': '1',
        }

    def __call__(self, *args: str, where: Path | None = None) -> subprocess.CompletedProcess[str]:
        """Run git, stopping it when the clone outgrows its limit or the time runs out."""
        command = ['git', *(['-C', str(where)] if where else []), *args]
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            process = subprocess.Popen(
                command, stdout=out, stderr=err, env=self.env, stdin=subprocess.DEVNULL
            )
            while True:
                try:
                    process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    problem = self._over()
                    if problem:
                        process.kill()
                        process.wait()
                        raise PullRequestError(problem) from None
            out.seek(0)
            err.seek(0)
            result = subprocess.CompletedProcess(
                command,
                process.returncode,
                out.read().decode(errors='replace'),
                err.read().decode(errors='replace'),
            )
        problem = self._over()
        if problem:
            raise PullRequestError(problem)
        return result

    def _over(self) -> str | None:
        if time.monotonic() > self.deadline:
            return f'fetching {self.pull.name} took too long; allow more time with --timeout'
        size = _size(self.directory)
        if size > self.max_bytes:
            return (
                f'{self.pull.name} needs more than {self.max_bytes // 1_000_000} MB to fetch; '
                'allow more with --max-size'
            )
        return None


def _size(directory: Path) -> int:
    total = 0
    for parent, _, names in os.walk(directory):
        for name in names:
            with suppress(OSError):
                total += (Path(parent) / name).lstat().st_size
    return total


def _api(path: str) -> Any:
    """A document from the GitHub REST API, with ``GITHUB_TOKEN`` when it is set."""
    request = urllib.request.Request(
        f'{API}{path}',
        headers={'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'},
    )
    token = os.environ.get('GITHUB_TOKEN')
    if token:
        request.add_header('Authorization', f'Bearer {token}')
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _base_branch(pull: PullRequest) -> tuple[str, str] | None:
    """The pull request's base branch and its commit, from the API, or None when the API cannot
    say (no network, a limit on requests without a token)."""
    try:
        document = _api(f'/repos/{pull.owner}/{pull.repo}/pulls/{pull.number}')
        base = document['base']
        return str(base['ref']), str(base['sha'])
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None


def _merge_base(git: _Git, clone: Path, pull: PullRequest, head: str) -> str:
    """The commit the pull request is compared with: the merge base of its head with its base branch.

    A pull request merged with a merge commit has its head in the base branch's history, so the
    merge base with the branch as it is now would be the head itself: the base is then taken at
    the merge commit's first parent, the base branch as it was when the pull request merged."""
    branch = _base_branch(pull)
    tip: str | None = None
    if branch is not None:
        ref, sha = branch
        if git('cat-file', '-e', f'{sha}^{{commit}}', where=clone).returncode != 0:
            git('fetch', '--quiet', '--no-tags', 'origin', sha, where=clone)
        if git('cat-file', '-e', f'{sha}^{{commit}}', where=clone).returncode == 0:
            tip = sha
        elif git('rev-parse', '--verify', '--quiet', f'origin/{ref}', where=clone).returncode == 0:
            tip = f'origin/{ref}'
    if tip is None:
        found = git('rev-parse', '--verify', '--quiet', 'origin/HEAD', where=clone)
        if found.returncode != 0:
            raise PullRequestError(f'{pull.name}: the repository has no default branch to compare with')
        tip = 'origin/HEAD'
    merged = git(
        'rev-list', '--first-parent', '--ancestry-path', f'{head}..{tip}', where=clone
    ).stdout.split()
    if merged:
        tip = f'{merged[-1]}^1'
    base = git('merge-base', tip, head, where=clone)
    if base.returncode != 0 or not base.stdout.strip():
        raise PullRequestError(f'{pull.name}: its head shares no history with its base branch')
    return base.stdout.strip()


def _projects(names: list[str]) -> list[str]:
    """The directories holding a ``dbt_project.yml``, outside installed packages."""
    found = []
    for name in names:
        path = PurePosixPath(name)
        if path.name == 'dbt_project.yml' and not set(path.parts) & _SKIP:
            found.append(path.parent.as_posix())
    return found


def _owner(path: str, projects: list[str]) -> str | None:
    """The innermost project holding ``path``."""
    holding = [p for p in projects if p == '.' or path.startswith(p + '/')]
    return max(holding, key=lambda p: 0 if p == '.' else p.count('/') + 1, default=None)


def choose(
    projects: list[str], changed: list[str], wanted: str | None, pull: PullRequest
) -> tuple[str, list[str]]:
    """The dbt project to review, and the others whose SQL the pull request changes.

    The project whose SQL files the pull request changes most is reviewed, or ``wanted``.

    Raises:
        PullRequestError: There is no dbt project, ``wanted`` is none, or no SQL file of the
            project changes.
    """
    if not projects:
        raise PullRequestError(f'{pull.name} has no dbt project: no dbt_project.yml at its head')
    sql = [p for p in changed if p.endswith('.sql') and not set(PurePosixPath(p).parts) & _SKIP]
    if not sql:
        raise PullRequestError(f'{pull.name} changes no SQL file, so no business number can change meaning')
    counts: dict[str, int] = {}
    for path in sql:
        owner = _owner(path, projects)
        if owner is not None:
            counts[owner] = counts.get(owner, 0) + 1
    if wanted is not None:
        cleaned = PurePosixPath(wanted.strip().strip('/') or '.').as_posix()
        if cleaned not in projects:
            raise PullRequestError(
                f'{pull.name} has no dbt_project.yml in {cleaned}; its dbt projects are in '
                + ', '.join(sorted(projects))
            )
        if cleaned not in counts:
            raise PullRequestError(f'{pull.name} changes no SQL file of the dbt project in {cleaned}')
        return cleaned, sorted(set(counts) - {cleaned})
    if not counts:
        raise PullRequestError(
            f'{pull.name} changes no SQL file of a dbt project; its dbt projects are in '
            + ', '.join(sorted(projects))
        )
    chosen = max(sorted(counts), key=lambda p: counts[p])
    return chosen, sorted(set(counts) - {chosen})


@contextmanager
def fetch(
    pull: PullRequest,
    *,
    project: str | None = None,
    max_size: int = MAX_SIZE,
    timeout: float = TIMEOUT,
) -> Iterator[Fetched]:
    """Fetch ``pull`` into a temporary clone, removed when the context ends.

    Args:
        pull: The pull request.
        project: The dbt project's directory in the repository; by default, the one whose SQL
            files the pull request changes most.
        max_size: The most the clone may take on disk, in megabytes.
        timeout: The most time fetching may take, in seconds.

    Raises:
        PullRequestError: The repository is private or missing, the pull request does not exist,
            a limit was reached, there is no dbt project, or the pull request changes no SQL.
    """
    scratch = Path(tempfile.mkdtemp(prefix='konstruct-pr-'))
    try:
        git = _Git(scratch, max_size * 1_000_000, time.monotonic() + timeout, pull)
        clone = scratch / pull.repo
        cloned = git(
            'clone',
            '--quiet',
            '--filter=blob:none',
            '--no-checkout',
            '--no-tags',
            f'{SITE}/{pull.owner}/{pull.repo}.git',
            str(clone),
        )
        if cloned.returncode != 0:
            if any(sign in cloned.stderr.lower() for sign in _PRIVATE):
                raise PullRequestError(
                    f'{pull.owner}/{pull.repo} could not be read: it is private or does not exist; '
                    'for a private repository, clone it and run konstruct review --base in the clone'
                )
            raise PullRequestError(f'could not clone {pull.owner}/{pull.repo}: {_last(cloned.stderr)}')
        fetched = git('fetch', '--quiet', '--no-tags', 'origin', f'pull/{pull.number}/head', where=clone)
        if fetched.returncode != 0:
            raise PullRequestError(f'{pull.owner}/{pull.repo} has no pull request {pull.number}')
        head = git('rev-parse', 'FETCH_HEAD^{commit}', where=clone).stdout.strip()
        base = _merge_base(git, clone, pull, head)
        changed = git('diff', '--no-renames', '--name-only', '-z', base, head, where=clone).stdout.split('\0')
        names = git('ls-tree', '-r', '-z', '--name-only', '--full-tree', head, where=clone).stdout.split('\0')
        chosen, others = choose(_projects(names), [c for c in changed if c], project, pull)
        # Only the project's directory is checked out: at the base first, then at the head, so
        # git fetches the contents both sides need in a batch each.
        if chosen != '.':
            git('sparse-checkout', 'set', '--cone', '--', chosen, where=clone)
        for commit in (base, head):
            done = git(
                '-c', 'advice.detachedHead=false', 'checkout', '--quiet', '--detach', commit, where=clone
            )
            if done.returncode != 0:
                raise PullRequestError(
                    f'could not check out {commit[:7]} of {pull.name}: {_last(done.stderr)}'
                )
        yield Fetched(clone / chosen if chosen != '.' else clone, chosen, base, head, tuple(others))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _last(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else 'git failed'
