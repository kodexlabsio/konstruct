"""A public pull request on GitHub, read from its git objects into a temporary clone.

``konstruct review https://github.com/OWNER/REPO/pull/N`` reviews a pull request without a clone
of the user's own. The repository is cloned as :mod:`konstruct.interfaces.github` clones it,
without its file contents, the pull request's head is fetched from ``pull/N/head``, and only the
dbt project's directory is checked out, at the base and then at the head, so git fetches the
contents of that directory alone. The base is the merge base of the head with the pull request's
base branch, which the GitHub REST API names (with ``GITHUB_TOKEN`` when it is set); without the
API, the default branch is the base branch, and the review says so. A head on the base branch's
own first-parent line, as a fast-forward merge leaves it, gives no sign of where the pull request
began, and is refused unless the API names a base before it. Nothing from the repository is run,
and the clone is bounded in size and time and removed afterwards.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from konstruct.interfaces import github
from konstruct.interfaces.github import MAX_SIZE, NAME, REPO, TIMEOUT, FetchError, Git

__all__ = ['MAX_SIZE', 'TIMEOUT', 'FetchError', 'Fetched', 'PullRequest', 'choose', 'fetch', 'parse']

API = 'https://api.github.com'
"""The GitHub REST API, which names a pull request's base branch."""

