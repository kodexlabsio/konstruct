"""A public repository on GitHub, read from its git objects into a temporary clone.

``konstruct build https://github.com/OWNER/REPO`` builds a repository's dbt project without a clone
of the user's own, and ``konstruct review`` a pull request (see
:mod:`konstruct.interfaces.pull_request`). Both clone the repository into a temporary directory
without its file contents (a blobless partial clone, ``--filter=blob:none --no-checkout``) and
check out only the dbt project's directory, so git fetches the contents of that directory alone. A
build needs one commit, so its clone is also shallow. Nothing from the repository is run: no dbt,
no ``dbt deps`` (:mod:`konstruct.inputs.packages` fetches the macros of the project's packages
itself), no hook (a clone carries none), and Git LFS files stay pointers. The
clone is bounded in size and time and removed afterwards.
"""

from __future__ import annotations

import _thread
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import Any

SITE = 'https://github.com'
"""Where repositories are cloned from."""

MAX_SIZE = 500
"""The default limit on the temporary clone, in megabytes."""

TIMEOUT = 600
"""The default limit on fetching and building (or reviewing), in seconds."""

NAME = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})'
"""An owner's name on GitHub."""

REPO = r'[A-Za-z0-9._-]{1,100}'
"""A repository's name on GitHub."""

# A branch, tag or commit: never an option to git (a leading -) or a refspec (a : or a leading +).
_REF = r'[A-Za-z0-9_.][A-Za-z0-9_./+-]{0,254}'
_URL = re.compile(
    rf'^(?:https?://)?(?:www\.)?github\.com/(?P<owner>{NAME})/(?P<repo>{REPO}?)/?(?:@(?P<ref>{_REF}))?$'
)
_SHORT = re.compile(rf'^(?P<owner>{NAME})/(?P<repo>{REPO}?)(?:@(?P<ref>{_REF}))?$')
_HASH = re.compile(r'[0-9a-fA-F]{4,39}')
_PRIVATE = (
    'repository not found',
    'could not read username',
    'authentication failed',
    'terminal prompts disabled',
    'access denied',
    'could not read from remote repository',
)
SKIP = frozenset({'dbt_packages', 'dbt_modules', 'node_modules', '.venv', 'venv', 'target', 'site-packages'})
"""Directories of installed packages and build output, whose dbt projects and SQL are not the repository's own."""


class FetchError(Exception):
    """A repository or pull request on GitHub could not be fetched, or holds nothing to read."""


class Unreadable(FetchError):
    """The repository is private or does not exist."""


@dataclass(frozen=True)
class Repository:
    """A repository on GitHub, at a branch, tag or commit or, without ``ref``, its default branch."""

    owner: str
    repo: str
    ref: str | None = None

    @property
    def name(self) -> str:
        """``OWNER/REPO``, with ``@REF`` when a ref is given."""
        return f'{self.owner}/{self.repo}' + (f'@{self.ref}' if self.ref else '')

    @property
    def url(self) -> str:
        """The repository's page."""
        return f'https://github.com/{self.owner}/{self.repo}'


def parse(text: str) -> Repository | None:
    """The repository ``text`` names, as ``https://github.com/OWNER/REPO`` (with or without the
    scheme) or ``OWNER/REPO``, either followed by ``@REF`` for a branch, tag or commit; None when it
    names none."""
    found = _URL.match(text.strip()) or _SHORT.match(text.strip())
    if not found:
        return None
    repo = found['repo'].removesuffix('.git')
    if repo in ('', '.', '..'):
        return None
    return Repository(found['owner'], repo, found['ref'])


@dataclass(frozen=True)
class Checkout:
    """A repository in its temporary clone: the dbt project's directory checked out at one commit."""

    root: Path
    """The dbt project's directory in the clone."""
    project: str
    """That directory, relative to the repository (``.`` for the top)."""
    commit: str
    """The commit checked out, as a full hash."""
    others: tuple[str, ...] = ()
    """The repository's other dbt projects."""


# What in the environment would have git read the user's own configuration (a URL rewrite, a
# credential helper), ask a program for a password, or work in another repository.
_INHERITED = frozenset(
    {
        'GIT_CONFIG',
        'GIT_CONFIG_PARAMETERS',
        'GIT_CONFIG_COUNT',
        'GIT_ASKPASS',
        'SSH_ASKPASS',
        'GIT_DIR',
        'GIT_WORK_TREE',
        'GIT_INDEX_FILE',
        'GIT_COMMON_DIR',
        'GIT_OBJECT_DIRECTORY',
        'GIT_ALTERNATE_OBJECT_DIRECTORIES',
        'GIT_NAMESPACE',
    }
)


