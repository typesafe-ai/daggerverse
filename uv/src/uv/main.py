import asyncio
import dataclasses
import json
import posixpath
import re
import tomllib
from typing import Annotated, Any, Self

from dagger import Doc, collection, function, get, keys, object_type
from dagger_clients.core import CacheVolume, Container, Directory, Workspace, core
from dagger_clients.pyproject import pyproject

from uv.args import CompileBytecode, WorkspacePath
from uv.audit import AuditCooldown, AuditUpgradeStrategy, CooldownPolicy, UpgradeStrategy
from uv.bytecode import with_compiled_bytecode
from uv.pip import UvPipVenv
from uv.utils import _DEFAULT_VERSION, _UV_CACHE_DIR, debian_image_ref
from uv.workspace import UvWorkspaceSource
from uv.workspace.build_backends import BuildBackendHandlers
from uv.workspace.build_backends.handler import BuildBackendHandler
from uv.workspace.layout import UvProjectLayout, UvWorkspaceLayout

# A uv workspace is a directory holding a uv.lock.
_WORKSPACE_MARKERS = ["uv.lock"]
# What `pyproject` discovery reads.
_DISCOVERY_INCLUDE = ["**/pyproject.toml", "**/.gitignore", *(f"**/{marker}" for marker in _WORKSPACE_MARKERS)]


def _layout(layouts: list[UvWorkspaceLayout], path: str) -> UvWorkspaceLayout:
    """The layout of the workspace at `path`."""
    layout = next((layout for layout in layouts if layout.path == path), None)
    if layout is None:
        msg = f"no uv workspace (uv.lock) at {path!r}"
        raise ValueError(msg)
    return layout


def _load(ws: Workspace | None, layout: UvWorkspaceLayout, handlers: list[BuildBackendHandler]) -> UvWorkspaceSource:
    """The workspace `layout` lays out, its directories filtered from just the files its builds read."""
    assert ws is not None
    return layout.load(layout.inputs(ws), handlers)