_URL = re.compile(
    rf'^(?:https?://)?(?:www\.)?github\.com/(?P<owner>{NAME})/(?P<repo>{REPO})/pulls?/(?P<number>\d+)(?:[/?#].*)?$'
)
_SHORT = re.compile(rf'^(?P<owner>{NAME})/(?P<repo>{REPO})#(?P<number>\d+)$')
_HASH = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')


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
    notes: tuple[str, ...] = ()
    """What the reader should know about how the base was chosen."""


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
    say (no network, a limit on requests without a token) or answers with what is not a branch
    and a full hash: both are passed to git, where a leading dash would make an option of them."""
    try:
        document = _api(f'/repos/{pull.owner}/{pull.repo}/pulls/{pull.number}')
        base = document['base']
        ref, sha = str(base['ref']), str(base['sha'])
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None
    if not _HASH.fullmatch(sha) or not ref or ref.startswith('-') or not ref.isprintable():
        return None
    return ref, sha


def _merge_base(git: Git, clone: Path, pull: PullRequest, head: str) -> tuple[str, tuple[str, ...]]:
    """The commit the pull request is compared with: the merge base of its head with its base
    branch, and what the reader should know about how it was chosen.

    A pull request merged with a merge commit has its head in the base branch's history, so the
    merge base with the branch as it is now would be the head itself: the base is then taken at
    the first parent of the commit through which the head entered the branch's first-parent line,
    the base branch as it was when the change reached it. A head on that line itself, as a
    fast-forward merge or the branch pushed as the base branch leaves it, gives no sign of where
    the pull request began, so it is refused rather than compared with itself or a commit of its
    own."""
    branch = _base_branch(pull)
    tip: str | None = None
    name = ''
    notes: tuple[str, ...] = ()
    if branch is not None:
        ref, sha = branch
        name = ref
        if git('cat-file', '-e', f'{sha}^{{commit}}', where=clone).returncode != 0:
            git('fetch', '--quiet', '--no-tags', 'origin', sha, where=clone)
        if git('cat-file', '-e', f'{sha}^{{commit}}', where=clone).returncode == 0:
            tip = sha
        elif git('rev-parse', '--verify', '--quiet', f'origin/{ref}', where=clone).returncode == 0:
            tip = f'origin/{ref}'
    if tip is None:
        found = git('rev-parse', '--verify', '--quiet', 'origin/HEAD', where=clone)
        if found.returncode != 0:
            raise FetchError(f'{pull.name}: the repository has no default branch to compare with')
        tip = 'origin/HEAD'
        default = git('rev-parse', '--abbrev-ref', 'origin/HEAD', where=clone).stdout.strip()
        name = default.removeprefix('origin/') or 'the default branch'
        if branch is None:
            notes = (
                f"GitHub's API did not name the base branch of {pull.name}, so it is compared with "
                f'the default branch, {name}; if it was opened against another branch, set GITHUB_TOKEN '
                'and review it again',
            )
    # The first-parent line is walked whole, and the commits that contain the head are found
    # without it: a head merged into another branch first (a staging branch, say) reaches the
    # base branch through a second parent further down, which a first-parent walk never sees.
    contains = set(git('rev-list', '--ancestry-path', f'{head}..{tip}', where=clone).stdout.split())
    line = git('rev-list', '--first-parent', f'{head}..{tip}', where=clone).stdout.split()
    merged = [c for c in line if c in contains]
    if merged:
        tip = f'{merged[-1]}^1'
    base = git('merge-base', tip, head, where=clone)
    if base.returncode != 0 or not base.stdout.strip():
        raise FetchError(f'{pull.name}: its head shares no history with its base branch')
    if base.stdout.strip() == head:
        # The oldest commit of that line after the head has the head as its first parent: the
        # pull request's own commits are then on the line too, and nothing marks the first.
        ask = (
            "review it with GitHub's API (set GITHUB_TOKEN)"
            if branch is None
            else "GitHub's API names no base before it"
        )
        raise FetchError(
            f'{pull.name}: its head is on the first-parent line of {name}, as a fast-forward merge leaves '
            f'it, so the commit it began from cannot be told from git; {ask}, or clone the repository and '
            'run konstruct review --base BASE --head HEAD there'
        )
    return base.stdout.strip(), notes


def choose(
    projects: list[str], changed: list[str], wanted: str | None, pull: PullRequest
) -> tuple[str, list[str]]:
    """The dbt project to review, and the others whose SQL the pull request changes.

    The project whose SQL files the pull request changes most is reviewed, or ``wanted``. A macro
    is a SQL file, and ``dbt_project.yml`` counts as one: its vars and configuration change what
    the models render to without a model's file changing.

    Raises:
        FetchError: There is no dbt project, ``wanted`` is none, or no SQL file of the
            project changes.
    """
    if not projects:
        raise FetchError(f'{pull.name} has no dbt project: no dbt_project.yml at its head')
    reviewed = [
        p
        for p in changed
        if (p.endswith('.sql') or PurePosixPath(p).name == 'dbt_project.yml')
        and not set(PurePosixPath(p).parts) & github.SKIP
    ]
    if not reviewed:
        raise FetchError(
            f'{pull.name} changes no SQL file or dbt_project.yml, so no business number can change meaning'
        )
    counts: dict[str, int] = {}
    for path in reviewed:
        found = github.owner(path, projects)
        if found is not None:
            counts[found] = counts.get(found, 0) + 1
    if wanted is not None:
        cleaned = github.cleaned(wanted)
        if cleaned not in projects:
            raise FetchError(
                f'{pull.name} has no dbt_project.yml in {cleaned}; its dbt projects are in '
                + ', '.join(sorted(projects))
            )
        if cleaned not in counts:
            raise FetchError(f'{pull.name} changes no SQL file of the dbt project in {cleaned}')
        return cleaned, sorted(set(counts) - {cleaned})
    if not counts:
        raise FetchError(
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
        FetchError: The repository is private or missing, the pull request does not exist,
            a limit was reached, there is no dbt project, or the pull request changes no SQL.
    """
    with github.clone(
        pull.owner,
        pull.repo,
        pull.name,
        hint='for a private repository, clone it and run konstruct review --base in the clone',
        max_size=max_size,
        timeout=timeout,
    ) as (git, clone):
        fetched = git('fetch', '--quiet', '--no-tags', 'origin', f'pull/{pull.number}/head', where=clone)
        if fetched.returncode != 0:
            raise FetchError(f'{pull.owner}/{pull.repo} has no pull request {pull.number}')
        head = git('rev-parse', 'FETCH_HEAD^{commit}', where=clone).stdout.strip()
        base, notes = _merge_base(git, clone, pull, head)
        changed = git('diff', '--no-renames', '--name-only', '-z', base, head, where=clone).stdout.split('\0')
        names = github.files(git, clone, head)
        chosen, others = choose(github.projects(names), [c for c in changed if c], project, pull)
        # Only the project's directory is checked out: at the base first, then at the head, so
        # git fetches the contents both sides need in a batch each.
        github.check_out(git, clone, chosen, [base, head])
        yield Fetched(clone / chosen if chosen != '.' else clone, chosen, base, head, tuple(others), notes)
