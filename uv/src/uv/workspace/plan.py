import asyncio
import dataclasses
import posixpath
import tempfile
import tomllib
from collections import OrderedDict
from pathlib import Path
from typing import Annotated, Any, Self

from dagger import Doc, field, object_type
from dagger.telemetry import get_tracer
from dagger_clients.core import Directory

from uv.utils import (
    build_uv_sync_args,
    find_transitive_local_deps,
    group_names,
    import_name,
    normalize_package_name,
    parse_local_packages,
    parse_project_name,
    require_package_selection,
    selected_groups,
)
from uv.workspace.build_backends import PackageBackend
from uv.workspace.build_backends.handler import BuildBackendHandler, BuildBackendLayout
from uv.workspace.build_backends.paths import rooted


def _match_reachable(
    packages: OrderedDict[str, str],
    workspace_path: str,
    pyproject_paths: list[str],
) -> OrderedDict[str, str]:
    """Keep only local packages whose resolved path has a pyproject.toml in the source tree."""
    existing = {posixpath.normpath(posixpath.dirname(p)) for p in pyproject_paths}
    result = OrderedDict()
    for name, path in packages.items():
        resolved = posixpath.normpath(posixpath.join(workspace_path, path))
        if resolved in existing:
            result[name] = path
    return result


def handlers_by_backend(backends: list[str]) -> dict[str, int]:
    """The index of each backend's handler in `backends`, the backends the handlers handle.

    When several handlers handle the same backend, the last one wins, so a
    handler added later overrides an earlier one.
    """
    return {backend: i for i, backend in enumerate(backends)}


_MODULE_NAME_OVERRIDES: dict[str, str] = {
    "dagger-io": "dagger",
}


def _module_name(pkg_name: str) -> str:
    return _MODULE_NAME_OVERRIDES.get(pkg_name, import_name(pkg_name))


def _transitive_union(lock_data: dict[str, Any], packages: list[str], groups: set[str] | None) -> OrderedDict[str, str]:
    merged: OrderedDict[str, str] = OrderedDict()
    for package in packages:
        merged.update(find_transitive_local_deps(lock_data, package, groups))
    return OrderedDict(sorted(merged.items()))


async def read_manifests(manifests_dir: Directory) -> dict[str, str]:
    """The contents of every `uv.lock` and `pyproject.toml` in `manifests_dir`, by path.

    Exported in one call and read locally, instead of one engine call per file.
    """
    with tempfile.TemporaryDirectory() as local:
        await manifests_dir.filter(include=["**/uv.lock", "**/pyproject.toml"]).export(local)
        return {
            path.relative_to(local).as_posix(): path.read_text(encoding="utf-8")
            for path in Path(local).rglob("*")
            if path.is_file()
        }


def _root_group_deps(
    lock_data: dict[str, Any],
    root_package: str | None,
    package_groups: list[set[str]],
    requested: set[str] | None,
    selected: set[str] | None,
) -> list[str]:
    """What `uv sync --package` installs from the workspace root's dependency groups.

    `package_groups` has the names of the groups each selected package defines. `selected`
    is `requested` plus the default groups, and None stands for all groups. As of uv 0.12.2:

    - With one package, uv installs the requested groups that the package doesn't define.
    - With several, it installs the selected groups, but only if the root has no `[project]`.
    """
    root_groups: dict[str, list[dict[str, Any]]] = lock_data.get("manifest", {}).get("dependency-groups", {})
    for pkg in lock_data.get("package", []):
        if pkg["name"] == root_package:
            root_groups = pkg.get("dev-dependencies", {})

    if len(package_groups) == 1:
        names = (root_groups.keys() if requested is None else requested) - package_groups[0]
    elif root_package is None:
        names = root_groups.keys() if selected is None else selected
    else:
        names = set()
    return sorted({dep["name"] for name in names for dep in root_groups.get(name, [])})


def _discover_local_packages(
    lock_data: dict[str, Any],
    packages: list[str],
    all_packages: bool,
    default_package: str | None,
    groups: set[str] | None,
    root_group_deps: list[str],
    workspace_path: str,
    pyproject_paths: list[str],
) -> tuple[OrderedDict[str, str], OrderedDict[str, str]]:
    """Find the reachable local packages: `(all_local, needed_local)`.

    Reads only the manifests (the lockfile and the `pyproject.toml` paths), so it
    never loads package sources.

    `needed_local` mirrors `uv sync`'s selection: every member when
    `all_packages` is set, the union of the explicit `packages`' transitive
    local deps when given, otherwise the transitive local deps of
    `default_package` (the current package, à la a bare `uv sync`). Only the
    targets' own selected dependency `groups` are followed, and `root_group_deps`.
    """
    with get_tracer().start_as_current_span("discover local packages") as span:
        all_local = _match_reachable(parse_local_packages(lock_data), workspace_path, pyproject_paths)
        if all_packages:
            needed_local = all_local
        else:
            # create()'s require_package_selection guarantees a target here:
            # the explicit packages, or the current (workspace-root) package.
            targets = packages or ([default_package] if default_package else [])
            needed = _transitive_union(lock_data, targets, groups)
            needed.update(_transitive_union(lock_data, root_group_deps, set()))
            needed_local = _match_reachable(OrderedDict(sorted(needed.items())), workspace_path, pyproject_paths)

        span.set_attribute("packages.all", len(all_local))
        span.set_attribute("packages.needed", len(needed_local))
        span.set_attribute("packages.names", sorted(all_local))

    return all_local, needed_local


