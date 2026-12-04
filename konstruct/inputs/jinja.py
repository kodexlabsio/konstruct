"""Render dbt model SQL without dbt: Jinja with ref, source, var, config, the project's macros and
its packages' macros, and adapter.dispatch.

Konstruct uses dbt's compiled SQL when it has it. This renderer is for SQL dbt has not compiled: the
other side of a `konstruct diff`, or a project whose artefacts are missing. It runs in a sandbox, never
touches a database, and stands in for anything that would (run_query, statement, load_result) with
an empty result. It is part of the native core (``konstruct._core``, the Rust crate in
``src/jinja/``); this module is where the rest of Konstruct imports it from.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct import _core

if TYPE_CHECKING:
    from konstruct.inputs.packages import Package


def project_vars(
    project_root: Path,
    project_name: str | None = None,
    packages: Collection[str] = (),
    given: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The values ``var()`` gives in a dbt project's own models: ``given`` (the vars of
    ``--vars`` or ``[dbt] vars``, as ``dbt build --vars`` gives them, for every package) over
    ``vars`` in its dbt_project.yml, those set for every package, and over them those set under
    the project's name. dbt picks a var by the package of the model it compiles, so a macro, a
    package's included, sees these in the project's models; a block under the name of one of
    ``packages`` is for that package's own models, which are not rendered here, and is not a var.
    A value that is itself a template (``{{ env_var(...) }}``), in dbt_project.yml or ``given``, is
    dbt's to render, with what only dbt has, so it is not known here (:func:`templated_vars` names
    them). Only read, as data; nothing in them runs.
    """
    found = {**_project_vars(project_root, project_name, packages), **(given or {})}
    return {k: v for k, v in found.items() if not _templated(v)}


def templated_vars(
    project_root: Path,
    project_name: str | None = None,
    packages: Collection[str] = (),
    given: Mapping[str, Any] | None = None,
) -> set[str]:
    """The vars set to a template, which :func:`project_vars` leaves out: what ``var()`` gives for
    them is dbt's to render, and a default does not stand in for it. A var ``given`` (by
    ``--vars`` or ``[dbt] vars``) goes over what dbt_project.yml sets it to, as it does in dbt."""
    found = {**_project_vars(project_root, project_name, packages), **(given or {})}
    return {k for k, v in found.items() if _templated(v)}


def _project_vars(project_root: Path, project_name: str | None, packages: Collection[str]) -> dict[str, Any]:
    """The vars dbt_project.yml sets, for :func:`project_vars` and :func:`templated_vars`."""
    import yaml

    from konstruct.core import yamlio

    try:
        config = yamlio.read(project_root / 'dbt_project.yml') or {}
    except (OSError, yaml.YAMLError):
        return {}
    values = config.get('vars') if isinstance(config, dict) else None
    if not isinstance(values, dict):
        return {}
    name = project_name or (config.get('name') if isinstance(config.get('name'), str) else None)
    scoped = {*packages, *([name] if name else [])}
    found = {str(k): v for k, v in values.items() if not (isinstance(v, dict) and k in scoped)}
    own = values.get(name) if name else None
    if isinstance(own, dict):
        found.update({str(k): v for k, v in own.items()})
    return found


def _templated(value: Any) -> bool:
    """Whether ``value`` holds text that dbt renders as Jinja."""
    if isinstance(value, str):
        return '{{' in value or '{%' in value
    if isinstance(value, dict):
        return any(_templated(v) for v in value.values())
    if isinstance(value, list):
        return any(_templated(v) for v in value)
    return False


def dispatch_order(project_root: Path) -> list[tuple[str, list[str]]]:
    """The packages ``adapter.dispatch`` searches for each macro namespace, in order, as
    ``dispatch`` in a dbt project's dbt_project.yml lists them::

        dispatch:
          - macro_namespace: dbt_utils
            search_order: ['my_project', 'dbt_utils']

    Only read, as data."""
    import yaml

    from konstruct.core import yamlio

    try:
        config = yamlio.read(project_root / 'dbt_project.yml') or {}
    except (OSError, yaml.YAMLError):
        return []
    entries = config.get('dispatch') if isinstance(config, dict) else None
    found = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        namespace, order = entry.get('macro_namespace'), entry.get('search_order')
        if isinstance(namespace, str) and isinstance(order, list) and all(isinstance(p, str) for p in order):
            found.append((namespace, list(order)))
    return found


def known_packages(project_root: Path, macro_packages: Iterable[str]) -> set[str]:
    """The packages ``project_vars`` takes a block under their name to be for: the installed ones
    and those the manifest's macros come from."""
    packages_dir = project_root / 'dbt_packages'
    installed = [p.name for p in packages_dir.iterdir() if p.is_dir()] if packages_dir.is_dir() else []
    return {*installed, *macro_packages}