def protocols() -> list[str]:
    """The options that let git reach the site by its own protocol alone (https for GitHub), and
    follow no redirect, so no URL, rewritten or redirected, takes a fetch anywhere else. GitHub
    serves a renamed or moved repository at its old URL without one."""
    return [
        '-c',
        'protocol.allow=never',
        '-c',
        f'protocol.{SITE.split(":", 1)[0]}.allow=always',
        '-c',
        'http.followRedirects=false',
    ]


class Git:
    """git in a clone, bounded by a deadline and by the size of the clone's directory. ``options``
    says how to allow more of each, for the messages, when a limit is reached."""

    def __init__(
        self,
        directory: Path,
        max_bytes: int,
        deadline: float,
        label: str,
        options: tuple[str, str] = ('--timeout', '--max-size'),
    ) -> None:
        self.directory = directory
        self.max_bytes = max_bytes
        self.deadline = deadline
        self.label = label
        self.options = options
        # None of the user's git configuration is read (the system's, the global one, or one the
        # environment gives), so a URL rewrite or credential helper there cannot change what is
        # fetched or send a credential with it. No prompt for a password (a private repository
        # fails instead), and Git LFS files are kept as the pointers the commit holds rather
        # than downloaded.
        self.env = {
            **{
                name: value
                for name, value in os.environ.items()
                if name not in _INHERITED and not name.startswith(('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_'))
            },
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_TERMINAL_PROMPT': '0',
            'GCM_INTERACTIVE': 'never',
            'GIT_LFS_SKIP_SMUDGE': '1',
        }

    def __call__(self, *args: str, where: Path | None = None) -> subprocess.CompletedProcess[str]:
        """Run git, stopping it when the clone outgrows its limit or the time runs out."""
        # On every command, as a checkout of a partial clone fetches the contents it needs.
        command = ['git', *protocols(), *(['-C', str(where)] if where else []), *args]
        # Past the deadline, or the limit, git is not started at all.
        problem = self._over()
        if problem:
            raise FetchError(problem)
        with (
            # git reads ~/.netrc (and on Windows _netrc) whatever its configuration says, and sends
            # the password it holds for a host to that host, so git's home is an empty directory
            # of its own: no credential of the user's goes with a fetch the repository chose.
            tempfile.TemporaryDirectory(prefix='konstruct-git-home-') as home,
            tempfile.TemporaryFile() as out,
            tempfile.TemporaryFile() as err,
        ):
            env = {**self.env, 'HOME': home, 'USERPROFILE': home, 'XDG_CONFIG_HOME': home}
            process = subprocess.Popen(command, stdout=out, stderr=err, env=env, stdin=subprocess.DEVNULL)
            try:
                while True:
                    try:
                        process.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        problem = self._over()
                        if problem:
                            raise FetchError(problem) from None
            except BaseException:
                # Stopped by a limit, Ctrl-C or the time the whole command has (time_limit).
                process.kill()
                process.wait()
                raise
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
            raise FetchError(problem)
        return result

    def _over(self) -> str | None:
        timeout, max_size = self.options
        if time.monotonic() > self.deadline:
            return f'fetching {self.label} took too long' + (
                f'; allow more time with {timeout}' if timeout else ''
            )
        size = _size(self.directory)
        if size > self.max_bytes:
            return f'{self.label} needs more than {self.max_bytes // 1_000_000} MB to fetch' + (
                f'; allow more with {max_size}' if max_size else ''
            )
        return None


class _Expired(BaseException):
    """The time a :func:`time_limit` allows ran out: a BaseException, as KeyboardInterrupt is, so
    no handler for ordinary errors on the way catches it."""


