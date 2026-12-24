from __future__ import annotations

import asyncio
import dataclasses
import logging
import posixpath
from typing import Annotated

from dagger import Doc, field, function, object_type
from dagger.telemetry import get_tracer
from dagger_clients.core import Container, Directory, core

from uv.args import Extra, Group, LockTimeout, MaxCacheSize, NoInstallPackage, Package, PruneCache
from uv.bytecode import sync_compiling_once
from uv.utils import (
    _DEFAULT_VERSION,
    build_settings,
    build_uv_selection_args,
    filter_pylock,
    group_names,
    image_ref,
    parse_indices,
)
from uv.workspace.build_backends import BACKENDS
from uv.workspace.build_backends.base import BackendHooks
from uv.workspace.build_backends.handler import HandlerHooks
from uv.workspace.build_backends.paths import is_file
from uv.workspace.index import merge_indices, read_workspace_indices
from uv.workspace.plan import LocalPackage, UvSyncPlan, UvSyncPlanner, read_manifests
from uv.workspace.venv import UvVenv

logger = logging.getLogger(__name__)

# 1980-01-01, the earliest timestamp a wheel (zip) can hold. Dagger git trees
# normalize mtimes to 1, which backends that stamp files from their mtime (flit)
# reject unless SOURCE_DATE_EPOCH is set.
_SOURCE_DATE_EPOCH = "315532800"
# 2100-01-01, the mtime of the sources that builds with backend hooks read. Those
# hooks keep caches between builds (e.g. maturin's Cargo target), and incremental
# tools rebuild what's older than its sources; a kept cache can hold a build of
# another revision whose sources had the same mtime, as every revision does in a
# Dagger git tree. Sources from the future are always newer, so local code always
# rebuilds.
_SOURCES_MTIME = 4102444800
# Where `dist` has `uv build` write the distributions.
_DIST_DIR = "/tmp/uv-dist"
# Where `with_dependency_layer` mounts the manifests it exports from, and the lock and settings it installs with.
_EXPORT_DIR = "/tmp/uv-export"
_LAYER_DIR = "/tmp/uv-layer"


def _module_stubs(pkg: LocalPackage) -> list[str]:
    """Package-relative empty files that stand in for `pkg`'s modules until its source is copied.

    A single-file module is stubbed as itself, a package by its `__init__.py`, and a
    type-stub (`-stubs`) package by its `__init__.pyi`.
    """
    stubs = []
    for module_path in pkg.module_paths:
        if is_file(module_path):
            stubs.append(module_path)
        else:
            init = "__init__.pyi" if module_path.endswith("-stubs") else "__init__.py"
            stubs.append(posixpath.join(module_path, init))
    return stubs