class Renderer:
    """Renders models of one dbt project, with its macros and its packages' macros, for the target
    ``target_name`` (``prod`` by default: :func:`konstruct.inputs.dbt.target_name`): the packages
    installed in ``dbt_packages/``, or those Konstruct fetched (``packages``,
    :mod:`konstruct.inputs.packages`). ``target.schema`` and ``target.database`` are
    ``target_schema`` and ``target_database``; where one is not given it renders as nothing, and
    a render that reads it does not know every value it used (:meth:`render_known`)."""

    def __init__(
        self,
        project_root: Path,
        manifest: dict[str, Any],
        *,
        adapter_type: str | None = None,
        macro_paths: list[Path] | None = None,
        keep: Callable[[Iterable[Path]], list[Path]] | None = None,
        target_name: str | None = None,
        packages: Sequence[Package] | None = None,
        vars: Mapping[str, Any] | None = None,
        target_schema: str | None = None,
        target_database: str | None = None,
    ) -> None:
        macros = manifest.get('macros') or {}
        known = known_packages(
            project_root, (str(m.get('package_name')) for m in macros.values() if isinstance(m, dict))
        ) | {p.name for p in packages or ()}
        project_name = manifest.get('metadata', {}).get('project_name')
        self._core = _core.Renderer(
            project_root,
            manifest,
            adapter_type=adapter_type,
            macro_paths=macro_paths,
            keep=keep,
            variables=project_vars(project_root, project_name, known, vars),
            target_name=target_name,
            packages=None if packages is None else [p.spec() for p in packages],
            dispatch=dispatch_order(project_root),
            target_schema=target_schema,
            target_database=target_database,
        )
        self.adapter_type: str = self._core.adapter_type

    @classmethod
    def bare(cls) -> Renderer:
        """A renderer of a template that may use only Jinja2's own globals and what it defines
        itself, such as a filter of dbt's semantic layer: none of dbt's context (``var``,
        ``env_var``, ``run_query``, ``adapter``), no macro of the project or of a package, and a name
        it does not define, or an undefined value it writes or calls, fails the render."""
        renderer = cls.__new__(cls)
        renderer._core = _core.Renderer.bare()
        renderer.adapter_type = renderer._core.adapter_type
        return renderer

    @property
    def clashes(self) -> list[str]:
        """The packages whose macros are not used because each is named like a name of dbt's
        context (``ref``, ``source``, ``schema``), like the project or like one of the project's
        macros, which it would replace for every model."""
        return list(self._core.clashes)

    @property
    def unparsed(self) -> list[tuple[str, list[str]]]:
        """The macro files with macros that did not parse, each with those macros' names. dbt reads
        each top-level ``{% macro %}`` block of a file on its own and nothing outside them, so a
        tag outside every block costs nothing and the file's other macros are defined."""
        return list(self._core.unparsed)

    @property
    def unfollowed(self) -> list[tuple[str, str, int]]:
        """The project's overrides of ``ref`` and ``source`` with calls that could not be followed,
        each with why and how many: ``unknown`` (they failed, or read what the sandbox does not
        have, such as a method of dbt's Relation), ``depth`` (a call of an override beneath them
        was more than 8 calls deep) or ``arguments`` (one had more than 8 arguments, or one that
        is not text of up to 1,024 bytes, a number, a boolean or none). Those calls resolve as
        dbt's own ``ref`` or ``source``, which an override reaches as ``builtins.ref`` and
        ``builtins.source``."""
        return list(self._core.unfollowed)

    def render(self, sql: str) -> str:
        """The SQL of a model with its Jinja rendered. Raises ``ValueError`` for a template that does
        not parse or fails as it runs."""
        return self._core.render(sql)

    def render_known(self, sql: str) -> tuple[str, bool]:
        """The SQL rendered as :meth:`render` renders it, and whether the render knew every value it
        used: False when it stood in for a name, attribute or macro nothing defines, a ``var`` with
        no value and no default, an ``env_var`` with no default, or the type of an adapter no one
        named, where dbt would fail or read what Konstruct does not."""
        return self._core.render_known(sql)


def render_model(sql: str, renderer: Renderer | None, fallback: Callable[[str], str]) -> str:
    """Render with ``renderer`` when there is one and it succeeds; otherwise with ``fallback``."""
    if renderer is not None:
        try:
            return renderer.render(sql)
        except ValueError:
            pass
    return fallback(sql)


__all__ = ['Renderer', 'dispatch_order', 'known_packages', 'project_vars', 'render_model']