@contextmanager
def time_limit(seconds: float, label: str) -> Iterator[None]:
    """Stop the work inside the block once ``seconds`` have passed, as Ctrl-C would stop it, so
    what it opened is closed on the way out (the temporary clone, git, the build's workers).

    The main thread is interrupted with SIGINT, which wakes it from a wait; the signal is told
    apart from Ctrl-C, which still interrupts as before. Off the main thread nothing can be
    interrupted, and only the clone's own limit applies.

    Raises:
        FetchError: The time ran out.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)
    lock = threading.Lock()
    # sent: the signal for the time running out was sent; taken: it reached the handler;
    # guarded: the block, or what follows it here, runs, so the handler stops it.
    state = {'running': True, 'sent': False, 'taken': False, 'guarded': True}

    def expire() -> None:
        with lock:
            if state['running']:
                state['sent'] = True
                if hasattr(signal, 'pthread_kill'):
                    signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGINT)
                else:  # Windows: no signal to send a thread, so the next check in the interpreter
                    _thread.interrupt_main(signal.SIGINT)

    def handler(number: int, frame: FrameType | None) -> None:
        if state['sent'] and not state['taken']:
            state['taken'] = True
            if state['guarded']:
                state['guarded'] = False
                raise _Expired
            return  # arrived after the block, which has already stopped
        _forward(previous, number, frame)

    signal.signal(signal.SIGINT, handler)
    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    try:
        try:
            yield
        finally:
            with lock:
                state['running'] = False
            timer.cancel()
        if state['sent'] and state['guarded']:
            state['guarded'] = False
            raise _Expired
    except _Expired:
        raise FetchError(
            f'fetching and building {label} took longer than {seconds:g}s; allow more time with --timeout'
        ) from None
    finally:
        state['guarded'] = False
        # A signal sent but not yet handled finds this handler, which drops it; any later one
        # it passes on as the handler before it would have taken it.
        if not state['sent'] or state['taken']:
            signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)


def _forward(
    previous: Callable[[int, FrameType | None], Any] | int | None, number: int, frame: FrameType | None
) -> None:
    """Handle SIGINT as the handler before :func:`time_limit`'s would have."""
    if callable(previous):
        previous(number, frame)
    elif previous != signal.SIG_IGN:
        raise KeyboardInterrupt


_BLOCK = 4096
"""The room a file or a folder takes on disk at the least, in bytes."""