@object_type
class ProjectSource:
    """A project's files: the project and its local dependencies, at workspace-root-relative paths."""

    path: Annotated[str, Doc("Project root, relative to the workspace root")] = field()
    source: Annotated[Directory, Doc("The project's files and those of its local dependencies")] = field()


@object_type
class LocalPackage:
    """A local (editable/directory/virtual) package in a uv workspace.

    ``pyproject_contents`` is captured while resolving the plan so scaffold
    layers depend on package metadata, not on the whole source directory.
    """

    name: Annotated[str, Doc("Package name")] = field()
    path: Annotated[str, Doc("Workspace-relative path")] = field()
    module: Annotated[str, Doc("Python import name; dotted for a module inside namespace packages")] = field()
    flat: Annotated[
        bool,
        Doc("Flat layout (module at package root) vs src layout (module under src/)"),
    ] = field(default=False)
    pyproject_contents: Annotated[
        str,
        Doc("Already-read package metadata used when creating a dependency scaffold"),
    ] = field()
    source: Annotated[
        Directory,
        Doc("The package's files and those of its local dependencies, at workspace-root-relative paths"),
    ] = field()
    layout: Annotated[
        BuildBackendLayout | None,
        Doc("Layout resolved from a build backend handler, replacing the built-in backend settings"),
    ] = field(default=None)
    handler: Annotated[
        int | None,
        Doc("Index of the plan's `handlers` entry for this package's backend; null for built-in support"),
    ] = field(default=None)
    root: Annotated[str, Doc("Path relative to the Dagger workspace root")] = field(default=".")

    @property
    def build_backend(self) -> PackageBackend:
        """Build backend and its settings, derived from the captured package metadata."""
        return PackageBackend.from_pyproject(tomllib.loads(self.pyproject_contents), self.name, self.layout)

    @property
    def module_paths(self) -> list[str]:
        """Package-relative import directories (or `.py` modules) used to scaffold modules."""
        paths = self.build_backend.module_paths
        if paths is not None:
            return paths
        module_path = self.module.replace(".", "/")
        return [module_path if self.flat else posixpath.join("src", module_path)]

    @property
    def source_paths(self) -> list[str]:
        """Copy source roots, or only declared modules for a flat layout."""
        paths = self.build_backend.source_paths
        if paths is not None:
            return paths
        return [self.module.replace(".", "/")] if self.flat else ["src"]

    @property
    def build_inputs(self) -> list[str]:
        """Files (or globs) staged into the scaffold for the backend.

        Package-relative, or `/`-prefixed and workspace-root-relative for those outside the package.
        """
        return [rooted(self.root, path) for path in self.build_backend.build_inputs]