def _normalize(name: str) -> str:
    """A package name as uv.lock spells it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _project_of_src_path(path: str) -> str:
    """The project root of a `<root>/src/<entry>` path, `.` for the workspace root."""
    return posixpath.dirname(posixpath.dirname(path)) or "."


@object_type
@collection
class UvWorkspaces:
    """Every uv workspace in the source tree (one per uv.lock), keyed by its path.

    `audit` runs once per selected workspace, so each workspace is its own generator
    that can be selected or skipped on its own.
    """

    paths: Annotated[
        list[str],
        Doc("uv workspace root paths (holding uv.lock), relative to the workspace root. `.` for the root."),
    ] = keys()

    # Not `field()`s: each workspace loads only when `workspace` gets it. The layouts
    # carry their root inputs, so `workspace` makes no call: listing the collection
    # (e.g. for its checks) calls it once per workspace, one at a time.
    ws: Workspace | None = None
    layouts: list[UvWorkspaceLayout] = dataclasses.field(default_factory=list)
    handlers: list[BuildBackendHandler] = dataclasses.field(default_factory=list)

    @function
    @get
    def workspace(self, path: WorkspacePath) -> UvWorkspaceSource:
        """The uv workspace rooted at `path`."""
        return _load(self.ws, _layout(self.layouts, path), self.handlers)

    @function
    async def filter(
        self,
        has_packages: Annotated[
            list[str] | None,
            Doc("Keep the workspaces whose uv.lock locks every one of these packages, e.g. a tool to run in them."),
        ] = None,
    ) -> Self:
        """The workspaces matching every given criterion, read from their uv.lock files alone."""
        assert self.ws is not None
        wanted = {_normalize(name) for name in has_packages or []}
        if not wanted:
            return self

        async def matches(layout: UvWorkspaceLayout) -> bool:
            lock = tomllib.loads(await self.ws.file(posixpath.join(layout.path, "uv.lock")).contents())
            return wanted <= {package["name"] for package in lock.get("package", [])}

        matched = await asyncio.gather(*(matches(layout) for layout in self.layouts))
        layouts = [layout for layout, keep in zip(self.layouts, matched, strict=True) if keep]
        return dataclasses.replace(self, paths=[layout.path for layout in layouts], layouts=layouts)


@object_type
class Uv:
    """Entrypoint for the `uv` module.

    Hands out one `UvWorkspaceSource` per uv workspace, as the `pyproject`
    module discovers them.
    Use `workspace` to grab a single workspace by path or `workspaces` to get them all,
    `build_backend_handlers` for handlers that configure the built-in backends, and
    `with_build_backend_handlers` to apply them.

    Each workspace it hands out is loaded from just the files its builds read,
    as a workspace of its own. Dagger caches that by its contents, so the
    workspace's builds rerun only when one of those files changes.

    Learn more in the [docs](https://daggerverse.docs.typesafe.ai/uv/)."""

    # Not `field()`s: Dagger can't expose a `Workspace` as one, and the rest is internal.
    ws: Workspace | None = None
    layouts: list[UvWorkspaceLayout] = dataclasses.field(default_factory=list)
    handlers: list[BuildBackendHandler] = dataclasses.field(default_factory=list)
    uv_cache: CacheVolume | None = None

    @classmethod
    async def create(
        cls,
        ws: Workspace,
        exclude: Annotated[
            list[str] | None,
            Doc("Glob patterns of workspace paths to leave out of workspaces, e.g. **/tests/_packages/**."),
        ] = None,
        upgrade_strategy: AuditUpgradeStrategy = UpgradeStrategy.LATEST,
        audit_cooldown: AuditCooldown = CooldownPolicy.RESPECT,
        audit_concurrency: Annotated[
            int,
            Doc("How many `uv lock` runs `audit` has in flight at once in each workspace."),
        ] = 10,
        audit_exclude: Annotated[
            list[str] | None,
            Doc("Glob patterns of workspace paths `audit` leaves unaudited, e.g. examples/**. They stay buildable."),
        ] = None,
        audit_base_container: Annotated[
            Container | None,
            Doc(
                "Container with uv on PATH that `audit` audits and relocks in, e.g. one carrying private "
                "index credentials. Defaults to the Debian uv image at each workspace's uv version."
            ),
        ] = None,
        uv_cache: Annotated[
            CacheVolume | None,
            Doc(
                "Cache volume for uv's cache, e.g. one shared with another module. Defaults to this module's `uv-cache`."
            ),
        ] = None,
    ) -> Self:
        # A workspace made from a directory and passed to a module is keyed by its
        # contents, so discovery stays cached until one of the files it reads changes.
        discovery_ws = ws.directory("/", include=_DISCOVERY_INCLUDE, gitignore=True).as_workspace()
        discovered = pyproject(discovery_ws, exclude=exclude, workspace_markers=_WORKSPACE_MARKERS)
        # One call for every pattern `pyproject` computed, as reading them off each project
        # and workspace takes a call per field. One glob for every workspace too: each
        # `Workspace.glob` walks the whole tree.
        layout, globbed = await asyncio.gather(discovered.layout(), ws.glob("**/src/*"))
        found = json.loads(layout)
        src_paths = [posixpath.normpath(path) for path in globbed]
        layouts = {
            project["path"]: UvProjectLayout(
                path=project["path"], include=project["include"], exclude=project["exclude"]
            )
            for project in found["projects"]
        }

        # Keep only the patterns: `workspace` loads each workspace from them, so no
        # call goes back to the `pyproject` module.
        def workspace_layout(workspace: dict[str, Any]) -> UvWorkspaceLayout:
            roots = [*workspace["members"], *workspace["localDependencies"]]
            return UvWorkspaceLayout(
                path=workspace["path"],
                include=workspace["include"],
                exclude=workspace["exclude"],
                manifest_include=workspace["manifestInclude"],
                manifest_exclude=workspace["manifestExclude"],
                projects=[layouts[root] for root in roots if root in layouts],
                # `<root>/src/<module>` marks a project's src layout, including namespace and stub packages.
                src_paths=[path for path in src_paths if _project_of_src_path(path) in roots],
                upgrade_strategy=upgrade_strategy,
                audit_cooldown=audit_cooldown,
                audit_concurrency=audit_concurrency,
                audit_exclude=audit_exclude or [],
                audit_base_container=audit_base_container,
                uv_cache=uv_cache,
            )

        return cls(ws=ws, layouts=[workspace_layout(workspace) for workspace in found["workspaces"]], uv_cache=uv_cache)

    @function
    async def pip_venv(
        self,
        base_container: Annotated[
            Container | None,
            Doc(
                "Container with uv on `$PATH` to build on, e.g. one with registry auth. Defaults to the "
                "Debian uv image, where uv provisions Python on demand."
            ),
        ] = None,
        python: Annotated[
            str | None, Doc("uv-managed Python to create the venv with (`uv venv --python`), e.g. `3.13`.")
        ] = None,
        path: Annotated[str, Doc("Absolute path to create the venv at.")] = "/venv",
        compile_bytecode: CompileBytecode = False,
    ) -> UvPipVenv:
        """An empty relocatable venv to fill with `uv pip install` (`with_pip_install`), outside any uv workspace.

        Every install uses this module's uv cache, or the `uv_cache` it was created with, mounted
        at `/mnt/cache/uv` whatever cache the base sets up.

        Learn more in the [docs](https://daggerverse.docs.typesafe.ai/uv/virtual-environments/).
        """
        ctr = base_container or core().container().from_(debian_image_ref(_DEFAULT_VERSION))
        ctr = ctr.with_env_variable("UV_CACHE_DIR", _UV_CACHE_DIR).with_mounted_cache(
            _UV_CACHE_DIR, self.uv_cache or core().cache_volume("uv-cache")
        )
        if compile_bytecode:
            ctr = with_compiled_bytecode(ctr)
        # A uv-managed Python, even where the base has one of its own: `venv` exports the interpreter with the venv.
        argv = ["uv", "venv", "--relocatable", "--managed-python", *(["--python", python] if python else []), path]
        return UvPipVenv(container=ctr.with_exec(argv), path=path)

    @function
    def build_backend_handlers(self) -> BuildBackendHandlers:
        """Handlers for the module's built-in build backends, to configure them for some packages.

        Pass them to `with_build_backend_handlers`, e.g. a maturin handler with
        the crates a package's Cargo workspace keeps above it.
        """
        return BuildBackendHandlers()

    @function
    def with_build_backend_handlers(
        self,
        handlers: Annotated[
            list[BuildBackendHandler],
            Doc(
                "Handlers for the local packages' build backends: from `build_backend_handlers()`, or another "
                "module's `BuildBackendHandler`. They take precedence over the module's own support for their "
                "backends."
            ),
        ],
    ) -> Self:
        """These workspaces with `handlers` added to their build backend handlers.

        Every workspace `workspace` and `workspaces` hand out loads the files
        they read, and its `builder` uses them. When several handle the same
        backend, the last one added configures its packages.
        """
        return dataclasses.replace(self, handlers=[*self.handlers, *handlers])

    @function
    async def package_inputs(self, path: WorkspacePath, package: str, groups: list[str] | None = None) -> Directory:
        """Files for one package at workspace-relative paths, ready for `as_workspace()`.

        Keep all manifests for resolution, but only the selected local packages' sources and build inputs.
        Omit groups to include all groups, or pass an empty list for the default groups.
        """
        assert self.ws is not None
        layout = _layout(self.layouts, path)
        return await layout.package_inputs(self.ws, self.handlers, package, groups)

    @function
    async def workspace(self, path: WorkspacePath) -> UvWorkspaceSource:
        """A single uv workspace at `path`, relative to the workspace root.

        The returned `UvWorkspaceSource` can `audit` (and upgrade) its locked dependencies or
        get a `builder` for its packages.
        """
        assert self.ws is not None
        layout = await _layout(self.layouts, path).with_root_inputs(self.ws, self.handlers)
        return _load(self.ws, layout, self.handlers)

    @function
    async def workspaces(self) -> UvWorkspaces:
        """Every uv workspace in the source tree (one per uv.lock), less those matching `exclude`.

        Each loads only when `workspace` gets it, from the root inputs resolved here for every workspace at once.
        """
        assert self.ws is not None
        ws = self.ws
        layouts = list(await asyncio.gather(*(layout.with_root_inputs(ws, self.handlers) for layout in self.layouts)))
        return UvWorkspaces(paths=[layout.path for layout in layouts], ws=ws, layouts=layouts, handlers=self.handlers)