def _size(directory: Path) -> int:
    """The room ``directory`` takes on disk: each file in whole blocks, and each folder a block, so
    that countless empty files count as what they take."""
    total = 0
    for parent, folders, names in os.walk(directory):
        total += _BLOCK * len(folders)
        for name in names:
            with suppress(OSError):
                size = (Path(parent) / name).lstat().st_size
                total += max(-(-size // _BLOCK), 1) * _BLOCK
    return total


@contextmanager
def clone(
    owner: str,
    repo: str,
    label: str,
    *,
    hint: str,
    max_size: int,
    timeout: float,
    shallow: bool = False,
) -> Iterator[tuple[Git, Path]]:
    """``OWNER/REPO`` cloned without its files' contents or tags into a temporary directory, removed
    when the context ends, with git bounded by ``max_size`` megabytes and ``timeout`` seconds.

    Args:
        owner: The repository's owner.
        repo: The repository's name.
        label: What is fetched, as the messages name it.
        hint: What to do instead when the repository is private.
        max_size: The most the clone may take on disk, in megabytes.
        timeout: The most time fetching may take, in seconds.
        shallow: Fetch only the default branch's last commit.

    Raises:
        FetchError: The repository is private or missing, or a limit was reached.
    """
    scratch = Path(tempfile.mkdtemp(prefix='konstruct-github-'))
    try:
        git = Git(scratch, max_size * 1_000_000, time.monotonic() + timeout, label)
        directory = scratch / repo
        cloned = git(
            'clone',
            '--quiet',
            '--filter=blob:none',
            '--no-checkout',
            '--no-tags',
            *(['--depth', '1'] if shallow else []),
            f'{SITE}/{owner}/{repo}.git',
            str(directory),
        )
        if cloned.returncode != 0:
            if any(sign in cloned.stderr.lower() for sign in _PRIVATE):
                raise Unreadable(f'{owner}/{repo} could not be read: it is private or does not exist; {hint}')
            raise FetchError(f'could not clone {owner}/{repo}: {last(cloned.stderr)}')
        yield git, directory
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def check_out(git: Git, directory: Path, project: str, commits: Sequence[str]) -> None:
    """Check out only ``project``'s directory of the clone in ``directory``, with the files
    directly in each folder above it and the CI workflows of each (``.github/workflows``), where
    the build reads the dbt adapter the repository installs (:func:`konstruct.inputs.dialect.infer`),
    at each of ``commits`` in turn, so git fetches the contents each needs in a batch.

    Raises:
        FetchError: A commit could not be checked out.
    """
    if project != '.':
        workflows = [
            (folder / '.github' / 'workflows').as_posix() for folder in PurePosixPath(project).parents
        ]
        git('sparse-checkout', 'set', '--cone', '--', project, *workflows, where=directory)
    for commit in commits:
        done = git(
            '-c', 'advice.detachedHead=false', 'checkout', '--quiet', '--detach', commit, where=directory
        )
        if done.returncode != 0:
            raise FetchError(f'could not check out {commit[:7]} of {git.label}: {last(done.stderr)}')


def files(git: Git, directory: Path, commit: str) -> list[str]:
    """The paths of the files in ``commit``, from the repository's top."""
    listed = git('ls-tree', '-r', '-z', '--name-only', '--full-tree', commit, where=directory)
    return [name for name in listed.stdout.split('\0') if name]


def projects(names: list[str]) -> list[str]:
    """The directories holding a ``dbt_project.yml``, outside installed packages."""
    found = []
    for name in names:
        path = PurePosixPath(name)
        if path.name == 'dbt_project.yml' and not set(path.parts) & SKIP:
            found.append(path.parent.as_posix())
    return found


def owner(path: str, projects: list[str]) -> str | None:
    """The innermost project holding ``path``."""
    holding = [p for p in projects if p == '.' or path.startswith(p + '/')]
    return max(holding, key=lambda p: 0 if p == '.' else p.count('/') + 1, default=None)


def sql_counts(names: list[str], projects: list[str]) -> dict[str, int]:
    """The number of SQL files of each project among ``names``, outside installed packages."""
    counts: dict[str, int] = {}
    for path in names:
        if path.endswith('.sql') and not set(PurePosixPath(path).parts) & SKIP:
            found = owner(path, projects)
            if found is not None:
                counts[found] = counts.get(found, 0) + 1
    return counts


def cleaned(wanted: str) -> str:
    """A project's directory as given (``--project-dir``), as the repository names it."""
    return PurePosixPath(wanted.strip().strip('/') or '.').as_posix()


def choose(projects: list[str], names: list[str], wanted: str | None, label: str) -> tuple[str, list[str]]:
    """The dbt project to build, and the repository's others outside its directory (a build
    reads those inside it too).

    The project with the most SQL files is built, the one nearest the top on a tie, or ``wanted``.

    Raises:
        FetchError: There is no dbt project, or ``wanted`` is none.
    """
    if not projects:
        raise FetchError(f'{label} has no dbt project: no dbt_project.yml in it')
    if wanted is not None:
        chosen = cleaned(wanted)
        if chosen not in projects:
            raise FetchError(
                f'{label} has no dbt_project.yml in {chosen}; its dbt projects are in '
                + ', '.join(sorted(projects))
            )
    else:
        counts = sql_counts(names, projects)
        chosen = max(sorted(projects), key=lambda p: (counts.get(p, 0), -len(PurePosixPath(p).parts)))
    inside = '' if chosen == '.' else chosen + '/'
    return chosen, sorted(p for p in projects if p != chosen and not (p + '/').startswith(inside))


@contextmanager
def fetch(
    repository: Repository,
    *,
    project: str | None = None,
    max_size: int = MAX_SIZE,
    timeout: float = TIMEOUT,
) -> Iterator[Checkout]:
    """Fetch ``repository``'s dbt project into a temporary clone, removed when the context ends.

    Args:
        repository: The repository, at its ref or its default branch.
        project: The dbt project's directory in the repository; by default, the one with the most
            SQL files.
        max_size: The most the clone may take on disk, in megabytes.
        timeout: The most time fetching may take, in seconds.

    Raises:
        FetchError: The repository is private, missing or empty, it has no such ref, a limit was
            reached, or there is no dbt project.
    """
    with clone(
        repository.owner,
        repository.repo,
        repository.name,
        hint='for a private repository, clone it and run konstruct build in the clone',
        max_size=max_size,
        timeout=timeout,
        shallow=True,
    ) as (git, directory):
        if repository.ref:
            fetched = git(
                'fetch', '--quiet', '--depth', '1', '--no-tags', 'origin', repository.ref, where=directory
            )
            if fetched.returncode != 0:
                short = ' (give a commit by its full hash)' if _HASH.fullmatch(repository.ref) else ''
                raise FetchError(
                    f'{repository.owner}/{repository.repo} has no branch, tag or commit {repository.ref}{short}'
                )
            tip = 'FETCH_HEAD'
        else:
            tip = 'HEAD'
        found = git('rev-parse', '--verify', '--quiet', f'{tip}^{{commit}}', where=directory)
        if found.returncode != 0:
            raise FetchError(f'{repository.name} is empty: it has no commit')
        commit = found.stdout.strip()
        names = files(git, directory, commit)
        chosen, others = choose(projects(names), names, project, repository.name)
        check_out(git, directory, chosen, [commit])
        yield Checkout(directory / chosen if chosen != '.' else directory, chosen, commit, tuple(others))


def last(text: str) -> str:
    """The last line git wrote, for a message."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else 'git failed'