@object_type
class UvSyncPlan:
    """Resolved build configuration for a uv workspace sync."""

    ws_dir: Annotated[
        Directory,
        Doc("The workspace root's manifests: uv.lock, uv.toml and pyproject.toml files"),
    ] = field()

    source_dir: Annotated[
        Directory,
        Doc("Every member's files; the needed packages' source directories copy from it, with their symlink targets"),
    ] = field()

    workspace_path: Annotated[
        str,
        Doc("Workspace path within the source directory"),
    ] = field(default=".")

    all_local: Annotated[
        list[LocalPackage],
        Doc("Every local package in the workspace (sorted by name)"),
    ] = field()

    needed_local: Annotated[
        list[LocalPackage],
        Doc("Local packages the target transitively depends on (sorted by name)"),
    ] = field()

    flat_packages: Annotated[
        list[str],
        Doc("Virtual/deps-only packages: pyproject scaffolded, source skipped"),
    ] = field(default=list)
    wheel_packages: Annotated[
        list[str],
        Doc(
            "Local packages uv installs as built wheels, not path links: `path` sources without "
            "`editable = true` (`directory` in uv.lock). Their source must be in place before the sync."
        ),
    ] = field(default=list)

    uv_sync_args: Annotated[
        list[str],
        Doc("Precomputed uv sync argv"),
    ] = field()

    packages: Annotated[
        list[str],
        Doc("The packages requested, normalized; empty for the workspace root's"),
    ] = field(default=list)

    all_packages: Annotated[
        bool,
        Doc("Every workspace member was requested"),
    ] = field(default=False)

    no_editable: Annotated[
        bool,
        Doc("Local packages installed non-editable (source baked into site-packages, not path-linked)"),
    ] = field(default=False)

    handlers: Annotated[
        list[BuildBackendHandler],
        Doc("Build backend handlers, whose hooks run around the local packages' build"),
    ] = field(default=list)

    root_inputs_dir: Annotated[
        Directory | None,
        Doc("The files the local packages' `/`-prefixed build inputs name, at workspace-root-relative paths"),
    ] = field(default=None)

    @property
    def root_inputs(self) -> list[str]:
        """The local packages' `/`-prefixed build inputs, relative to the workspace root."""
        return sorted({path.lstrip("/") for pkg in self.all_local for path in pkg.build_inputs if path.startswith("/")})

    @classmethod
    async def create(
        cls,
        source_dir: Directory,
        manifests_dir: Directory,
        projects: list[ProjectSource],
        src_paths: list[str],
        workspace_path: str = ".",
        package: list[str] | None = None,
        extra: list[str] | None = None,
        group: list[str] | None = None,
        all_extras: bool = False,
        all_groups: bool = False,
        all_packages: bool = False,
        no_editable: bool = False,
        no_default_groups: bool = False,
        exact: bool = False,
        handlers: list[BuildBackendHandler] | None = None,
    ) -> Self:
        """Parse uv.lock and resolve all build configuration up front.

        Reads only `manifests_dir`; each package's sources come from its project's
        directory in `projects` and are loaded only when the build copies them.
        """
        ws_dir = manifests_dir if workspace_path == "." else manifests_dir.directory(workspace_path)
        packages = [normalize_package_name(p) for p in (package or [])]
        manifests = await read_manifests(manifests_dir)

        def manifest(root: str, name: str) -> str:
            return manifests[posixpath.normpath(posixpath.join(root, name))]

        lock_data = tomllib.loads(manifest(workspace_path, "uv.lock"))
        lock_sources = {pkg["name"]: pkg.get("source", {}) for pkg in lock_data.get("package", [])}

        # The workspace root's package name is `uv sync`'s implicit target when no
        # package is requested; resolve it so we mirror that default.
        root_pyproject = manifest(workspace_path, "pyproject.toml")
        root_name = parse_project_name(root_pyproject)
        default_package = normalize_package_name(root_name) if root_name else None
        # Fail fast on a pure workspace root with no selection (nothing to install).
        require_package_selection(packages, all_packages, default_package)

        groups = selected_groups(root_pyproject, group or [], all_groups, no_default_groups)
        pyproject_paths = [path for path in manifests if posixpath.basename(path) == "pyproject.toml"]
        root_group_deps: list[str] = []
        if packages and not all_packages:
            paths = parse_local_packages(lock_data)
            pyprojects = [posixpath.join(workspace_path, paths.get(p, p), "pyproject.toml") for p in set(packages)]
            package_groups = [group_names(manifests.get(posixpath.normpath(path), "")) for path in pyprojects]
            requested = None if all_groups else {normalize_package_name(name) for name in group or []}
            root_group_deps = _root_group_deps(lock_data, default_package, package_groups, requested, groups)
        all_local, needed_local = _discover_local_packages(
            lock_data, packages, all_packages, default_package, groups, root_group_deps, workspace_path, pyproject_paths
        )
        project_sources = {project.path: project.source for project in projects}
        src_entries = {posixpath.normpath(path) for path in src_paths}

        # A local package with no [build-system] or with package = false is deps-only:
        # uv installs its dependencies but never builds the package itself, so its
        # source must not be scaffolded or copied, only its pyproject.toml (for
        # dependency resolution). This holds whether the package is a build target
        # or a transitive workspace dependency (e.g. a program whose code lives
        # at the package root, with no src/ or module dir to copy).
        handlers = handlers or []
        by_backend = handlers_by_backend(list(await asyncio.gather(*(h.build_backend() for h in handlers))))
        with get_tracer().start_as_current_span("resolve local package layouts") as span:
            span.set_attribute("packages.count", len(all_local))

            async def resolve(name: str, pkg_path: str) -> tuple[LocalPackage, bool]:
                """The package and whether it is virtual."""
                resolved = posixpath.normpath(posixpath.join(workspace_path, pkg_path))
                contents = manifest(resolved, "pyproject.toml")
                metadata = tomllib.loads(contents)
                virtual = (
                    "build-system" not in metadata or metadata.get("tool", {}).get("uv", {}).get("package") is False
                )
                handler = by_backend.get(metadata.get("build-system", {}).get("build-backend"))
                layout = (
                    await BuildBackendLayout.resolve(handlers[handler], contents, name) if handler is not None else None
                )
                module = PackageBackend.from_pyproject(metadata, name, layout).module_name or _module_name(name)
                # A src layout has the module's top-level package under `src/`.
                top = module.split(".", 1)[0]
                pkg = LocalPackage(
                    name=name,
                    path=pkg_path,
                    module=module,
                    flat=posixpath.normpath(posixpath.join(resolved, "src", top)) not in src_entries,
                    pyproject_contents=contents,
                    source=project_sources.get(resolved, source_dir),
                    root=resolved,
                    layout=layout,
                    handler=handler,
                )
                span.add_event(
                    "package layout",
                    {
                        "package.name": name,
                        "package.path": pkg_path,
                        "package.backend": metadata.get("build-system", {}).get("build-backend", "none"),
                        "package.backend_supported": pkg.build_backend.settings is not None,
                        "package.backend_handler": handler is not None,
                        "package.virtual": virtual,
                        "package.module_paths": [] if virtual else pkg.module_paths,
                        "package.source_paths": [] if virtual else pkg.source_paths,
                    },
                )
                return pkg, virtual

            # Every package at once: one with a handler asks it with calls of its own.
            resolved_packages = await asyncio.gather(*(resolve(name, path) for name, path in all_local.items()))
        local_packages = {pkg.name: pkg for pkg, _ in resolved_packages}
        flat_packages = [pkg.name for pkg, virtual in resolved_packages if virtual]

        sync_args = build_uv_sync_args(
            packages=packages,
            extras=extra or [],
            groups=group or [],
            all_extras=all_extras,
            all_groups=all_groups,
            all_packages=all_packages,
            no_editable=no_editable,
            no_default_groups=no_default_groups,
            exact=exact,
        )

        return cls(
            ws_dir=ws_dir,
            source_dir=source_dir,
            workspace_path=workspace_path,
            all_local=[local_packages[name] for name in all_local],
            needed_local=[local_packages[name] for name in needed_local],
            flat_packages=flat_packages,
            wheel_packages=sorted(name for name in needed_local if "directory" in lock_sources.get(name, {})),
            uv_sync_args=sync_args,
            packages=packages,
            all_packages=all_packages,
            no_editable=no_editable,
            handlers=handlers,
        )