@object_type
class UvWorkspaceBuilder:
    """Builds a workspace's packages: a container, the package selection, and its sync plan.

    The selection comes from `builder`'s arguments (default: the workspace
    root's package); `with_packages`, `with_extras`, `with_groups`, ... add to
    it. Then drive the install pipeline: `with_remote_dependencies` to install
    remote deps, `with_workspace_files` to scaffold local packages, then
    `with_local_dependencies` to install them, or `with_dependencies` for all
    three. Every step returns the builder; finish with `container`, `venv` to
    export the environment, or `build` for the packages' sdists and wheels.
    """

    container: Annotated[
        Container,
        Doc("Container carrying the workspace's pyproject.toml and uv.lock"),
    ] = field()

    planner: Annotated[UvSyncPlanner, Doc("Resolves the selection's sync plan")] = field()

    packages: Annotated[list[str], Doc("Packages selected; empty for the workspace root's")] = field(default=list)
    all_packages: Annotated[bool, Doc("Every workspace member is selected")] = field(default=False)
    extras: Annotated[list[str] | None, Doc("Extras selected")] = field(default=None)
    all_extras: Annotated[bool, Doc("Every extra is selected")] = field(default=False)
    groups: Annotated[list[str] | None, Doc("Dependency groups selected")] = field(default=None)
    all_groups: Annotated[bool, Doc("Every dependency group is selected")] = field(default=False)
    no_default_groups: Annotated[bool, Doc("The default dependency groups are left out")] = field(default=False)
    no_editable: Annotated[bool, Doc("Local packages install non-editable")] = field(default=False)
    exact: Annotated[bool, Doc("The sync removes packages the selection doesn't install")] = field(default=False)
    no_install_packages: Annotated[list[str], Doc("Packages left uninstalled")] = field(default=list)

    plan: Annotated[
        UvSyncPlan | None,
        Doc("The selection's sync plan, resolved by the first step that needs it"),
    ] = field(default=None)

    # Not `field()`s: internal state.
    # `container` without `uv.lock`, for `with_dependency_layer` to install in. None once a step changes `container`.
    unlocked: Container | None = None
    # `unlocked` without any layers. `uv export` runs here, so Dagger caches it across layers.
    exporter: Container | None = None
    # The Python `builder` prepared the environment with.
    python: str | None = None

    async def with_lock(self, unlocked: Container) -> UvWorkspaceBuilder:
        """This builder on `unlocked`, with the workspace root's `pyproject.toml` and `uv.lock` copied in."""
        root = self._manifests_root()
        pyproject, lock = await asyncio.gather(root.file("pyproject.toml").contents(), root.file("uv.lock").contents())
        workdir = await unlocked.workdir()
        ctr = unlocked.with_new_file(posixpath.join(workdir, "pyproject.toml"), pyproject).with_new_file(
            posixpath.join(workdir, "uv.lock"), lock
        )
        return dataclasses.replace(self, container=await ctr.sync(), unlocked=unlocked)

    def _manifests_root(self) -> Directory:
        """The manifests of the workspace at the planner's `workspace_path`."""
        path = self.planner.workspace_path
        return self.planner.manifests if path == "." else self.planner.manifests.directory(path)

    async def _planned(self) -> UvWorkspaceBuilder:
        """This builder with its selection's sync plan resolved."""
        if self.plan is not None:
            return self
        plan = await self.planner.plan(
            packages=self.packages,
            extras=self.extras,
            groups=self.groups,
            all_extras=self.all_extras,
            all_groups=self.all_groups,
            all_packages=self.all_packages,
            no_default_groups=self.no_default_groups,
            no_editable=self.no_editable,
            exact=self.exact,
        )
        return dataclasses.replace(self, plan=plan)

    @function
    def with_packages(self, packages: Package) -> UvWorkspaceBuilder:
        """This builder with `packages` added to the selection (`uv sync --package`, `uv build --package`)."""
        return dataclasses.replace(self, packages=[*self.packages, *packages], plan=None)

    @function
    def with_all_packages(self) -> UvWorkspaceBuilder:
        """This builder with every workspace member selected (`--all-packages`)."""
        return dataclasses.replace(self, all_packages=True, plan=None)

    @function
    def with_extras(self, extras: Extra) -> UvWorkspaceBuilder:
        """This builder with `extras` added to the selection (`uv sync --extra`)."""
        return dataclasses.replace(self, extras=[*(self.extras or []), *extras], plan=None)

    @function
    def with_all_extras(self) -> UvWorkspaceBuilder:
        """This builder with every extra selected (`uv sync --all-extras`)."""
        return dataclasses.replace(self, all_extras=True, plan=None)

    @function
    def with_groups(self, groups: Group) -> UvWorkspaceBuilder:
        """This builder with `groups` added to the selection (`uv sync --group`)."""
        return dataclasses.replace(self, groups=[*(self.groups or []), *groups], plan=None)

    @function
    def with_all_groups(self) -> UvWorkspaceBuilder:
        """This builder with every dependency group selected (`uv sync --all-groups`)."""
        return dataclasses.replace(self, all_groups=True, plan=None)

    @function
    def without_default_groups(self) -> UvWorkspaceBuilder:
        """This builder without the default dependency groups (`uv sync --no-default-groups`)."""
        return dataclasses.replace(self, no_default_groups=True, plan=None)

    @function
    def with_exact(self) -> UvWorkspaceBuilder:
        """This builder syncing exactly: `uv sync` removes packages the selection doesn't install.

        By default the sync is inexact (`uv sync --inexact`), so packages already in the
        environment, such as ones installed on the base container, stay.
        """
        return dataclasses.replace(self, exact=True, plan=None)

    @function
    def with_no_install_packages(self, packages: NoInstallPackage) -> UvWorkspaceBuilder:
        """This builder leaving `packages` uninstalled (`uv sync --no-install-package`), though they stay locked.

        E.g. to use a different build of a package, such as CPU-only torch in place
        of the locked CUDA one. The sync is inexact unless `with_exact`, so a build
        installed on the base container before the sync stays.
        """
        return dataclasses.replace(self, no_install_packages=[*self.no_install_packages, *packages])

    def _resolved_plan(self) -> UvSyncPlan:
        """The sync plan, for the steps that run once it is resolved."""
        assert self.plan is not None
        return self.plan

    def _sync_args(self) -> list[str]:
        """The plan's `uv sync` arguments, with the packages left uninstalled."""
        return [*self._resolved_plan().uv_sync_args, *(f"--no-install-package={p}" for p in self.no_install_packages)]

    async def _exec_step(
        self, span_name: str, argv: list[str], attributes: dict[str, str | list[str]]
    ) -> UvWorkspaceBuilder:
        """Run `argv` in the build container under a span, returning a new build with the result.

        `with_exec` is lazy; sync() inside the span so it captures the actual work
        rather than just the query-graph construction.
        """
        with get_tracer().start_as_current_span(span_name) as span:
            for key, value in attributes.items():
                span.set_attribute(key, value)
            ctr = await self.container.with_exec(argv).sync()
        return self.with_container(ctr)

    @function
    async def with_uv(
        self,
        version: Annotated[
            str | None,
            Doc("uv version to install. Defaults to the version detected from the workspace."),
        ] = None,
    ) -> UvWorkspaceBuilder:
        """Copy the uv binary into the build container.

        Useful when using a custom `base_container` that doesn't ship uv.
        Copies the static binary from the official distroless image to `/uv/uv`
        and prepends `/uv` to `$PATH`.
        """
        v = version or _DEFAULT_VERSION
        with get_tracer().start_as_current_span("install uv binary") as span:
            span.set_attribute("uv.version", v)
            span.set_attribute("uv.image", image_ref(v))
            uv_bin = core().container().from_(image_ref(v)).file("/uv")
            ctr = await (
                self.container.with_file("/uv/uv", uv_bin).with_env_variable("PATH", "/uv:${PATH}", expand=True).sync()
            )
        return self.with_container(ctr)

    @function
    async def with_dependency_layer(
        self,
        packages: Annotated[
            list[str], Doc("Names or glob patterns of locked packages to install in the layer, e.g. `nvidia-*`.")
        ],
    ) -> UvWorkspaceBuilder:
        """Install the selected `packages` in a separate image layer.

        Use it for large dependencies such as CUDA wheels. Updating a package in `uv.lock`
        rebuilds the layer it is in and the layers after it, but not the ones before.

        Each call adds one layer. Select packages, extras and groups first, and call it
        before any step that changes the container. Packages from local paths can't be in a
        layer: their files aren't in the container yet.

        Learn more in the [docs](https://daggerverse.docs.typesafe.ai/uv/building/#layers-for-heavy-dependencies).
        """
        if self.unlocked is None:
            msg = (
                "with_dependency_layer must come before any step that changes the container, "
                "such as with_remote_dependencies."
            )
            raise ValueError(msg)
        if self.plan is None:
            # Raises when nothing is selected: `uv export` would cover every member then.
            return await (await self._planned()).with_dependency_layer(packages)

        with get_tracer().start_as_current_span(f"install dependency layer: {', '.join(packages)}") as span:
            lock = filter_pylock(await self._export_pylock(self.exporter or self.unlocked), packages)
            if lock is None:
                message = f"The dependency layer {packages} matches none of the selected packages."
                logger.warning(message)
                span.add_event("warning", {"message": message})
                return self
            ctr = self.unlocked
            environment = posixpath.join(
                await ctr.workdir(), await ctr.env_variable("UV_PROJECT_ENVIRONMENT") or ".venv"
            )
            interpreter = posixpath.join(environment, "bin", "python3")
            if not await ctr.exists(interpreter):
                # `uv sync` creates a missing environment, `uv pip install` doesn't.
                ctr = ctr.with_exec(["uv", "venv", *(["--python", self.python] if self.python else []), environment])
            # `uv sync` reinstalls packages that were built with other settings than the workspace's.
            settings = build_settings(await self._manifests_root().file("pyproject.toml").contents())
            inputs = core().directory().with_new_file("pylock.toml", lock).with_new_file("uv.toml", settings)
            install = ["uv", "pip", "install", "--directory", _LAYER_DIR, "--python", interpreter]
            install += ["--break-system-packages", "--link-mode=copy", *await self._index_args()]
            install += ["--preview-features", "pylock", "-r", "pylock.toml"]
            ctr = ctr.with_mounted_directory(_LAYER_DIR, inputs).with_exec(install).without_mount(_LAYER_DIR)
            return await self.with_lock(await ctr.sync())

    async def _export_pylock(self, ctr: Container) -> str:
        """The selection's remote packages as a `pylock.toml`, exported in `ctr`."""
        selection = build_uv_selection_args(
            packages=self.packages,
            extras=self.extras or [],
            groups=self.groups or [],
            all_extras=self.all_extras,
            all_groups=self.all_groups,
            all_packages=self.all_packages,
            no_default_groups=self.no_default_groups,
        )
        excluded = [f"--no-emit-package={package}" for package in self.no_install_packages]
        export = ["uv", "export", "--quiet", "--frozen", "--no-emit-local", "--format", "pylock.toml"]
        return await (
            ctr.with_mounted_directory(_EXPORT_DIR, self.planner.manifests)
            .with_workdir(posixpath.join(_EXPORT_DIR, self.planner.workspace_path))
            .with_exec([*export, *selection, *excluded])
            .stdout()
        )

    async def _index_args(self) -> list[str]:
        """Arguments naming the indexes of the workspace and its projects.

        The lock has every wheel's URL. Naming the indexes only has uv apply their
        credentials (e.g. `UV_INDEX_<NAME>_PASSWORD`), as `uv sync` does.
        """
        manifests, workspace = await asyncio.gather(
            read_manifests(self.planner.manifests), read_workspace_indices(self._manifests_root())
        )
        projects = [
            index
            for path, contents in sorted(manifests.items())
            if posixpath.basename(path) == "pyproject.toml"
            for index in parse_indices(contents)
        ]
        return [f"--index={index.name}={index.url}" for index in merge_indices(projects, workspace)]

    @function
    async def with_remote_dependencies(
        self,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
        lock_timeout: LockTimeout = 600,
    ) -> UvWorkspaceBuilder:
        """Install remote (non-local) dependencies via `uv sync --no-install-local`.

        When `prune_cache` is set (the default), the
        install is followed by a size-gated `uv cache prune --ci` (see
        `with_cache_prune`): the cache is pruned only once it exceeds
        `max_cache_size` GiB, and `lock_timeout` bounds how long that prune waits
        for the cache lock.
        """
        if self.plan is None:
            return await (await self._planned()).with_remote_dependencies(prune_cache, max_cache_size, lock_timeout)

        stubs = await self._group_stubs()

        async def sync(ctr: Container, extra: list[str]) -> Container:
            args = [*self._sync_args(), "--no-install-local", *extra]
            for path, stub in stubs.items():
                ctr = ctr.with_mounted_file(path, core().file("pyproject.toml", stub))
            step = await self.with_container(ctr)._exec_step(
                "install remote dependencies", args, {"uv.sync_args": args}
            )
            ctr = step.container
            for path in stubs:
                ctr = ctr.without_mount(path)
            return ctr

        build = self.with_container(await sync_compiling_once(self.container, sync))
        if prune_cache:
            build = await build.with_cache_prune(max_cache_size=max_cache_size, lock_timeout=lock_timeout)
        return build

    async def _group_stubs(self) -> dict[str, str]:
        """A minimal `pyproject.toml` for each selected package that shares a group name with the workspace root.

        Since 0.12.1, uv installs the root's group only when the selected package doesn't
        define one of that name. Without the package's `pyproject.toml` in the container, uv
        can't tell that it does, and installs both. The stub names only the shared groups, so
        that other changes to the package's `pyproject.toml` keep the layer.
        """
        plan = self._resolved_plan()
        root = group_names(await self._manifests_root().file("pyproject.toml").contents())
        workdir = await self.container.workdir()
        stubs = {}
        for pkg in plan.all_local:
            shared = sorted(root & group_names(pkg.pyproject_contents))
            if pkg.name in plan.packages and pkg.path != "." and shared:
                lines = ["[project]", f'name = "{pkg.name}"', 'version = "0"', "", "[dependency-groups]"]
                path = posixpath.normpath(posixpath.join(workdir, pkg.path, "pyproject.toml"))
                stubs[path] = "\n".join([*lines, *(f"{group} = []" for group in shared), ""])
        return stubs

    @function
    async def with_cache_prune(
        self,
        max_cache_size: MaxCacheSize = 100,
        lock_timeout: LockTimeout = 600,
    ) -> UvWorkspaceBuilder:
        """Prune the uv cache with `uv cache prune --ci`, gated on cache size.

        Measures the cache dir (`uv cache dir`) and only prunes when it exceeds `max_cache_size`
        GiB, so most builds skip the prune (and never take the cache lock). Because
        `uv cache prune --ci` keeps only compiled wheels (nearly a full clean), one
        prune resets the footprint. `lock_timeout` sets `UV_LOCK_TIMEOUT` for the
        prune so concurrent builds sharing the cache volume wait instead of erroring.
        Set `max_cache_size=0` to prune on every build.

        The size check and conditional prune run in a single exec so the live cache
        volume is measured each time this step actually runs, rather than reading a
        stale, separately-cached size.

        Learn more about the reasoning in [uv docs](https://docs.astral.sh/uv/concepts/cache/#caching-in-continuous-integration).
        """
        limit_kib = max_cache_size * 1024 * 1024  # GiB -> KiB, to compare with `du -sk`
        gate = f'[ "${{used_kib:-0}}" -gt {limit_kib} ]' if max_cache_size > 0 else "true"
        # `-x` keeps du on the cache mount's own filesystem (don't wander into
        # other mounts nested under it).
        script = (
            'used_kib=$(du -skx "$(uv cache dir)" 2>/dev/null | cut -f1 || echo 0); '
            f"if {gate}; then "
            f'echo "uv cache: ${{used_kib}} KiB used > {limit_kib} KiB limit; pruning" >&2; '
            f"UV_LOCK_TIMEOUT={lock_timeout} uv cache prune --ci; "
            "else "
            f'echo "uv cache: ${{used_kib}} KiB used <= {limit_kib} KiB limit; skipping prune" >&2; '
            "fi"
        )
        argv = ["sh", "-c", script]
        with get_tracer().start_as_current_span("prune uv cache") as span:
            span.set_attribute("uv.cache_max_size_gib", max_cache_size)
            span.set_attribute("uv.cache_lock_timeout", lock_timeout)
            executed = self.container.with_exec(argv)
            ctr = await executed.sync()
            # uv (and the gate) report on stderr what was measured / removed; surface
            # it so the span shows the outcome rather than just the command that ran.
            summary = (await executed.stderr()).strip()
            if summary:
                span.set_attribute("uv.cache_prune_summary", summary)
        return self.with_container(ctr)

    @function
    async def with_python_install(
        self,
        version: Annotated[
            str,
            Doc("Python version to install via `uv python install` (e.g. `3.12`, `3.13.7`)."),
        ],
    ) -> UvWorkspaceBuilder:
        """Install a managed Python via `uv python install`.

        Useful on a bare base with no system Python; pass the version the
        workspace's `requires-python` resolves to.
        """
        argv = ["uv", "python", "install", version]
        return await self._exec_step(f"install python {version}", argv, {"uv.python_version": version})

    @function
    async def with_python_pin(
        self,
        version: Annotated[
            str,
            Doc("Python version to pin via `uv python pin` (writes a `.python-version` file)."),
        ],
    ) -> UvWorkspaceBuilder:
        """Pin the project's Python with `uv python pin` (writes `.python-version`).

        Makes subsequent `uv sync` select this exact version.
        """
        argv = ["uv", "python", "pin", version]
        return await self._exec_step(f"pin python {version}", argv, {"uv.python_version": version})

    @function
    async def venv(self) -> UvVenv:
        """Export this build's virtual environment together with the Python it needs.

        Bundles the venv and the exact interpreter it links against into a
        `UvVenv` (see `UvVenv.create`). Call after the venv is populated (e.g.
        after `with_dependencies`). Requires a relocatable venv (`builder` with
        `venv_relocatable=True`) built against a uv-managed Python; raises otherwise.
        """
        workdir = await self.container.workdir()
        return await UvVenv.create(self.container, posixpath.join(workdir, ".venv"))

    @function
    async def copy_venv(
        self,
        container: Annotated[Container, Doc("Container to copy the venv and its Python into.")],
        path: Annotated[
            str,
            Doc(
                "Where to mount the venv; relative paths resolve against the container's workdir. Defaults to `.venv`."
            ),
        ] = ".venv",
        set_env_vars: Annotated[
            bool,
            Doc("Also set the standard activation env vars (`VIRTUAL_ENV` and a `PATH` with the venv's `bin/` first)."),
        ] = False,
    ) -> Container:
        """Copy this build's venv (and the uv-managed Python it needs) into `container`.

        Convenience over `venv().into(...)`: mounts the relocatable venv at `path`
        and its Python at the absolute path the venv expects, yielding a container
        that can run the environment without uv. Same constraints as `venv`.
        """
        return await (await self.venv()).into(container, path, set_env_vars)

    def _scaffold_package(self, overlay: Directory, workdir: str, pkg: LocalPackage) -> Directory:
        """Scaffold a single package stub (pyproject.toml + README + empty module)."""
        ctr_base = posixpath.normpath(posixpath.join(workdir, pkg.path))
        overlay = overlay.with_new_file(
            posixpath.join(ctr_base, "pyproject.toml").lstrip("/"),
            pkg.pyproject_contents,
        )
        if pkg.name in self._resolved_plan().flat_packages:
            return overlay
        overlay = overlay.with_new_file(posixpath.join(ctr_base, "README.md").lstrip("/"), "")
        for stub in _module_stubs(pkg):
            overlay = overlay.with_new_file(posixpath.join(ctr_base, stub).lstrip("/"), "")
        # Editable installs build metadata from the scaffold before sources are copied.
        package_inputs = [path for path in pkg.build_inputs if not path.startswith("/")]
        root_inputs = [path.lstrip("/") for path in pkg.build_inputs if path.startswith("/")]
        if package_inputs:
            resolved = posixpath.normpath(posixpath.join(self._resolved_plan().workspace_path, pkg.path))
            overlay = overlay.with_directory(
                ctr_base.lstrip("/"),
                pkg.source.directory(resolved),
                include=package_inputs,
            )
        if root_inputs:
            # Workspace-root-relative inputs, e.g. a Cargo workspace above the package.
            root_inputs_dir = self._resolved_plan().root_inputs_dir
            assert root_inputs_dir is not None
            overlay = overlay.with_directory(
                self._root_path(workdir).lstrip("/") or ".", root_inputs_dir, include=root_inputs
            )
        return overlay

    def _root_path(self, workdir: str) -> str:
        """Where the workspace root sits in the container, which mirrors it with the uv workspace at `workdir`."""
        return posixpath.normpath(posixpath.join(workdir, posixpath.relpath(".", self._resolved_plan().workspace_path)))

    def _unpackaged_targets(self) -> list[LocalPackage]:
        """The packages `build` is asked for that `tool.uv.package = false` keeps out of environments.

        uv never installs such a project, but builds it when given its directory, as long
        as it names a build backend: e.g. a binary packaged as a wheel, in a project whose
        environment holds only its dependency groups.
        """
        plan = self._resolved_plan()
        if plan.all_packages:
            return []
        # With no selection `uv build` builds the workspace root's project.
        selected = [
            pkg for pkg in plan.all_local if pkg.name in plan.packages or (not plan.packages and pkg.path == ".")
        ]
        return [pkg for pkg in selected if pkg.name in plan.flat_packages and pkg.build_backend.name is not None]

    def _hooks(self, building: bool = False) -> dict[str, BackendHooks]:
        """The `setup`/`teardown` around the local packages' build, once each, keyed for the trace.

        A package's handler provides them; without one, its built-in backend, if it needs any.
        An install skips the packages uv doesn't build; `building` distributions includes the
        ones `build` builds all the same (see `_unpackaged_targets`).
        """
        hooks: dict[str, BackendHooks] = {}
        unpackaged = [pkg.name for pkg in self._unpackaged_targets()] if building else []
        for pkg in self._resolved_plan().needed_local:
            backend = pkg.build_backend.name
            skipped = pkg.name in self._resolved_plan().flat_packages and pkg.name not in unpackaged
            if skipped or backend is None:
                continue
            if pkg.handler is not None:
                hooks.setdefault(
                    f"{backend} handler #{pkg.handler}", HandlerHooks(self._resolved_plan().handlers[pkg.handler])
                )
            elif (builtin := BACKENDS.get(backend)) and builtin.has_hooks:
                hooks.setdefault(backend, builtin())
        return hooks

    def _stamped(self, sources: Directory, building: bool = False) -> Directory:
        """`sources` with every mtime set to 2100, when the build's hooks keep caches (see `_SOURCES_MTIME`)."""
        if not self._hooks(building):
            return sources
        return sources.with_timestamps(_SOURCES_MTIME)

    async def _scaffold(
        self,
        packages: list[LocalPackage],
        workdir: str,
        span_name: str,
    ) -> Container:
        """Scaffold package stubs (pyproject.toml + README + empty module) for `packages`.

        The per-package `with_new_file` calls are lazy, so the span
        forces evaluation with `sync()` before closing; otherwise it would capture
        only Python graph-building and report ~zero duration.
        """
        overlay = core().directory()
        with get_tracer().start_as_current_span(span_name) as span:
            span.set_attribute("packages.count", len(packages))
            span.set_attribute("packages.names", [pkg.name for pkg in packages])
            for pkg in packages:
                overlay = self._scaffold_package(overlay, workdir, pkg)
            ctr = self.container.with_directory("/", self._stamped(overlay))
            return await ctr.sync()

    @function
    async def with_workspace_files(self) -> UvWorkspaceBuilder:
        """Scaffold needed local package stubs (pyproject.toml + empty src/) into the container."""
        if self.plan is None:
            return await (await self._planned()).with_workspace_files()

        workdir = await self.container.workdir()
        ctr = await self._scaffold(self.plan.needed_local, workdir, "scaffold local dependencies")
        return self.with_container(ctr)

    @function
    async def with_all_workspace_members(self) -> UvWorkspaceBuilder:
        """Like with_workspace_files but scaffolds every local package, not just transitive deps."""
        if self.plan is None:
            return await (await self._planned()).with_all_workspace_members()

        workdir = await self.container.workdir()
        ctr = await self._scaffold(self.plan.all_local, workdir, "scaffold all workspace members")
        return self.with_container(ctr)

    @function
    def with_container(
        self,
        container: Annotated[
            Container,
            Doc("Replacement container (e.g. after installing non-Python packages)"),
        ],
    ) -> UvWorkspaceBuilder:
        """This builder with `container`, keeping its selection and plan."""
        return dataclasses.replace(self, container=container, unlocked=None)

    def _copy_package(self, overlay: Directory, workdir: str, pkg: LocalPackage) -> Directory:
        resolved = posixpath.normpath(posixpath.join(self._resolved_plan().workspace_path, pkg.path))
        ctr_base = posixpath.normpath(posixpath.join(workdir, pkg.path))
        for source_path in pkg.source_paths:
            target = posixpath.join(ctr_base, source_path).lstrip("/")
            source = posixpath.join(resolved, source_path)
            if is_file(source_path):
                overlay = overlay.with_file(target, pkg.source.file(source))
            else:
                # From the whole source tree, which holds what the package's symlinks point to
                # elsewhere (e.g. modules shared from a sibling directory): selecting resolves
                # each link that would leave the copy into the content it points to.
                copied = self._resolved_plan().source_dir.directory(source, resolve_broken_symlinks=True)
                overlay = overlay.with_directory(target, copied)
        return overlay

    async def _copy_sources(self, ctr: Container, workdir: str, only: list[str] | None = None) -> Container:
        """Copy real source for each needed local package into `ctr`, or for the packages named in `only`.

        The per-package `with_directory` calls are lazy, so the span forces
        evaluation with `sync()` before closing; otherwise it would capture only
        Python graph-building and report ~zero duration.
        """
        overlay = core().directory()
        packages = [
            pkg
            for pkg in self._resolved_plan().needed_local
            if pkg.name not in self._resolved_plan().flat_packages and (only is None or pkg.name in only)
        ]
        with get_tracer().start_as_current_span("copy local dependency sources") as span:
            span.set_attribute("packages.count", len(self._resolved_plan().needed_local))
            span.set_attribute("packages.names", [pkg.name for pkg in self._resolved_plan().needed_local])
            for pkg in packages:
                overlay = self._copy_package(overlay, workdir, pkg)
            # Drop the module stubs the real source doesn't replace, e.g. the `__init__.py`
            # that would turn a namespace package into a regular one. Only those, so the
            # usual packages add no layer.
            if orphans := await self._orphan_stubs(packages, workdir):
                ctr = ctr.without_files(orphans)
            return await ctr.with_directory("/", self._stamped(overlay)).sync()

    async def _orphan_stubs(self, packages: list[LocalPackage], workdir: str) -> list[str]:
        """Container paths of the module stubs that `packages`' real source doesn't replace."""
        candidates = [
            (
                pkg.source,
                posixpath.normpath(posixpath.join(self._resolved_plan().workspace_path, pkg.path, stub)),
                posixpath.normpath(posixpath.join(workdir, pkg.path, stub)),
            )
            for pkg in packages
            for stub in _module_stubs(pkg)
        ]
        found = await asyncio.gather(*(source.exists(path) for source, path, _ in candidates))
        return [target for (_, _, target), exists in zip(candidates, found, strict=True) if not exists]

    def _rebuild_args(self) -> list[str]:
        """`--reinstall-package` for every local package, so uv builds it rather than installing a cached build.

        uv keys a local package's cached build on file mtimes (`pyproject.toml` and
        the like), which are the same for every revision in a Dagger git tree, so a
        cached build of other source would install. Dagger reruns this sync only when its
        inputs change, so the rebuild costs nothing otherwise. It also puts back what
        an editable build writes into the source tree (e.g. a compiled extension),
        which uv's cached editable wheel leaves out.
        """
        return [
            f"--reinstall-package={pkg.name}"
            for pkg in self._resolved_plan().needed_local
            if pkg.name not in self._resolved_plan().flat_packages
        ]

    async def _exec_with_hooks(self, ctr: Container, commands: list[list[str]], building: bool = False) -> Container:
        """Run the local packages' builds (`commands`), with their backends' hooks around them."""
        hooks = self._hooks(building)
        for hook in hooks.values():
            ctr = await hook.setup(ctr)
        # Set SOURCE_DATE_EPOCH for these builds only, keeping a value the base sets.
        set_epoch = not await ctr.env_variable("SOURCE_DATE_EPOCH")
        if set_epoch:
            ctr = ctr.with_env_variable("SOURCE_DATE_EPOCH", _SOURCE_DATE_EPOCH)
        for argv in commands:
            ctr = ctr.with_exec(argv)
        if set_epoch:
            ctr = ctr.without_env_variable("SOURCE_DATE_EPOCH")
        for hook in reversed(hooks.values()):
            ctr = await hook.teardown(ctr)
        # `with_exec` is lazy; sync() inside the span so it captures the actual
        # builds rather than just the query-graph construction.
        return await ctr.sync()

    async def _sync_local(self, ctr: Container) -> Container:
        """Build and install the local packages, with the backends' hooks around the `uv sync`."""
        with get_tracer().start_as_current_span("install local dependencies") as span:
            args = [*self._sync_args(), *self._rebuild_args()]
            span.set_attribute("uv.sync_args", args)
            span.set_attribute("build.backend_hooks", list(self._hooks()))
            return await sync_compiling_once(ctr, lambda ctr, extra: self._exec_with_hooks(ctr, [[*args, *extra]]))

    @function
    async def build(
        self,
        python_version: Annotated[
            list[str] | None,
            Doc(
                "Python versions to build wheels for (e.g. ['3.12', '3.13']), for packages with "
                "compiled extensions. Defaults to the build's Python."
            ),
        ] = None,
    ) -> Directory:
        """The selected packages' sdists and wheels, built with `uv build`.

        Builds from the packages' real source, so call it right after selecting:
        nothing needs installing first. The build backends' hooks run around
        the builds, as for `with_local_dependencies` (e.g. maturin's Cargo
        target cache).

        A selected package with `tool.uv.package = false` is built too, if it names a
        build backend: uv keeps it out of environments, not out of `uv build`.
        """
        if self.plan is None:
            return await (await self._planned()).build(python_version)

        workdir = await self.container.workdir()
        root = self._root_path(workdir)
        ctr = self.container.with_directory(root, self._stamped(self.plan.source_dir, building=True))
        if self.plan.root_inputs_dir is not None:
            ctr = ctr.with_directory(root, self._stamped(self.plan.root_inputs_dir, building=True))
        # `uv build --package` refuses a project with `tool.uv.package = false`, but builds
        # it when given its directory, which is relative to the uv workspace the build runs in.
        unpackaged = {pkg.name: pkg.path for pkg in self._unpackaged_targets()}
        if self.plan.all_packages:
            targets = [["--all-packages"]]
        else:
            targets = [
                [unpackaged[package]] if package in unpackaged else [f"--package={package}"]
                for package in self.plan.packages
            ] or [[]]
        versions = [[f"--python={version}"] for version in python_version or []] or [[]]
        commands = [
            ["uv", "build", "--out-dir", _DIST_DIR, *target, *version] for target in targets for version in versions
        ]
        with get_tracer().start_as_current_span("build distributions") as span:
            span.set_attribute("uv.build_commands", [" ".join(argv) for argv in commands])
            span.set_attribute("build.backend_hooks", list(self._hooks(building=True)))
            ctr = await self._exec_with_hooks(ctr, commands, building=True)
        return ctr.directory(_DIST_DIR)

    @function
    async def with_dependencies(
        self,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
        lock_timeout: LockTimeout = 600,
    ) -> UvWorkspaceBuilder:
        """Install every dependency: `with_remote_dependencies`, `with_workspace_files`, then `with_local_dependencies`.

        Run the steps individually to do something between them.
        """
        build = await self.with_remote_dependencies(
            prune_cache=prune_cache, max_cache_size=max_cache_size, lock_timeout=lock_timeout
        )
        build = await build.with_workspace_files()
        return await build.with_local_dependencies()

    @function
    async def with_local_dependencies(self) -> UvWorkspaceBuilder:
        """Install the scaffolded local packages, copying their real source at the right time.

        For **editable** installs (the default), run `uv sync` against the package
        stubs from `with_workspace_files`, then copy real source over the stubs last.
        Editable installs are path links, so the source goes live without a re-sync
        and source-only changes don't invalidate the cached install layer.

        For **non-editable** installs (`no_editable=True`), `uv sync` builds a wheel
        from whatever source is present and bakes it into `site-packages`, so the real
        source must be copied in *before* the sync: there are no path links for a
        copy-last to make live, and syncing against the stubs would bake empty modules.

        A `path` dependency without `editable = true` (`directory` in uv.lock) is always
        installed as a built wheel, even in an editable build, so its real source is
        copied in before the sync too.
        """
        if self.plan is None:
            return await (await self._planned()).with_local_dependencies()

        workdir = await self.container.workdir()
        if self.plan.no_editable:
            ctr = await self._copy_sources(self.container, workdir)
            return self.with_container(await self._sync_local(ctr))
        ctr = self.container
        if wheels := self.plan.wheel_packages:
            ctr = await self._copy_sources(ctr, workdir, only=wheels)
        ctr = await self._sync_local(ctr)
        # Copy real source last: the editable installs above already point at these
        # paths, so the code goes live with no re-sync, keeping the install layer
        # cached across source-only changes.
        return self.with_container(await self._copy_sources(ctr, workdir))