@object_type
class UvSyncPlanner:
    """Resolves a workspace's sync plan for a package selection.

    Holds what planning reads: the workspace's manifests and sources, its build
    backend handlers, and every file its builds read, for the handlers'
    `/`-prefixed build inputs.
    """

    manifests: Annotated[
        Directory,
        Doc("What resolving the workspace reads: uv.lock, uv.toml and the members' pyproject.toml files"),
    ] = field()
    source: Annotated[Directory, Doc("The workspace's members and their path dependencies")] = field()
    # Not a `field()`: every file the workspace's builds read, for the handlers' `/`-prefixed build inputs.
    inputs_dir: Directory
    workspace_path: Annotated[str, Doc("Workspace root path within the sources. `.` for a root workspace.")] = field(
        default="."
    )

    # Not `field()`s: internal state.
    projects: list[ProjectSource] = dataclasses.field(default_factory=list)
    src_paths: list[str] = dataclasses.field(default_factory=list)
    handlers: list[BuildBackendHandler] = dataclasses.field(default_factory=list)

    async def plan(
        self,
        packages: list[str] | None = None,
        extras: list[str] | None = None,
        groups: list[str] | None = None,
        all_extras: bool = False,
        all_groups: bool = False,
        all_packages: bool = False,
        no_default_groups: bool = False,
        no_editable: bool = False,
        exact: bool = False,
    ) -> UvSyncPlan:
        """The sync plan for a package selection, with the handlers' root inputs loaded."""
        with get_tracer().start_as_current_span("resolve sync plan") as span:
            span.set_attribute("workspace.path", self.workspace_path)
            span.set_attribute("build.packages", packages or [])
            span.set_attribute("build.all_packages", all_packages)
            plan = await UvSyncPlan.create(
                source_dir=self.source,
                manifests_dir=self.manifests,
                projects=self.projects,
                src_paths=self.src_paths,
                workspace_path=self.workspace_path,
                package=packages,
                extra=extras,
                group=groups,
                all_extras=all_extras,
                all_groups=all_groups,
                all_packages=all_packages,
                no_editable=no_editable,
                no_default_groups=no_default_groups,
                exact=exact,
                handlers=self.handlers,
            )
            span.set_attribute("uv.sync_args", plan.uv_sync_args)
            span.set_attribute("build.local_packages", [pkg.name for pkg in plan.needed_local])
        if not plan.root_inputs:
            return plan
        # Filtered to just these paths, as they may lie outside every member (e.g. a
        # Cargo workspace above them).
        return dataclasses.replace(plan, root_inputs_dir=self.inputs_dir.filter(include=plan.root_inputs))
