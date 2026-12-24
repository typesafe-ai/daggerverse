"""Checks for typesafe-ai daggerverse modules."""

import json
import posixpath
import tomllib
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import anyio
import yaml
from dagger import Doc, QueryError, check, collection, function, get, keys, object_type
from dagger.telemetry import get_tracer
from dagger_clients.core import Changeset, Check, Container, Directory, ReturnType, Service, Workspace, core
from dagger_clients.deptry import deptry
from dagger_clients.pyproject import Pyproject, pyproject
from dagger_clients.pyrefly import PyreflyWorkspace, pyrefly
from dagger_clients.ruff import ruff
from dagger_clients.setuptools_package_dir import setuptools_package_dir
from dagger_clients.tach import TachProject, tach
from dagger_clients.twingate import twingate
from dagger_clients.ty import TyWorkspace, ty
from dagger_clients.uv import UvCooldownPolicy, UvUpgradeStrategy, UvWorkspaceBuilder, uv
from dagger_clients.zensical import zensical

_PYTEST_MODULE_REF = "github.com/dagger/pytest@main"
_PYTEST_MODULE_PIN = "dd183e94449051abdc3c7d745dd148fdc08396d4"

# Self-contained project holding the docs landing page (served at `/`).
_LANDING_PROJECT = ".docs"

# Pinned open-source projects the `uv` module must build (see `uv_real_world`).
_REAL_WORLD_PROJECTS = "real-world.yaml"


def _pytest_otel_source() -> Directory:
    return core().module_source(_PYTEST_MODULE_REF, ref_pin=_PYTEST_MODULE_PIN).directory("pytest_otel")


def _with_pytest_otel(ctr: Container) -> Container:
    """Install pytest_otel into an existing container for OTel test spans."""
    return ctr.with_directory("/opt/pytest_otel", _pytest_otel_source()).with_exec(
        ["uv", "pip", "install", "/opt/pytest_otel"]
    )


class CheckFailedError(Exception):
    """A dependency's check ran and failed."""


async def _run_check(check: Check) -> None:
    """Run a check returned by a dependency's client, raising when it fails.

    A check called through a client comes back unrun; reading `pass_` runs it.
    """
    if not await check.pass_():
        raise CheckFailedError(await check.error().message())


async def _in_span(check: Callable[[], Awaitable[object]]) -> None:
    """Run one of an `all_*` check's sub-checks in a span named after it, so a trace shows which one failed."""
    with get_tracer().start_as_current_span(check.__name__):
        await check()


def _ws() -> Workspace:
    return core().current_workspace()


def _fixture(path: str) -> Workspace:
    return _src(path).as_workspace()


def _src(path: str) -> Directory:
    return _ws().directory(f"/{path}", exclude=["**/.venv", "**/__pycache__", "**/.git"], gitignore=True)


def _base() -> Container:
    return (
        core()
        .container()
        .from_("ghcr.io/astral-sh/uv:python3.14-bookworm")
        .with_workdir("/workspace")
        # caller picks the project env.
        .with_env_variable("UV_PROJECT_ENVIRONMENT", "/usr/local")
        .with_env_variable("UV_SYSTEM_PYTHON", "1")
        .with_env_variable("UV_BREAK_SYSTEM_PACKAGES", "1")
    )


def _go_test(module: str) -> Container:
    """Run a Go module's unit tests, on the Go image its Dagger entrypoint builds with."""
    return (
        core()
        .container()
        .from_("golang:1.27-alpine")
        .with_mounted_cache("/go/pkg/mod", core().cache_volume("go-mod"))
        .with_mounted_cache("/root/.cache/go-build", core().cache_volume("go-build"))
        .with_env_variable("CGO_ENABLED", "0")
        .with_directory("/src", _src(module))
        .with_workdir("/src")
        .with_exec(["go", "test", "./..."])
    )


def _assert_modules_script(present: list[str], absent: list[str]) -> str:
    return (
        "import importlib, sys\n"
        f"present = {present!r}\n"
        f"absent = {absent!r}\n"
        "for name in present:\n"
        "    importlib.import_module(name)\n"
        "for name in absent:\n"
        "    try:\n"
        "        importlib.import_module(name)\n"
        "    except ModuleNotFoundError:\n"
        "        continue\n"
        "    sys.exit(f'expected {name!r} to be absent but import succeeded')\n"
    )


def _deptry_lock(root: str, source: str, groups: dict[str, list[str]]) -> str:
    """A uv.lock whose root project `root` (an `editable` or `virtual` source) locks deptry in `groups`.

    A group lists the deptry versions it locks; with more than one in the lock, each entry names its version.
    """
    versions = sorted({v for vs in groups.values() for v in vs})
    entry: Callable[[str], str] = (
        (lambda v: f'{{ name = "deptry", version = "{v}" }}')
        if len(versions) > 1
        else (lambda v: '{ name = "deptry" }')
    )
    lock = f'version = 1\n\n[[package]]\nname = "{root}"\nversion = "0"\nsource = {{ {source} = "." }}\n\n'
    lock += "[package.dev-dependencies]\n" + "".join(
        f"{group} = [{', '.join(entry(v) for v in vs)}]\n" for group, vs in groups.items()
    )
    for v in versions:
        lock += (
            f'\n[[package]]\nname = "deptry"\nversion = "{v}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
        )
    return lock


@object_type
class UvRealWorldProject:
    """An open-source project the `uv` module must build, cloned at its pinned commit."""

    # The project's entry in `real-world.yaml`.
    config: dict[str, Any]

    async def _build(self, *, no_editable: bool) -> None:
        """Install the project's packages, then import its declared modules."""
        config = self.config
        source = core().git(f"https://github.com/{config['repo']}").commit(config["rev"]).tree()
        names = [
            tomllib.loads(await source.file(f"{path}/pyproject.toml").contents())["project"]["name"]
            for path in config["packages"]
        ]
        base = core().container().from_(config["base"]) if "base" in config else None
        project_uv = uv(source.as_workspace())
        builtin = project_uv.build_backend_handlers()
        handlers = []
        for backend, packages in config.get("handlers", {}).items():
            handler = getattr(builtin, backend)()
            for name, extra_build_inputs in packages.items():
                handler = handler.with_package_config(name=name, extra_build_inputs=extra_build_inputs)
            handlers.append(handler)
        builder = (
            project_uv.with_build_backend_handlers(handlers)
            .workspace(".")
            .builder(no_editable=no_editable, base_container=base)
            .with_packages(names)
        )
        for method in config.get("builder", []):
            builder = getattr(builder, method)()
        ctr = await builder.with_dependencies().container()
        script = "".join(f"import {module}\n" for module in config["imports"])
        # Isolated (`-I`), so the installed package is imported rather than the source
        # in the working directory, which lacks a compiled extension.
        await ctr.with_exec(["uv", "run", "--no-sync", "python", "-I", "-c", script]).sync()

    @check
    @function
    async def editable(self) -> None:
        """An editable install of the project builds, and its declared modules import."""
        await self._build(no_editable=False)

    @check
    @function
    async def no_editable(self) -> None:
        """A non-editable install of the project builds, and its declared modules import."""
        await self._build(no_editable=True)


@object_type
@collection
class UvRealWorldProjects:
    """The projects in `uv/tests/real-world.yaml`, keyed by GitHub `owner/name`."""

    repos: Annotated[list[str], Doc("GitHub `owner/name` of each project")] = keys()

    # Their entries in `real-world.yaml`.
    configs: list[dict[str, Any]]

    @function
    @get
    def project(self, repo: Annotated[str, Doc("GitHub `owner/name` of the project")]) -> UvRealWorldProject:
        """The project at `repo`."""
        return UvRealWorldProject(config=next(config for config in self.configs if config["repo"] == repo))


@object_type
class TypesafeDaggerverse:
    """CI checks for modules published from this repo."""

    # ---- docs sites ----

    @function
    async def docs_build(self) -> Directory:
        """Build the combined docs site for GitHub Pages.

        The `zensical` module builds every docs site; each module's lands under its
        path (e.g. `uv` -> `/uv`), and the `.docs` project's is the landing page at
        `/`. Each site's links and assets are relative, so they resolve under their
        subpath.
        """
        sites = zensical(_ws()).projects()
        # Dot-dirs (`.docs`, `.dagger`, ...) are tooling, not published modules.
        modules = [path for path in await sites.keys() if not path.startswith(".")]
        combined = sites.get(_LANDING_PROJECT).site()
        for module in modules:
            combined = combined.with_directory(module, sites.get(module).site())
        return combined

    @function
    async def docs_serve(
        self,
        port: Annotated[int, Doc("Port to listen on")] = 8080,
    ) -> Service:
        """Serve the combined docs site over HTTP as a Dagger service.

        Uses Python's stdlib `http.server` (already in the uv base image), which
        serves `index.html` for directory URLs, as zensical's relative links
        expect. Run with `dagger call docs-serve up` and browse the printed URL.
        """
        site = await self.docs_build()
        return (
            _base()
            .with_directory("/srv/docs", site)
            .with_workdir("/srv/docs")
            .with_exposed_port(port)
            .as_service(args=["python", "-m", "http.server", str(port)])
        )

    # ---- uv (audit) module checks ----

    def _uv_src(self, pyproject: str, *, uv_toml: str | None = None) -> Directory:
        """A single-workspace source tree for exercising the `uv` module.

        `uv_version`/`workspaces` only read pyproject.toml / uv.toml, so an
        empty uv.lock is enough for discovery.
        """
        d = core().directory().with_new_file("uv.lock", "").with_new_file("pyproject.toml", pyproject)
        if uv_toml is not None:
            d = d.with_new_file("uv.toml", uv_toml)
        return d

    @staticmethod
    async def _uv_audit_all(src: Directory, subset: list[str] | None = None) -> None:
        """Audit every workspace in `src` (or the `subset` of them), failing unless each is clean,
        as `dagger check --generated` does."""
        workspaces = uv(src.as_workspace()).workspaces()
        if subset is not None:
            workspaces = workspaces.subset(subset)
        for workspace in await workspaces.list_():
            if not await workspace.audit().changeset().is_empty():
                raise AssertionError(f"expected no audit fixes for {await workspace.path()}")

    @staticmethod
    async def _uv_audit_fixes(fixture: str, **kwargs: Any) -> tuple[str, str]:
        """The fixed uv.lock and pyproject.toml `audit` generates for `fixture`."""
        after = uv(_fixture(fixture), **kwargs).workspace(".").audit().changeset().after()
        return await after.file("uv.lock").contents(), await after.file("pyproject.toml").contents()

    @staticmethod
    def _locked_version(lock: str, package: str) -> tuple[int, ...]:
        version = next(p["version"] for p in tomllib.loads(lock)["package"] if p["name"] == package)
        return tuple(int(part) for part in version.split("."))

    @check
    @function
    async def all_uv(self) -> None:
        """Run all checks for the `uv` module in parallel."""
        tracer = get_tracer()

        async def _run(name: str, fn: Callable[[], Awaitable[object]]) -> None:
            with tracer.start_as_current_span(name):
                await fn()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_run, "detect_version_uv_toml_precedence", self.uv_detect_version_uv_toml_precedence)
            tg.start_soon(_run, "discovers_workspaces", self.uv_discovers_workspaces)
            tg.start_soon(_run, "filters_workspaces", self.uv_filters_workspaces)
            tg.start_soon(_run, "audit_detects_vulnerability", self.uv_audit_detects_vulnerability)
            tg.start_soon(_run, "audit_subset", self.uv_audit_subset)
            tg.start_soon(_run, "audit_exclude", self.uv_audit_exclude)
            tg.start_soon(_run, "audit_upgrades_latest", self.uv_audit_upgrades_latest)
            tg.start_soon(_run, "audit_upgrades_minimal", self.uv_audit_upgrades_minimal)
            tg.start_soon(_run, "audit_skip_upgrades", self.uv_audit_skip_upgrades)
            tg.start_soon(_run, "audit_respects_cooldown", self.uv_audit_respects_cooldown)
            tg.start_soon(_run, "audit_exempts_cooldown", self.uv_audit_exempts_cooldown)
            tg.start_soon(_run, "project_environment", self.uv_project_environment)
            tg.start_soon(
                _run, "relocatable_venv_runs_in_fresh_container", self.uv_relocatable_venv_runs_in_fresh_container
            )
            tg.start_soon(_run, "no_editable_bakes_local_source", self.uv_no_editable_bakes_local_source)
            tg.start_soon(_run, "compile_bytecode_hash_based", self.uv_compile_bytecode_hash_based)
            tg.start_soon(_run, "compile_bytecode_once", self.uv_compile_bytecode_once)
            tg.start_soon(_run, "pip_venv_runs_in_fresh_container", self.uv_pip_venv_runs_in_fresh_container)
            tg.start_soon(_run, "license_files", self.uv_license_files)
            tg.start_soon(_run, "license_file_patterns", self.uv_license_file_patterns)
            tg.start_soon(_run, "workspace_layer_cache", self.uv_workspace_layer_cache)
            tg.start_soon(_run, "build_workspace_app", self.uv_workspace_build_workspace_app)
            tg.start_soon(_run, "build_workspace_flat", self.uv_workspace_build_workspace_flat)
            tg.start_soon(_run, "uv_build_layouts", self.uv_build_layouts)
            tg.start_soon(_run, "uv_build_backend_handler", self.uv_build_backend_handler)
            tg.start_soon(_run, "uv_maturin_outside_workspace", self.uv_maturin_outside_workspace)
            tg.start_soon(_run, "uv_build_input_above_package", self.uv_build_input_above_package)
            tg.start_soon(_run, "uv_maturin_editable_cached_build", self.uv_maturin_editable_cached_build)
            tg.start_soon(_run, "uv_maturin_target_cache_tracks_source", self.uv_maturin_target_cache_tracks_source)
            tg.start_soon(_run, "uv_maturin_dist", self.uv_maturin_dist)
            tg.start_soon(_run, "uv_build_unpackaged", self.uv_build_unpackaged)
            tg.start_soon(_run, "uv_workspace_inputs", self.uv_workspace_inputs)
            tg.start_soon(_run, "standalone_selective_extra", self.uv_workspace_standalone_selective_extra)
            tg.start_soon(_run, "standalone_selective_group", self.uv_workspace_standalone_selective_group)
            tg.start_soon(_run, "no_install_packages", self.uv_workspace_no_install_packages)
            tg.start_soon(_run, "builder_selection", self.uv_workspace_builder_selection)
            tg.start_soon(_run, "dependency_layers", self.uv_workspace_dependency_layers)
            tg.start_soon(_run, "dependency_layer_cache", self.uv_workspace_dependency_layer_cache)
            tg.start_soon(_run, "dependency_layer_builds", self.uv_workspace_dependency_layer_builds)
            tg.start_soon(_run, "shared_group_names", self.uv_workspace_shared_group_names)
            tg.start_soon(_run, "locked_packages", self.uv_workspace_locked_packages)
            tg.start_soon(
                _run, "full_workspace_all_extras_all_groups", self.uv_workspace_full_workspace_all_extras_all_groups
            )
            tg.start_soon(_run, "pytest_self", self.uv_workspace_pytest_self)
            tg.start_soon(_run, "build_partial_workspace", self.uv_workspace_build_partial_workspace)
            tg.start_soon(_run, "build_nested_standalone", self.uv_workspace_build_nested_standalone)
            tg.start_soon(_run, "path_dependency_real_source", self.uv_path_dependency_real_source)
            tg.start_soon(_run, "auto_install_uv", self.uv_workspace_auto_install_uv)

    @function
    async def uv_detect_version_uv_toml_precedence(self) -> None:
        """uv.toml `required-version` takes precedence over pyproject.toml."""
        src = self._uv_src(
            '[project]\nname = "x"\nversion = "0"\n[tool.uv]\nrequired-version = "==0.9.0"\n',
            uv_toml='required-version = "==0.4.0"\n',
        )
        ws = (await uv(src.as_workspace()).workspaces().list_())[0]
        version = await ws.uv_version()
        if version != "0.4.0":
            raise AssertionError(f"expected 0.4.0 (uv.toml wins), got {version}")

    @function
    async def uv_discovers_workspaces(self) -> None:
        """`workspaces` finds one workspace per uv.lock in the source tree."""
        pyproject = '[project]\nname = "x"\nversion = "0"\n'
        src = (
            core()
            .directory()
            .with_new_file("a/uv.lock", "")
            .with_new_file("a/pyproject.toml", pyproject)
            .with_new_file("b/c/uv.lock", "")
            .with_new_file("b/c/pyproject.toml", pyproject)
        )
        paths = await uv(src.as_workspace()).workspaces().keys()
        if paths != ["a", "b/c"]:
            raise AssertionError(f"expected ['a', 'b/c'], got {paths}")

    @function
    async def uv_filters_workspaces(self) -> None:
        """`workspaces().filter` keeps the workspaces whose uv.lock locks every package in `has_packages`."""
        pyproject = '[project]\nname = "x"\nversion = "0"\n'

        def lock(*names: str) -> str:
            return "".join(f'[[package]]\nname = "{name}"\nversion = "0"\n\n' for name in names)

        src = (
            core()
            .directory()
            .with_new_file("a/uv.lock", lock("x", "pyrefly", "ruff"))
            .with_new_file("a/pyproject.toml", pyproject)
            .with_new_file("b/uv.lock", lock("x", "typing-extensions"))
            .with_new_file("b/pyproject.toml", pyproject)
        )
        workspaces = uv(src.as_workspace()).workspaces()
        cases: list[tuple[list[str], list[str]]] = [
            (["pyrefly"], ["a"]),
            (["pyrefly", "ruff"], ["a"]),
            (["pyrefly", "typing-extensions"], []),
            # Names match as uv.lock spells them.
            (["Typing_Extensions"], ["b"]),
            ([], ["a", "b"]),
        ]
        for has_packages, expected in cases:
            paths = await workspaces.filter(has_packages=has_packages).keys()
            if paths != expected:
                raise AssertionError(f"has_packages={has_packages}: expected {expected}, got {paths}")
        # A kept workspace still loads.
        path = await workspaces.filter(has_packages=["pyrefly"]).get("a").path()
        if path != "a":
            raise AssertionError(f"expected the workspace at 'a', got {path!r}")

    @function
    async def uv_audit_detects_vulnerability(self) -> None:
        """Auditing a workspace with a known-vulnerable dependency fails.

        Its only fix needs a looser constraint than `urllib3==2.6.3`, so there's nothing to
        generate. (The audit report itself is folded into the error by
        `UvWorkspaceSource.audit`; the message construction is covered by the
        `format_audit_failure` unit tests.)
        """
        src = _src("uv/tests/_packages/vulnerable")
        try:
            await self._uv_audit_all(src)
        except QueryError:
            return
        raise AssertionError("expected uv audit to fail for the vulnerable fixture")

    @function
    async def uv_audit_upgrades_latest(self) -> None:
        """`audit` upgrades a vulnerable package within its constraints, leaving the settings alone."""
        lock, pyproject = await self._uv_audit_fixes("uv/tests/_packages/upgradable")
        if self._locked_version(lock, "urllib3") < (2, 8, 0):
            raise AssertionError(f"expected urllib3 >= 2.8.0, got:\n{lock}")
        if "exclude-newer" in pyproject:
            raise AssertionError(f"expected no cooldown exemption, got:\n{pyproject}")

    @function
    async def uv_audit_upgrades_minimal(self) -> None:
        """`upgrade_strategy=MINIMAL` upgrades to the lowest version that fixes every advisory."""
        lock, _ = await self._uv_audit_fixes(
            "uv/tests/_packages/upgradable", upgrade_strategy=UvUpgradeStrategy.MINIMAL
        )
        if self._locked_version(lock, "urllib3") != (2, 8, 0):
            raise AssertionError(f"expected urllib3 == 2.8.0, got:\n{lock}")

    @function
    async def uv_audit_skip_upgrades(self) -> None:
        """`upgrade_strategy=SKIP` fails on a fixable vulnerability instead of upgrading it."""
        try:
            await (
                uv(_fixture("uv/tests/_packages/upgradable"), upgrade_strategy=UvUpgradeStrategy.SKIP)
                .workspace(".")
                .audit()
                .changeset()
                .is_empty()
            )
        except QueryError:
            return
        raise AssertionError("expected audit to fail for the upgradable fixture with upgrade_strategy=SKIP")

    @function
    async def uv_audit_respects_cooldown(self) -> None:
        """A fix the cooldown holds back stays unapplied, but the partial upgrade before the cutoff is kept."""
        fixes = uv(_fixture("uv/tests/_packages/cooldown")).workspace(".").audit().changeset()
        lock = await fixes.after().file("uv.lock").contents()
        if self._locked_version(lock, "urllib3") != (2, 7, 0):
            raise AssertionError(f"expected urllib3 == 2.7.0 (the last release before the cutoff), got:\n{lock}")
        if await fixes.modified_paths() != ["uv.lock"]:
            raise AssertionError(f"expected only uv.lock to change, got {await fixes.modified_paths()}")

    @function
    async def uv_audit_exempts_cooldown(self) -> None:
        """`audit_cooldown=EXEMPT` admits just the fixing version past the cooldown, and records why."""
        lock, pyproject = await self._uv_audit_fixes(
            "uv/tests/_packages/cooldown", audit_cooldown=UvCooldownPolicy.EXEMPT
        )
        if self._locked_version(lock, "urllib3") != (2, 8, 0):
            raise AssertionError(f"expected urllib3 == 2.8.0, got:\n{lock}")
        exemption = tomllib.loads(pyproject)["tool"]["uv"].get("exclude-newer-package", {}).get("urllib3")
        if exemption != "2026-09-15T19:29:37Z" or "UvAudit[dagger]:" not in pyproject:
            raise AssertionError(f"expected a marked urllib3 exemption at its upload time, got:\n{pyproject}")

    @function
    async def uv_audit_subset(self) -> None:
        """A `subset` of the workspaces audits only those, so a vulnerable-but-unselected tree passes."""
        src = (
            core()
            .directory()
            .with_directory("clean", _src("uv/tests/_packages/clean"))
            .with_directory("vulnerable", _src("uv/tests/_packages/vulnerable"))
        )
        await self._uv_audit_all(src, subset=["clean"])

    @function
    async def uv_audit_exclude(self) -> None:
        """`audit_exclude` leaves a matching workspace unaudited, so a vulnerable one passes."""
        src = core().directory().with_directory("vulnerable", _src("uv/tests/_packages/vulnerable"))
        if (
            not await uv(src.as_workspace(), audit_exclude=["vulnerable"])
            .workspace("vulnerable")
            .audit()
            .changeset()
            .is_empty()
        ):
            raise AssertionError("expected no audit changes for an excluded workspace")

    @function
    async def uv_project_environment(self) -> None:
        """Where `install` puts packages, depending on the base container.

        - The default base, or a Python that doesn't match `requires-python`: a
          uv-managed Python, installed into directly.
        - A matching Python and no `UV_PROJECT_ENVIRONMENT`: an activated `.venv`, or an
          inactive one with `activate_venv=False`.
        - `UV_PROJECT_ENVIRONMENT` set: that environment, with no `.venv`.
        """
        src = _src("uv/tests/_packages/workspace")
        workspace = uv(src.as_workspace()).workspace(".")
        imports = "import my_app, my_core, sys; print(sys.prefix)"
        with_python = _base().without_env_variable("UV_PROJECT_ENVIRONMENT")

        async def prefix(ctr: Container) -> str:
            return (await ctr.with_exec(["python", "-c", imports]).stdout()).strip()

        async def has_venv(ctr: Container) -> bool:
            return await ctr.with_exec(["test", "-e", ".venv"], expect=ReturnType.ANY).exit_code() == 0

        managed = workspace.builder().with_packages(["my-app"]).with_dependencies().container()
        managed_prefix = await prefix(managed)
        if await has_venv(managed) or "/uv/python/" not in managed_prefix:
            raise AssertionError(f"expected a uv-managed Python and no .venv, got prefix {managed_prefix!r}")

        # Debian's Python 3.13 doesn't satisfy the fixture's `>=3.14`.
        mismatched = (
            workspace.builder(base_container=core().container().from_("ghcr.io/astral-sh/uv:0.11.19-debian"))
            .with_packages(["my-app"])
            .with_dependencies()
            .container()
        )
        mismatched_prefix = await prefix(mismatched)
        if await has_venv(mismatched) or "/uv/python/" not in mismatched_prefix:
            raise AssertionError(f"expected a uv-managed Python for a non-matching base, got {mismatched_prefix!r}")

        activated = (
            workspace.builder(base_container=with_python).with_packages(["my-app"]).with_dependencies().container()
        )
        venv = posixpath.join(await activated.workdir(), ".venv")
        if await activated.env_variable("VIRTUAL_ENV") != venv or await prefix(activated) != venv:
            raise AssertionError("expected an activated .venv when the base has Python")

        inactive = (
            workspace.builder(base_container=with_python, activate_venv=False)
            .with_packages(["my-app"])
            .with_dependencies()
            .container()
        )
        if not await has_venv(inactive) or await inactive.env_variable("VIRTUAL_ENV"):
            raise AssertionError("expected an inactive .venv with activate_venv=False")

        system = workspace.builder(base_container=_base()).with_packages(["my-app"]).with_dependencies().container()
        if await has_venv(system) or await prefix(system) != "/usr/local":
            raise AssertionError("expected UV_PROJECT_ENVIRONMENT=/usr/local to be installed into directly")

    @function
    async def uv_relocatable_venv_runs_in_fresh_container(self) -> None:
        """`copy_venv` yields a runnable env in a container that has no Python at all.

        Builds standalone-app's `viz` extra into a relocatable venv, then uses
        `copy_venv` (default `.venv` resolved against the workdir, `set_env_vars`)
        to drop the venv **and the uv-managed standalone Python it bundles** into a
        plain `debian:bookworm-slim` image with no Python, uv, or project. We first
        assert the base has no Python, then run plain `python` (resolved via
        the venv's `PATH`) and import the installed dep (`tabulate`).

        The bundled Python matches the build base's libc. Here that is the default
        Debian (glibc) base, so the target is glibc (debian-slim). Building on an Alpine uv
        base would instead produce a musl venv for alpine targets.
        """
        src = _src("uv/tests/_packages/standalone-app")
        base = core().container().from_("debian:bookworm-slim").with_workdir("/srv/app")
        # Sanity-check the premise: the base ships no Python of its own.
        probe = await base.with_exec(["sh", "-c", "command -v python3 || command -v python || echo NO_PYTHON"]).stdout()
        if "NO_PYTHON" not in probe:
            raise AssertionError(f"expected the base image to have no Python, but found: {probe!r}")

        # Object-returning module functions chain lazily; await only the terminal scalar.
        out = await (
            uv(src.as_workspace())
            .workspace(".")
            .builder(venv_relocatable=True)
            .with_extras(["viz"])
            .with_remote_dependencies()
            .copy_venv(base, set_env_vars=True)
            .with_exec(["python", "-c", "import tabulate; print('FRESH_VENV_OK')"])
            .stdout()
        )
        if "FRESH_VENV_OK" not in out:
            raise AssertionError(f"expected the copied venv to run without a base Python, got: {out!r}")

    @function
    async def uv_compile_bytecode_hash_based(self) -> None:
        """`compile_bytecode=True` installs `.pyc` files, hash-based so they are reproducible.

        Builds standalone-app's `viz` extra with and without the option and reads the
        flags of `tabulate`'s `.pyc` header (PEP 552): 1 is an unchecked hash-based
        `.pyc`, 0 a timestamp-based one, whose bytes change with every install.
        Without the option, the package has no `.pyc` at all.
        """
        src = _src("uv/tests/_packages/standalone-app")
        pyc_flags = (
            "import pathlib, sys, tabulate; "
            "pycs = list(pathlib.Path(tabulate.__file__).parent.rglob('*.pyc')); "
            "print(len(pycs), sorted({int.from_bytes(p.read_bytes()[4:8], 'little') for p in pycs}))"
        )

        async def flags(compile_bytecode: bool) -> str:
            build = (
                uv(src.as_workspace())
                .workspace(".")
                .builder(compile_bytecode=compile_bytecode)
                .with_extras(["viz"])
                .with_remote_dependencies()
            )
            # Python's own cache would add timestamp `.pyc`s on import: read the installed ones only.
            return (
                await build.container()
                .with_env_variable("PYTHONDONTWRITEBYTECODE", "1")
                .with_exec(["python", "-c", pyc_flags])
                .stdout()
            ).strip()

        compiled, plain = await flags(True), await flags(False)
        count, header_flags = compiled.split(" ", 1)
        if int(count) == 0 or header_flags != "[1]":
            raise AssertionError(
                f"expected only unchecked hash-based .pyc files with compile_bytecode, got {compiled!r}"
            )
        if plain != "0 []":
            raise AssertionError(f"expected no .pyc files without compile_bytecode, got {plain!r}")

    @function
    async def uv_compile_bytecode_once(self) -> None:
        """`compile_bytecode=True` writes each `.pyc` in one layer, though a dependency layer and two `uv sync`s run."""
        base = (
            _base()
            .with_exec(["rm", "/usr/local/bin/python"])  # some system Pythons only have `python3`
            .with_new_file("/etc/uv/uv.toml", "compile-bytecode = true\n")
            .with_new_file("queue.py", "")  # shadows the standard library's for `python -c`
        )
        image = (
            uv(_fixture("uv/tests/_packages/standalone-app"))
            .workspace(".")
            .builder(base_container=base, extras=["viz", "net"], compile_bytecode=True, no_editable=True)
            .with_dependency_layer(["tabulate"])
            .with_dependencies()
            .container()
        )
        script = r"""
import collections, json, tarfile

with tarfile.open("/check/image.tar") as archive:
    blob = lambda digest: archive.extractfile("blobs/" + digest.replace(":", "/"))
    index = json.load(archive.extractfile("index.json"))
    manifest = json.load(blob(index["manifests"][0]["digest"]))
    written = collections.Counter()
    for layer in manifest["layers"]:
        with tarfile.open(fileobj=blob(layer["digest"])) as contents:
            written.update(n for n in contents.getnames() if "/site-packages/" in n and n.endswith(".pyc"))

assert any("/tabulate/" in name for name in written), sorted(written)[:20]
assert any("/site-packages/idna/" in name for name in written), sorted(written)[:20]
assert any("/standalone_app/" in name for name in written), sorted(written)[:20]
repeated = {name: count for name, count in written.items() if count > 1}
assert not repeated, repeated
print("COMPILED_ONCE")
"""
        output = await (
            core()
            .container()
            .from_("python:3.14-slim")
            .with_file("/check/image.tar", image.as_tarball())
            .with_exec(["python", "-c", script])
            .stdout()
        )
        if "COMPILED_ONCE" not in output:
            raise AssertionError(f"expected each .pyc in one layer, got: {output!r}")

    @function
    async def uv_pip_venv_runs_in_fresh_container(self) -> None:
        """`pip_venv` installs a requirements file into a relocatable venv that runs without uv.

        Installs a pinned requirements file with `--no-deps` and `compile_bytecode`, copies
        the venv into a plain `debian:bookworm-slim` with `into`, and imports the package
        there, reading its `.pyc` header flags (1: unchecked hash-based).
        """
        requirements = core().directory().with_new_file("requirements.txt", "tabulate==0.9.0\n")
        base = core().container().from_("debian:bookworm-slim")
        venv = (
            uv(_src("uv/tests/_packages/standalone-app").as_workspace())
            .pip_venv(python="3.13", compile_bytecode=True)
            .with_pip_install(requirements=[requirements.file("requirements.txt")], no_deps=True)
            .venv()
        )
        check = (
            "import pathlib, tabulate; "
            "pycs = list(pathlib.Path(tabulate.__file__).parent.rglob('*.pyc')); "
            "print(tabulate.__version__, len(pycs) > 0, sorted({int.from_bytes(p.read_bytes()[4:8], 'little') for p in pycs}))"
        )
        out = (
            await venv.into(base, path="/opt/venv", set_env_vars=True)
            .with_env_variable("PYTHONDONTWRITEBYTECODE", "1")
            .with_exec(["python", "-c", check])
            .stdout()
        ).strip()
        if out != "0.9.0 True [1]":
            raise AssertionError(
                f"expected tabulate 0.9.0 with hash-based .pyc files from the copied venv, got {out!r}"
            )

    @function
    async def uv_no_editable_bakes_local_source(self) -> None:
        """`no_editable=True` bakes real local-package *source* into site-packages.

        Regression test for the editable-only copy-last optimization in
        `with_local_dependencies`: under `no_editable`, `uv sync` builds wheels from
        whatever source is on disk at sync time, so real source must be copied in
        *before* the sync. Otherwise the empty scaffold stubs get baked into
        site-packages. We export the venv into a fresh Python-less container (so
        leftover workspace source can't mask the install) and assert each local
        package's `hello()` returns its real string. Asserting the *return value*,
        not just importability, is the point: an empty stub still imports fine.
        """
        src = _src("uv/tests/_packages/workspace")
        base = core().container().from_("debian:bookworm-slim").with_workdir("/srv/app")
        script = (
            "import my_app, my_core, my_lib\n"
            "got = (my_app.hello(), my_core.hello(), my_lib.hello())\n"
            "want = ('Hello from my-app!', 'Hello from my-core!', 'Hello from my-lib!')\n"
            "assert got == want, f'baked source mismatch: {got!r}'\n"
            "print('NO_EDITABLE_OK')\n"
        )
        # Object-returning module functions chain lazily; await only the terminal scalar.
        out = await (
            uv(src.as_workspace())
            .workspace(".")
            .builder(no_editable=True, venv_relocatable=True)
            .with_packages(["my-app"])
            .with_dependencies()
            .venv()
            .into(base, set_env_vars=True)
            .with_exec(["python", "-c", script])
            .stdout()
        )
        if "NO_EDITABLE_OK" not in out:
            raise AssertionError(f"expected non-editable venv to bake real local source, got: {out!r}")

    @function
    async def uv_build_layouts(self) -> None:
        """Virtual members, renamed modules, multiple modules, custom roots, namespace and stub packages build together.

        Besides uv_build members, flit and pdm-backend members find a namespace and a stub package under `src/`.
        """
        source = _src("uv/tests/_packages/uv-build-layouts")
        source = source.with_new_file("flat/tests/unrelated.py", "Must stay out of the package build layer\n")
        script = (
            "from importlib.metadata import distribution, distributions\n"
            "from pathlib import Path\n"
            "import actual_package, compat_package, vendor_sdk, layout_ns.plugin, layout_flit.plugin\n"
            "assert actual_package.VALUE == compat_package.VALUE == vendor_sdk.VALUE == 'real source'\n"
            "assert layout_ns.plugin.VALUE == layout_flit.plugin.VALUE == 'real source'\n"
            "assert layout_ns.__file__ is None, 'namespace package became a regular package'\n"
            "assert layout_flit.__file__ is None, 'namespace package became a regular package'\n"
            "assert not Path('stubs/src/vendor_sdk-stubs/__init__.py').exists()\n"
            "assert not Path('pdm-stubs/src/pdm_sdk-stubs/__init__.py').exists()\n"
            "dists = ('namespaced-dist', 'vendor-sdk-stubs', 'flit-namespaced-dist', 'pdm-sdk-stubs')\n"
            "files = {str(f) for d in dists for f in distribution(d).files}\n"
            "stubs = {'layout_ns/__init__.py', 'layout_flit/__init__.py', 'vendor_sdk-stubs/__init__.py'}\n"
            "assert not {*stubs, 'pdm_sdk-stubs/__init__.py'} & files, files\n"
            "assert not Path('flat/tests/unrelated.py').exists()\n"
            "installed = {d.metadata['Name'] for d in distributions()}\n"
            "assert not {'layout-workspace', 'virtual-app'} & installed\n"
        )
        for no_editable in (False, True):
            for package in (None, ["virtual-app"]):
                await (
                    uv(source.as_workspace())
                    .workspace(".")
                    .builder(no_editable=no_editable)
                    .with_packages(package or [])
                    .with_remote_dependencies(prune_cache=False)
                    .with_workspace_files()
                    .with_local_dependencies()
                    .container()
                    .with_exec(["uv", "run", "--no-sync", "python", "-c", script])
                    .sync()
                )
        # Some tools install the entire workspace even when building one member.
        await (
            uv(source.as_workspace())
            .workspace(".")
            .builder()
            .with_packages(["flat-dist"])
            .with_all_workspace_members()
            .container()
            .with_exec(["uv", "sync", "--frozen", "--all-packages"])
            .sync()
        )

    @function
    async def uv_build_backend_handler(self) -> None:
        """Another module's handler (`setuptools-package-dir`) builds a package the built-in backends can't."""
        source = _src("uv/tests/_packages/custom-handler")
        script = (
            "from importlib.metadata import version\n"
            "import plugged\n"
            "assert plugged.VALUE == 'real source'\n"
            "assert version('plugged-app') == '0.1.0'\n"
        )
        ws = source.as_workspace()
        for no_editable in (False, True):
            ctr = (
                uv(ws)
                .with_build_backend_handlers([setuptools_package_dir()])
                .workspace(".")
                .builder(no_editable=no_editable)
                .with_dependencies()
                .container()
                .with_exec(["uv", "run", "--no-sync", "python", "-c", script])
            )
            # The handler's `setup` ran before the build and its `teardown` after it.
            await ctr.file("/tmp/setuptools-package-dir-setup").sync()
            if await ctr.env_variable("SETUPTOOLS_PACKAGE_DIR"):
                raise AssertionError("expected the handler's teardown to remove SETUPTOOLS_PACKAGE_DIR")

    @function
    async def uv_maturin_outside_workspace(self) -> None:
        """A maturin crate builds against a crate outside its uv workspace, staged from the workspace root.

        The Cargo target cache is cleared after every build here, which must leave the
        installed extension working.
        """
        ws = _fixture("uv/tests/_packages/maturin-outside-workspace")
        uv_ = uv(ws)
        maturin = (
            uv_.build_backend_handlers()
            .maturin()
            .with_package_config(
                name="outside-app", extra_build_inputs=["/crates/core/Cargo.toml", "/crates/core/src/**"]
            )
            .with_max_target_size(0)
        )
        uv_ = uv_.with_build_backend_handlers([maturin])
        base = core().container().from_("rust:1.90.0-slim-bookworm").with_workdir("/workspace")
        for no_editable in (False, True):
            await (
                uv_.workspace("py")
                .builder(base_container=base, no_editable=no_editable)
                .with_dependencies()
                .container()
                # Isolated (`-I`), so the installed package is imported rather than the source.
                .with_exec(
                    ["uv", "run", "--no-sync", "python", "-I", "-c", "import outside; assert outside.add(2, 3) == 5"]
                )
                .sync()
            )

    @function
    async def uv_build_input_above_package(self) -> None:
        """A package builds when its backend reads a file above it, staged from the workspace root.

        `my-lib` takes its version from hatch's `version.path = "../VERSION"`.
        """
        src = _src("uv/tests/_packages/workspace")
        pyproject = await src.file("my-lib/pyproject.toml").contents()
        for old, new in (
            ('version = "0.1.0"', 'dynamic = ["version"]'),
            ('requires = ["uv_build>=0.10.4,<0.11.0"]', 'requires = ["hatchling==1.27.0"]'),
            ('build-backend = "uv_build"', 'build-backend = "hatchling.build"'),
        ):
            if old not in pyproject:
                raise AssertionError(f"expected {old!r} in the fixture's my-lib/pyproject.toml")
            pyproject = pyproject.replace(old, new)
        pyproject += '\n[tool.hatch.version]\npath = "../VERSION"\npattern = "^(?P<version>.+?)$"\n'
        src = src.with_new_file("my-lib/pyproject.toml", pyproject).with_new_file("VERSION", "1.2.3\n")
        script = "from importlib.metadata import version; assert version('my-lib') == '1.2.3', version('my-lib')"
        for no_editable in (False, True):
            await (
                uv(src.as_workspace())
                .workspace(".")
                .builder(no_editable=no_editable)
                .with_packages(["my-app"])
                .with_dependencies()
                .container()
                .with_exec(["python", "-c", script])
                .sync()
            )

    @function
    async def uv_maturin_target_cache_tracks_source(self) -> None:
        """A maturin build over a kept Cargo target cache compiles the current source, not a cached build.

        Builds two versions of a path crate in turn over one target volume, then the first
        again: its files are older than the second version's build, so Cargo would reuse it.
        """
        source = _src("uv/tests/_packages/maturin-outside-workspace")
        versions = {
            5: source,
            6: source.with_new_file(
                "crates/core/src/lib.rs", "pub fn add(a: i64, b: i64) -> i64 {\n    a + b + 1\n}\n"
            ),
        }
        target = core().cache_volume("uv-check-maturin-target-cache-tracks-source")
        base = core().container().from_("rust:1.90.0-slim-bookworm").with_workdir("/workspace")
        for expected in (5, 6, 5):
            uv_ = uv(versions[expected].as_workspace())
            maturin = (
                uv_.build_backend_handlers()
                .maturin()
                .with_package_config(
                    name="outside-app", extra_build_inputs=["/crates/core/Cargo.toml", "/crates/core/src/**"]
                )
                .with_cache_volumes(target=target)
            )
            await (
                uv_.with_build_backend_handlers([maturin])
                .workspace("py")
                .builder(base_container=base, no_editable=True)
                .with_dependencies()
                .container()
                .with_exec(
                    [
                        "uv",
                        "run",
                        "--no-sync",
                        "python",
                        "-I",
                        "-c",
                        f"import outside; assert outside.add(2, 3) == {expected}, outside.add(2, 3)",
                    ]
                )
                .sync()
            )

    @function
    async def uv_workspace_inputs(self) -> None:
        """A workspace is loaded from just what its builds read, the handlers' build inputs included."""
        source = _src("uv/tests/_packages/maturin-outside-workspace").with_new_file("docs/unrelated.md", "unread")
        uv_ = uv(source.as_workspace())
        maturin = (
            uv_.build_backend_handlers()
            .maturin()
            .with_package_config(
                name="outside-app", extra_build_inputs=["/crates/core/Cargo.toml", "/crates/core/src/**"]
            )
        )
        workspace = uv_.with_build_backend_handlers([maturin]).workspace("py")
        found = sorted(await workspace.inputs().glob("**/*.*"))
        expected = sorted(path for path in await source.glob("**/*.*") if not path.startswith("docs/"))
        if found != expected:
            raise AssertionError(f"inputs: expected {expected}, got {found}")
        selected = uv_.with_build_backend_handlers([maturin]).package_inputs("py", "outside-app")
        if sorted(await selected.glob("**/*.*")) != expected:
            raise AssertionError("package inputs lost the external Cargo workspace")

        # my-app depends on my-lib, which depends on my-core. Changing the reverse
        # dependency must leave my-lib's inputs alone, while its manifest stays available.
        src = _src("uv/tests/_packages/workspace")

        def inputs(source: Directory) -> Directory:
            return uv(source.as_workspace()).package_inputs(".", "my-lib")

        selected = inputs(src)
        digest = await selected.digest()
        await selected.file("my-app/pyproject.toml").contents()
        unrelated = src.with_new_file("my-app/src/my_app/edit.py", "changed").with_new_file(
            "frontend/edit.js", "changed"
        )
        if await inputs(unrelated).digest() != digest:
            raise AssertionError("unrelated sources changed my-lib's inputs")
        if await inputs(src.with_new_file("my-core/src/my_core/edit.py", "changed")).digest() == digest:
            raise AssertionError("dependency source edit did not change my-lib's inputs")

        # app depends on shared-lib, a member of another uv workspace, whose root is where
        # shared-lib's own base-lib is resolved: the inputs must resolve the same way again.
        src = _src("uv/tests/_packages/cross-workspace")
        selected = uv(src.as_workspace()).package_inputs("app", "app")
        again = uv(selected.as_workspace()).package_inputs("app", "app")
        base_lib = "libs/base/src/base_lib/__init__.py"
        if not await again.exists(base_lib):
            raise AssertionError("package inputs lost a dependency from another uv workspace")

    @function
    async def uv_maturin_dist(self) -> None:
        """`dist` builds a maturin package's sdist and wheel against a crate outside its uv workspace."""
        uv_ = uv(_fixture("uv/tests/_packages/maturin-outside-workspace"))
        maturin = (
            uv_.build_backend_handlers()
            .maturin()
            .with_package_config(
                name="outside-app", extra_build_inputs=["/crates/core/Cargo.toml", "/crates/core/src/**"]
            )
        )
        base = core().container().from_("rust:1.90.0-slim-bookworm").with_workdir("/workspace")
        dist = (
            uv_.with_build_backend_handlers([maturin])
            .workspace("py")
            .builder(base_container=base)
            .with_packages(["outside-app"])
            .build(python_version=["3.13"])
        )
        entries = await dist.entries()
        if not any(e.endswith(".whl") for e in entries) or not any(e.endswith(".tar.gz") for e in entries):
            raise AssertionError(f"expected an sdist and a wheel, got {entries}")
        await (
            core()
            .container()
            .from_("ghcr.io/astral-sh/uv:python3.13-bookworm-slim")
            .with_directory("/dist", dist)
            .with_exec(["sh", "-c", "uv venv /venv && uv pip install --python /venv /dist/*.whl"])
            .with_exec(["/venv/bin/python", "-I", "-c", "import outside; assert outside.add(2, 3) == 5"])
            .sync()
        )

    @function
    async def uv_build_unpackaged(self) -> None:
        """`build` builds a project that `tool.uv.package = false` keeps out of environments.

        uv refuses it by name (`uv build --package`), so it is built by its directory, with
        its backend's hooks around the build as for any other package.
        """
        fixture = "uv/tests/_packages/maturin-outside-workspace"
        source = _src(fixture)
        pyproject = await source.file("py/pyproject.toml").contents()
        lock = await source.file("py/uv.lock").contents()
        unpackaged = source.with_new_file(
            "py/pyproject.toml", pyproject + "\n[tool.uv]\npackage = false\n"
        ).with_new_file("py/uv.lock", lock.replace('source = { editable = "." }', 'source = { virtual = "." }'))
        base = core().container().from_("rust:1.90.0-slim-bookworm").with_workdir("/workspace")
        inputs = ["/crates/core/Cargo.toml", "/crates/core/src/**"]
        # Selected by name, and as the workspace root's project that a bare `uv build` builds.
        for packages in (["outside-app"], None):
            uv_ = uv(unpackaged.as_workspace())
            maturin = (
                uv_.build_backend_handlers()
                .maturin()
                .with_package_config(name="outside-app", extra_build_inputs=inputs)
            )
            dist = (
                uv_.with_build_backend_handlers([maturin])
                .workspace("py")
                .builder(base_container=base, packages=packages)
                .build(python_version=["3.13"])
            )
            entries = await dist.entries()
            if not any(e.endswith(".whl") for e in entries) or not any(e.endswith(".tar.gz") for e in entries):
                raise AssertionError(f"packages={packages}: expected an sdist and a wheel, got {entries}")
            await (
                core()
                .container()
                .from_("ghcr.io/astral-sh/uv:python3.13-bookworm-slim")
                .with_directory("/dist", dist)
                .with_exec(["sh", "-c", "uv venv /venv && uv pip install --python /venv /dist/*.whl"])
                .with_exec(["/venv/bin/python", "-I", "-c", "import outside; assert outside.add(2, 3) == 5"])
                .sync()
            )

    @function
    async def uv_maturin_editable_cached_build(self) -> None:
        """An editable maturin install has its extension even when uv reuses its cached build.

        maturin writes an editable package's extension into its source tree, not
        into the wheel uv caches. The local install runs twice on the same
        scaffold, the second time as its own step, so uv's cache holds the first
        one's build.
        """
        ws = _fixture("uv/tests/_packages/maturin-outside-workspace")
        uv_ = uv(ws)
        maturin = (
            uv_.build_backend_handlers()
            .maturin()
            .with_package_config(
                name="outside-app", extra_build_inputs=["/crates/core/Cargo.toml", "/crates/core/src/**"]
            )
        )
        base = core().container().from_("rust:1.90.0-slim-bookworm").with_workdir("/workspace")
        scaffold = (
            uv_.with_build_backend_handlers([maturin])
            .workspace("py")
            .builder(base_container=base)
            .with_remote_dependencies()
            .with_workspace_files()
        )
        await scaffold.with_local_dependencies().container().sync()
        rerun = scaffold.with_container(scaffold.container().with_env_variable("UV_MATURIN_CACHED_BUILD", "rerun"))
        await (
            rerun.with_local_dependencies()
            .container()
            .with_exec(
                ["uv", "run", "--no-sync", "python", "-I", "-c", "import outside; assert outside.add(2, 3) == 5"]
            )
            .sync()
        )

    @function
    async def uv_license_files(self) -> None:
        """Declared license globs are available for editable and non-editable builds."""
        src = _src("uv/tests/_packages/workspace-flat")
        files = {
            "LICENSE.txt": "Main license\n",
            "NOTICE": "Notice\n",
            "README.md": "License in the readme\n",
            "licenses/COPYING.md": "Third-party license\n",
            "licenses/vendor/COPYING.txt": "Nested third-party license\n",
        }
        for package in ("my-app", "my-lib"):
            pyproject = await src.file(f"{package}/pyproject.toml").contents()
            pyproject = pyproject.replace(
                "[project]\n",
                '[project]\nlicense-files = ["LICEN[CS]E*", "NOTIC?", "licenses/**/COPYING.*", "README.md"]\n',
            )
            src = src.with_new_file(f"{package}/pyproject.toml", pyproject)
            for path, contents in files.items():
                src = src.with_new_file(f"{package}/{path}", contents)
            src = src.with_new_file(f"{package}/licenses/unrelated.txt", "Must not be copied\n")
        src = core().directory().with_directory("nested", src)
        script = (
            "from pathlib import Path\n"
            f"expected = {files!r}\n"
            "for name in ('my-app', 'my-lib'):\n"
            "    for path, contents in expected.items():\n"
            "        assert Path(name, path).read_text() == contents\n"
            "    assert not Path(name, 'licenses/unrelated.txt').exists()\n"
        )
        for no_editable in (False, True):
            await (
                uv(src.as_workspace())
                .workspace(path="nested")
                .builder(no_editable=no_editable)
                .with_packages(["my-app"])
                .with_remote_dependencies(prune_cache=False)
                .with_workspace_files()
                .with_local_dependencies()
                .container()
                .with_exec(["uv", "run", "--no-sync", "python", "-c", script])
                .sync()
            )

    @function
    async def uv_license_file_patterns(self) -> None:
        """License arrays filter package-relative files without replacing the scaffold."""
        source = _src("uv/tests/_packages/standalone-app")
        pyproject = await source.file("pyproject.toml").contents()
        files = ["LICENSE.txt", "NOTICE", "licenses/COPYING.md", "licenses/vendor/COPYING.txt"]
        for path in [*files, "nested/LICENSE.txt", "licenses/unrelated.txt"]:
            source = source.with_new_file(path, path)
        cases: list[tuple[list[str] | None, list[str]]] = [
            (None, []),
            ([], []),
            (["LICENSE.txt", "NOTICE"], ["LICENSE.txt", "NOTICE"]),
            (["LICEN[CS]E*", "NOTIC?", "licenses/**/COPYING.*"], files),
        ]
        for patterns, expected in cases:
            metadata = pyproject
            if patterns is not None:
                metadata = metadata.replace("[project]\n", f"[project]\nlicense-files = {patterns!r}\n")
            ctr = (
                uv(source.with_new_file("pyproject.toml", metadata).as_workspace())
                .workspace(".")
                .builder()
                .with_workspace_files()
                .container()
            )
            scaffold = ctr.directory(await ctr.workdir())
            actual = {path for path in await scaffold.glob("**/*") if not path.endswith("/")}
            assert actual == {"pyproject.toml", "uv.lock", "README.md", "src/standalone_app/__init__.py", *expected}, (
                patterns,
                actual,
            )
            assert await scaffold.file("pyproject.toml").contents() == metadata
            assert await scaffold.file("src/standalone_app/__init__.py").contents() == ""
            for path in expected:
                assert await scaffold.file(path).contents() == path

    @function
    async def uv_real_world(self) -> UvRealWorldProjects:
        """The pinned open-source projects in `uv/tests/real-world.yaml`, which the `uv` module must build."""
        configs = yaml.safe_load(await _src("uv/tests").file(_REAL_WORLD_PROJECTS).contents())
        return UvRealWorldProjects(repos=[config["repo"] for config in configs], configs=configs)

    @function
    async def uv_workspace_auto_install_uv(self) -> None:
        """Build with a base container that has no uv and verify auto_install_uv works."""
        bare = core().container().from_("debian:bookworm-slim").with_workdir("/workspace")
        ctr = (
            await uv(_fixture("uv/tests/_packages/workspace"))
            .workspace(".")
            .builder(base_container=bare)
            .with_packages(["my-app"])
            .with_dependencies()
            .container()
        )
        uv_path = await ctr.with_exec(["which", "uv"]).stdout()
        assert uv_path.strip() == "/uv/uv"

    @function
    async def uv_workspace_layer_cache(self) -> None:
        """Keep workspace metadata/dependencies stable when only package source changes."""
        source = _src("uv/tests/_packages/workspace")
        changed = source.with_new_file("my-app/src/my_app/cache_marker.py", "CACHE_MARKER = 'changed'\n")
        base = _base()
        first = (
            await uv(source.as_workspace())
            .workspace(".")
            .builder(base_container=base)
            .with_all_packages()
            .with_dependencies()
            .container()
        )
        second = (
            await uv(changed.as_workspace())
            .workspace(".")
            .builder(base_container=base)
            .with_all_packages()
            .with_dependencies()
            .container()
        )
        marker = await second.with_exec(
            ["python", "-c", "from my_app.cache_marker import CACHE_MARKER; print(CACHE_MARKER)"]
        ).stdout()
        if marker.strip() != "changed":
            raise AssertionError(f"expected source overlay to be live, got: {marker!r}")

        checker = core().container().from_("python:3.14-slim").with_workdir("/check")
        for name, image in (("base", base), ("first", first), ("second", second)):
            checker = checker.with_file(f"/check/{name}.tar", image.as_tarball())
        script = r"""
import json, tarfile

def layers(path):
    with tarfile.open(path) as archive:
        index = json.load(archive.extractfile("index.json"))
        digest = index["manifests"][0]["digest"].split(":", 1)[1]
        manifest = json.load(archive.extractfile(f"blobs/sha256/{digest}"))
        return [layer["digest"] for layer in manifest["layers"]]

base, first, second = (layers(f"/check/{name}.tar") for name in ("base", "first", "second"))
assert len(first) - len(base) <= 8, (len(base), len(first))
assert len(first) == len(second)
assert first[:-1] == second[:-1], (first, second)
assert first[-1] != second[-1]
print("LAYER_CACHE_OK")
"""
        output = await checker.with_exec(["python", "-c", script]).stdout()
        if "LAYER_CACHE_OK" not in output:
            raise AssertionError(f"expected source-only change to preserve build layers, got: {output!r}")

    @function
    async def uv_workspace_build_workspace_app(self) -> None:
        """Build a workspace where the target package is a flat app (no build-system)."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/workspace-app"))
            .workspace(".")
            .builder(base_container=_base())
            .with_packages(["my-app"])
            .with_dependencies()
            .container()
        )
        await ctr.with_exec(["python", "-c", "import my_lib, my_core"]).stdout()

    @function
    async def uv_workspace_build_workspace_flat(self) -> None:
        """Build a workspace where dependencies use flat layout (no src/ directory)."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/workspace-flat"))
            .workspace(".")
            .builder(base_container=_base())
            .with_packages(["my-app"])
            .with_dependencies()
            .container()
        )
        await ctr.with_exec(["python", "-c", "import my_app, my_lib, my_core"]).stdout()

    @function
    async def uv_workspace_standalone_selective_extra(self) -> None:
        """`extra=['viz']` installs only the viz extra's deps, not other extras or groups."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/standalone-app"))
            .workspace(".")
            .builder(base_container=_base())
            .with_packages(["standalone-app"])
            .with_extras(["viz"])
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(
            present=["standalone_app", "tabulate"],
            absent=["idna", "six", "packaging"],
        )
        await ctr.with_exec(["python", "-c", script]).stdout()

    @function
    async def uv_workspace_standalone_selective_group(self) -> None:
        """`group=['docs']` installs only the docs group's deps, not other groups or extras."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/standalone-app"))
            .workspace(".")
            .builder(base_container=_base())
            .with_packages(["standalone-app"])
            .with_groups(["docs"])
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(
            present=["six"],
            absent=["packaging", "tabulate", "idna"],
        )
        await ctr.with_exec(["python", "-c", script]).stdout()

    @function
    async def uv_workspace_no_install_packages(self) -> None:
        """`with_no_install_packages` leaves a locked dependency uninstalled and installs the rest."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/standalone-app"))
            .workspace(".")
            .builder(base_container=_base())
            .with_packages(["standalone-app"])
            .with_extras(["viz"])
            .with_no_install_packages(["tabulate"])
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(present=["standalone_app"], absent=["tabulate"])
        await ctr.with_exec(["python", "-c", script]).stdout()

    @function
    async def uv_workspace_locked_packages(self) -> None:
        """`locked_packages` lists every package in `uv.lock`, the workspace's own included."""
        packages = await uv(_fixture("uv/tests/_packages/standalone-app")).workspace(".").locked_packages()
        expected = ["idna", "packaging", "six", "standalone-app", "tabulate"]
        if packages != expected:
            raise AssertionError(f"expected {expected}, got {packages}")

    @function
    async def uv_workspace_builder_selection(self) -> None:
        """`builder` takes the selection as arguments, the same as the `with_*` calls."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/standalone-app"))
            .workspace(".")
            .builder(
                base_container=_base(),
                extras=["viz"],
                groups=["docs"],
                no_install_packages=["tabulate"],
                packages=["standalone-app"],
            )
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(present=["standalone_app", "six"], absent=["tabulate", "idna", "packaging"])
        await ctr.with_exec(["python", "-c", script]).stdout()

    @function
    async def uv_workspace_dependency_layers(self) -> None:
        """`with_dependency_layer` installs only what is selected, into whichever environment the base has."""
        unselected = ["idna", "six", "packaging"]
        layered = _assert_modules_script(present=["tabulate"], absent=["standalone_app", *unselected])
        installed = _assert_modules_script(present=["tabulate", "standalone_app"], absent=unselected)

        async def build(base: Container | None) -> None:
            builder = (
                uv(_fixture("uv/tests/_packages/standalone-app"))
                .workspace(".")
                .builder(base_container=base, groups=["docs"], packages=["standalone-app"])
                .with_extras(["viz"])
                .with_no_install_packages(["six"])
                .with_dependency_layer(["tab*", "idna"])
                .with_dependency_layer(["six", "packaging"])
            )
            run = ["sh", "-ec", '"$UV_PROJECT_ENVIRONMENT/bin/python" -c "$0"']
            await builder.container().with_exec([*run, layered]).sync()
            await builder.with_dependencies().container().with_exec([*run, installed]).sync()

        async with anyio.create_task_group() as tg:
            tg.start_soon(build, None)  # a uv-managed Python
            tg.start_soon(build, _base())  # the image's Python
            tg.start_soon(build, _base().with_env_variable("UV_PROJECT_ENVIRONMENT", "/opt/venv"))  # not created yet

        late = (
            uv(_fixture("uv/tests/_packages/standalone-app"))
            .workspace(".")
            .builder(base_container=_base(), extras=["viz"])
            .with_remote_dependencies()
            .with_dependency_layer(["tabulate"])
        )
        try:
            await late.container().sync()
        except QueryError as e:
            if "must come before" not in str(e):
                raise
        else:
            raise AssertionError("expected a dependency layer on top of uv.lock to be refused")

    @function
    async def uv_workspace_dependency_layer_builds(self) -> None:
        """`with_dependency_layer` builds git and sdist packages with the workspace's settings, so `uv sync` keeps them."""
        builder = (
            uv(_fixture("uv/tests/_packages/source-dependencies"))
            .workspace(".")
            .builder(base_container=_base())
            .with_dependency_layer(["docopt", "iniconfig"])
        )
        in_modules = (
            "cd /usr/local/lib/python3.14/site-packages; for module in docopt.py iniconfig/__init__.py; do {}; done"
        )
        # Reinstalling a package would undo the edit.
        edited = builder.container().with_exec(["sh", "-ec", in_modules.format('echo "# layer" >> $module')])
        synced = builder.with_container(edited).with_dependencies().container()
        await synced.with_exec(["sh", "-ec", in_modules.format('grep "# layer" $module')]).sync()

    @function
    async def uv_workspace_dependency_layer_cache(self) -> None:
        """A `uv.lock` change that leaves a dependency layer's packages alone keeps that layer."""
        source = _src("uv/tests/_packages/standalone-app")
        lock = await source.file("uv.lock").contents()
        changed = source.with_new_file("uv.lock", lock + "\n# changed\n")
        # Reinstalling the same packages can produce the same layer digest. Have every uv run
        # leave a random file, so that equal digests mean the layer was reused.
        shim = '#!/bin/sh\nhead -c 16 /dev/urandom > /uv-run\nexec /usr/local/bin/uv "$@"\n'
        base = (
            _base()
            .with_new_file("/shim/uv", shim, permissions=0o755)
            .with_env_variable("PATH", "/shim:${PATH}", expand=True)
        )

        def build(src: Directory) -> Container:
            return (
                uv(src.as_workspace())
                .workspace(".")
                .builder(base_container=base, extras=["viz", "net"])
                .with_dependency_layer(["tabulate"])
                .with_dependencies()
                .container()
            )

        checker = core().container().from_("python:3.14-slim").with_workdir("/check")
        for name, src in (("first", source), ("second", changed)):
            checker = checker.with_file(f"/check/{name}.tar", build(src).as_tarball())
        script = r"""
import json, tarfile

def layers_with(path, member):
    with tarfile.open(path) as archive:
        blob = lambda digest: archive.extractfile("blobs/" + digest.replace(":", "/"))
        index = json.load(archive.extractfile("index.json"))
        manifest = json.load(blob(index["manifests"][0]["digest"]))
        found = []
        for layer in manifest["layers"]:
            with tarfile.open(fileobj=blob(layer["digest"])) as contents:
                if any(name.endswith(member) for name in contents.getnames()):
                    found.append(layer["digest"])
        return found

heavy = [layers_with(f"/check/{name}.tar", "/site-packages/tabulate/__init__.py") for name in ("first", "second")]
other = [layers_with(f"/check/{name}.tar", "/site-packages/idna/__init__.py") for name in ("first", "second")]
assert len(heavy[0]) == 1 and heavy[0] == heavy[1], heavy
assert len(other[0]) == 1 and not set(heavy[0]) & set(other[0]), (heavy, other)
assert other[0] != other[1], other
print("DEPENDENCY_LAYER_CACHE_OK")
"""
        output = await checker.with_exec(["python", "-c", script]).stdout()
        if "DEPENDENCY_LAYER_CACHE_OK" not in output:
            raise AssertionError(f"expected the uv.lock change to keep the dependency layer, got: {output!r}")

    @function
    async def uv_workspace_shared_group_names(self) -> None:
        """A package's own `dev` group replaces the workspace root's, as in `uv sync --package`.

        The root's `lint` group still installs, since the package doesn't define one. It has
        a workspace package, whose source must be in the container.
        """
        # Every uv run leaves a random file, which stays the same only if the layer is reused.
        shim = '#!/bin/sh\nhead -c 16 /dev/urandom | base64 > /uv-run\nexec /usr/local/bin/uv "$@"\n'
        base = (
            _base()
            # `_base` has a uv older than 0.12.1, which always installs the root's group too.
            .with_file("/usr/local/bin/uv", core().container().from_("ghcr.io/astral-sh/uv:0.13.14").file("/uv"))
            .with_new_file("/shim/uv", shim, permissions=0o755)
            .with_env_variable("PATH", "/shim:${PATH}", expand=True)
        )
        source = _src("uv/tests/_packages/shared-group-names")
        pyproject = await source.file("my-app/pyproject.toml").contents()
        bumped = source.with_new_file("my-app/pyproject.toml", pyproject.replace("0.1.0", "0.2.0"))

        def remote(src: Directory) -> UvWorkspaceBuilder:
            return (
                uv(uv(src.as_workspace()).package_inputs(".", "my-app").as_workspace())
                .workspace(".")
                .builder(base_container=base, packages=["my-app"], all_groups=True)
                .with_remote_dependencies(prune_cache=False)
            )

        builder = remote(source)
        if await builder.container().exists("my-app"):
            raise AssertionError("with_remote_dependencies left the stub pyproject.toml in the image")
        run = await builder.container().file("/uv-run").contents()
        if run != await remote(bumped).container().file("/uv-run").contents():
            raise AssertionError("a version change in my-app reinstalled its remote dependencies")
        script = _assert_modules_script(present=["packaging", "idna", "my_helper.source"], absent=["six"])
        await builder.with_dependencies().container().with_exec(["python", "-c", script]).sync()

    @function
    async def uv_workspace_full_workspace_all_extras_all_groups(self) -> None:
        """Full workspace build with all extras (from my-app) and all groups (from root) installed."""
        ctr = (
            await uv(_fixture("uv/tests/_packages/workspace"))
            .workspace(".")
            .builder(base_container=_base())
            .with_all_packages()
            .with_all_extras()
            .with_all_groups()
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(
            present=["tabulate", "idna", "six", "packaging"],
            absent=[],
        )
        await ctr.with_exec(["python", "-c", script]).stdout()

    @check
    @function
    async def twingate_build(self) -> None:
        """Build the Twingate client container (no credentials needed)."""
        tg = twingate(service_key=core().set_secret("dummy", "{}"))
        await tg.ctr().with_exec(["twingated", "--version"]).sync()

    @function
    async def uv_workspace_pytest_self(self) -> None:
        """Run the uv module's own pytest suite inside a freshly built container.

        `install()` only copies `src/` for each package (to keep layer
        granularity tight). `tests/` has to be mounted explicitly so
        pytest can find them. Without it, `pytest -q` collects nothing
        and exits with code 5 (NO_TESTS_COLLECTED).
        """
        ctr = (
            await uv(_fixture("uv"))
            .workspace(".")
            .builder(base_container=_base())
            .with_packages(["uv"])
            .with_all_groups()
            .with_dependencies()
            .container()
        )
        workdir = await ctr.workdir()
        tests = _src("uv/tests")
        ctr = ctr.with_directory(f"{workdir}/tests", tests)
        await _with_pytest_otel(ctr).with_exec(["pytest", "-q"]).stdout()

    def _ruff_dirty_source(self) -> Directory:
        return (
            core()
            .directory()
            .with_new_file(
                "dirty.py",
                contents=("import os, sys, json\nimport os\nx=  1\ny = [1,2,3,]\nif x == True:\n    pass\n"),
            )
        )

    def _ruff_clean_source(self) -> Directory:
        return core().directory().with_new_file("clean.py", contents="x = 1\ny = [1, 2, 3]\n")

    async def _assert_changeset_only_modifies(self, changeset: Changeset, expected: set[str]) -> str:
        added = await changeset.added_paths()
        modified = await changeset.modified_paths()
        removed = await changeset.removed_paths()
        if added:
            msg = f"unexpected added paths: {added}"
            raise AssertionError(msg)
        if removed:
            msg = f"unexpected removed paths: {removed}"
            raise AssertionError(msg)
        if set(modified) != expected:
            msg = f"expected modified {expected}, got {set(modified)}"
            raise AssertionError(msg)
        return await changeset.as_patch().contents()

    @check
    @function
    async def all_ruff(self) -> None:
        """Run all checks for the `ruff` module in parallel."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(_in_span, self.ruff_check_fix)
            tg.start_soon(_in_span, self.ruff_format_fix)
            tg.start_soon(_in_span, self.ruff_check_clean)
            tg.start_soon(_in_span, self.ruff_format_clean)
            tg.start_soon(_in_span, self.ruff_check_unfixable)
            tg.start_soon(_in_span, self.ruff_version_resolution)

    @function
    async def ruff_check_fix(self) -> str:
        """The `check` generator fixes a dirty file and changes nothing else."""
        changeset = ruff(self._ruff_dirty_source().as_workspace()).check().changeset()
        return await self._assert_changeset_only_modifies(changeset, {"dirty.py"})

    @function
    async def ruff_format_fix(self) -> str:
        """The `format` generator formats a dirty file and changes nothing else."""
        changeset = ruff(self._ruff_dirty_source().as_workspace()).format().changeset()
        return await self._assert_changeset_only_modifies(changeset, {"dirty.py"})

    @function
    async def ruff_check_clean(self) -> None:
        """The `check` generator changes nothing on a clean file."""
        if not await ruff(self._ruff_clean_source().as_workspace()).check().changeset().is_empty():
            raise AssertionError("expected ruff check to change nothing on a clean file")

    @function
    async def ruff_format_clean(self) -> None:
        """The `format` generator changes nothing on a clean file."""
        if not await ruff(self._ruff_clean_source().as_workspace()).format().changeset().is_empty():
            raise AssertionError("expected ruff format to change nothing on a clean file")

    @function
    async def ruff_check_unfixable(self) -> None:
        """The `check` generator fails on a violation ruff can't fix."""
        source = core().directory().with_new_file("unfixable.py", contents="print(undefined)\n")
        try:
            await ruff(source.as_workspace()).check().changeset().sync()
        except QueryError:
            return
        raise AssertionError("expected ruff check to fail on an undefined name")

    @function
    async def ruff_version_resolution(self) -> None:
        """The ruff version comes from the first file that pins one, a range resolving to its lowest version."""

        def lock(*packages: str) -> str:
            return "version = 1\n" + "".join(f"\n[[package]]\n{package}" for package in packages)

        project = 'name = "myproject"\nversion = "0.1.0"\nsource = { editable = "." }\n'
        locked_ruff = 'name = "ruff"\nversion = "0.4.8"\nsource = { registry = "https://pypi.org/simple" }\n'
        # A local project named "ruff" doesn't shadow the locked dependency.
        local_ruff = 'name = "ruff"\nversion = "0.1.0"\nsource = { editable = "." }\n'
        cases = {
            "uv.lock": ({"uv.lock": lock(project, locked_ruff)}, "0.4.8"),
            "uv.lock with a project named ruff": ({"uv.lock": lock(local_ruff, locked_ruff)}, "0.4.8"),
            "uv.lock over ruff.toml": (
                {"uv.lock": lock(project, locked_ruff), "ruff.toml": 'required-version = "==0.5.0"\n'},
                "0.4.8",
            ),
            "exact pin": ({"ruff.toml": 'required-version = "==0.5.0"\n'}, "0.5.0"),
            "range": ({".ruff.toml": 'required-version = ">=0.4.4,<0.5.0"\n'}, "0.4.4"),
            "pyproject.toml past a uv.lock without ruff": (
                {"uv.lock": lock(project), "pyproject.toml": '[tool.ruff]\nrequired-version = ">=0.6.0"\n'},
                "0.6.0",
            ),
            "compatible release": ({"ruff.toml": 'required-version = "~=0.5"\n'}, "0.5.0"),
            "wildcard": ({"ruff.toml": 'required-version = "==0.5.*"\n'}, "0.5.0"),
            "exclusive lower bound": ({"ruff.toml": 'required-version = ">0.5.0"\n'}, "0.5.1"),
        }
        # Ranges with no lower bound left resolve to the module's default image.
        default = await ruff(core().directory().as_workspace()).version()
        cases["upper bound only"] = ({"ruff.toml": 'required-version = "<1.0.0"\n'}, default.removeprefix("ruff "))
        cases["lower bound excluded"] = (
            {"ruff.toml": 'required-version = ">=0.4.4,!=0.4.4"\n'},
            default.removeprefix("ruff "),
        )

        async def resolves(name: str, files: dict[str, str], expected: str) -> None:
            tree = core().directory()
            for path, contents in files.items():
                tree = tree.with_new_file(path, contents)
            if (version := await ruff(tree.as_workspace()).version()) != f"ruff {expected}":
                raise AssertionError(f"{name}: expected ruff {expected}, got {version}")

        async with anyio.create_task_group() as tg:
            for name, (files, expected) in cases.items():
                tg.start_soon(resolves, name, files, expected)

    @function
    async def uv_workspace_build_partial_workspace(self) -> None:
        """Build a project whose uv.lock references local deps that don't exist in the source tree.

        The missing dep (ext-pkg at ../../gone/ext-pkg) should be silently
        skipped. The present dep (my-dep at ../my-dep) should be installed.
        """
        ctr = (
            await uv(_fixture("uv/tests/_packages/partial-workspace"))
            .workspace("sub-project")
            .builder(base_container=_base())
            .with_packages(["sub-project"])
            .with_groups(["dev"])
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(
            present=["my_dep"],
            absent=["ext_pkg"],
        )
        await ctr.with_exec(["python", "-c", script]).stdout()

    @function
    async def uv_workspace_build_nested_standalone(self) -> None:
        """Build a standalone project at a non-root workspace path with a relative path dep.

        Regression test: when workspace_path != "." the container must mirror
        the repo's directory structure so that relative paths like ../lib in
        uv.lock resolve correctly. Also verifies dev deps are installed.
        """
        ctr = (
            await uv(_fixture("uv/tests/_packages/nested-standalone"))
            .workspace("app")
            .builder(base_container=_base())
            .with_groups(["dev"])
            .with_dependencies()
            .container()
        )
        script = _assert_modules_script(
            present=["six", "lib_pkg"],
            absent=[],
        )
        await ctr.with_exec(["python", "-c", script]).stdout()

    @function
    async def uv_path_dependency_real_source(self) -> None:
        """An editable build installs a non-editable `path` dependency from its real source.

        Regression test: uv installs a `path` source without `editable = true`
        (`directory` in uv.lock) as a built wheel, even when the build is editable.
        Built against the scaffold stubs, it baked an empty module into
        site-packages, which still imports. So assert `hello()`'s return value.
        """
        ctr = (
            await uv(_fixture("uv/tests/_packages/path-dependency"))
            .workspace("app")
            .builder(base_container=_base())
            .with_dependencies()
            .container()
        )
        out = await ctr.with_exec(["python", "-c", "import lib_pkg; print(lib_pkg.hello())"]).stdout()
        if out.strip() != "Hello from lib-pkg!":
            raise AssertionError(f"expected lib-pkg's real source, got: {out!r}")

    # ---- pyproject module checks ----

    @staticmethod
    def _pyproject_tree() -> Directory:
        """A uv workspace with a workspace source, an inherited path source and unrelated nested projects."""

        def manifest(name: str, extra: str = "") -> str:
            return f'[project]\nname = "{name}"\nversion = "0"\n{extra}'

        return (
            core()
            .directory()
            .with_new_file(
                "pyproject.toml",
                manifest(
                    "root",
                    '[tool.uv.workspace]\nmembers = ["packages/*"]\n'
                    '[tool.uv.sources]\nshared = { path = "vendor/shared" }\n',
                ),
            )
            .with_new_file("uv.lock", "")
            .with_new_file(
                "packages/a/pyproject.toml",
                manifest("a", 'dependencies = ["b", "shared"]\n[tool.uv.sources]\nb = { workspace = true }\n'),
            )
            .with_new_file("packages/a/src/a/__init__.py", "")
            .with_new_file("packages/b/pyproject.toml", manifest("b"))
            .with_new_file("packages/b/src/b/__init__.py", "")
            .with_new_file("packages/b/tests/fixture/pyproject.toml", manifest("fixture"))
            .with_new_file("vendor/shared/pyproject.toml", manifest("shared"))
            .with_new_file("vendor/shared/shared.py", "")
            .with_new_file("tools/x/pyproject.toml", manifest("x"))
            .with_new_file("tools/x/pylock.prod.toml", "")
            .with_new_file("tests/_packages/f/pyproject.toml", manifest("f"))
            .with_new_file("tests/_packages/f/uv.lock", "")
        )

    @staticmethod
    def _assert_equal(actual: object, expected: object) -> None:
        if actual != expected:
            raise AssertionError(f"expected {expected!r}, got {actual!r}")

    @check
    @function
    async def all_pyproject(self) -> None:
        """Run all checks for the `pyproject` module in parallel."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(_in_span, self.pyproject_discovers_projects_and_workspaces)
            tg.start_soon(_in_span, self.pyproject_workspace_markers)
            tg.start_soon(_in_span, self.pyproject_respects_gitignore)
            tg.start_soon(_in_span, self.pyproject_project_source)
            tg.start_soon(_in_span, self.pyproject_project_files)
            tg.start_soon(_in_span, self.pyproject_workspace_source_and_manifests)
            tg.start_soon(_in_span, self.pyproject_manifest_parsing)
            tg.start_soon(_in_span, self.pyproject_invalid_manifest)
            tg.start_soon(_in_span, self.pyproject_standalone_project)
            tg.start_soon(_in_span, self.pyproject_ancestor_manifests)
            tg.start_soon(_in_span, self.pyproject_uv_workspace_members)
            tg.start_soon(_in_span, self.pyproject_workspace_without_uv_table)
            tg.start_soon(_in_span, self.pyproject_dependency_resolution)
            tg.start_soon(_in_span, self.pyproject_workspace_sources)
            tg.start_soon(_in_span, self.pyproject_unrelated_nested)
            tg.start_soon(_in_span, self.pyproject_nested_workspaces)
            tg.start_soon(_in_span, self.pyproject_layout)

    @function
    async def pyproject_discovers_projects_and_workspaces(self) -> None:
        """Every pyproject.toml is a project and every uv.lock a workspace, less `exclude`."""
        found = pyproject(self._pyproject_tree().as_workspace(), exclude=["**/tests/_packages/**"])
        self._assert_equal(
            await found.projects().keys(),
            [".", "packages/a", "packages/b", "packages/b/tests/fixture", "tools/x", "vendor/shared"],
        )
        self._assert_equal(await found.workspaces().keys(), ["."])
        root = found.workspaces().get(".")
        self._assert_equal(await root.members(), [".", "packages/a", "packages/b"])
        self._assert_equal(await root.local_dependencies(), ["vendor/shared"])
        self._assert_equal(await root.projects().keys(), [".", "packages/a", "packages/b"])
        a = found.projects().get("packages/a")
        self._assert_equal(await a.workspace(), ".")
        self._assert_equal(await a.local_dependencies(), ["packages/b", "vendor/shared"])
        self._assert_equal(await found.projects().get("tools/x").workspace(), None)
        # The batch functions hold the same items, in the collections' order.
        self._assert_equal(
            [await project.path() for project in await found.project_list()], await found.projects().keys()
        )
        self._assert_equal(
            [await workspace.path() for workspace in await found.workspace_list()], await found.workspaces().keys()
        )

    @function
    async def pyproject_workspace_markers(self) -> None:
        """`workspace_markers` decides which files make a directory a workspace."""
        found = pyproject(
            self._pyproject_tree().as_workspace(),
            exclude=["**/tests/_packages/**"],
            workspace_markers=["uv.lock", "pylock.prod.toml"],
        )
        self._assert_equal(await found.workspaces().keys(), [".", "tools/x"])
        x = found.workspaces().get("tools/x")
        self._assert_equal(await x.lockfiles(), ["pylock.prod.toml"])
        self._assert_equal(await x.members(), ["tools/x"])

    @function
    async def pyproject_respects_gitignore(self) -> None:
        """A gitignored copy of the repository (e.g. an agent worktree) adds no projects or workspaces.

        `Workspace.find_roots` walks gitignored directories, so discovery has to
        filter what it finds through the `.gitignore` files itself.
        """
        tree = (
            self._pyproject_tree()
            .with_new_file(".gitignore", ".claude/worktrees/\n")
            .with_new_file(".claude/worktrees/wt1/pyproject.toml", '[project]\nname = "root"\nversion = "0"\n')
            .with_new_file(".claude/worktrees/wt1/uv.lock", "")
        )
        found = pyproject(tree.as_workspace(), exclude=["**/tests/_packages/**"])
        self._assert_equal(
            await found.projects().keys(),
            [".", "packages/a", "packages/b", "packages/b/tests/fixture", "tools/x", "vendor/shared"],
        )
        self._assert_equal(await found.workspaces().keys(), ["."])

    @function
    async def pyproject_project_source(self) -> None:
        """A project's source holds its own files and its local dependencies', and nothing else."""
        ws = self._pyproject_tree().as_workspace()
        source = pyproject(ws).projects().get("packages/a").source()
        self._assert_equal(
            sorted(await source.glob("**/*.py")),
            ["packages/a/src/a/__init__.py", "packages/b/src/b/__init__.py", "vendor/shared/shared.py"],
        )
        self._assert_equal(await source.glob("packages/b/tests/**"), [])

    @function
    async def pyproject_project_files(self) -> None:
        """A project's files stop at the projects nested in it, needed or not."""
        ws = self._pyproject_tree().as_workspace()
        files = pyproject(ws).projects().get("packages/b").files()
        self._assert_equal(
            sorted(await files.glob("**/*.toml")),
            ["packages/b/pyproject.toml"],
        )
        root = pyproject(ws).projects().get(".").files()
        self._assert_equal(sorted(await root.glob("**/pyproject.toml")), ["pyproject.toml"])

    @function
    async def pyproject_workspace_source_and_manifests(self) -> None:
        """A workspace's source leaves out unrelated nested projects; its manifests hold only resolver inputs."""
        ws = self._pyproject_tree().as_workspace()
        root = pyproject(ws).workspaces().get(".")
        self._assert_equal(
            sorted(await root.source().glob("**/pyproject.toml")),
            [
                "packages/a/pyproject.toml",
                "packages/b/pyproject.toml",
                "pyproject.toml",
                "vendor/shared/pyproject.toml",
            ],
        )
        manifests = await root.manifests().glob("**/*.*")
        self._assert_equal(
            sorted(manifests),
            [
                "packages/a/pyproject.toml",
                "packages/b/pyproject.toml",
                "pyproject.toml",
                "uv.lock",
                "vendor/shared/pyproject.toml",
            ],
        )

    # The discovery rules, each on a tree built for it. Paths are workspace-root-relative.

    @staticmethod
    def _pyproject_manifest(name: str, extra: str = "", *dependencies: str) -> str:
        """A `pyproject.toml` for project `name` declaring `dependencies`, with `extra` appended."""
        quoted = ", ".join(f'"{dependency}"' for dependency in dependencies)
        return f'[project]\nname = "{name}"\nversion = "0"\ndependencies = [{quoted}]\n{extra}'

    @classmethod
    def _pyproject_uv_workspace(
        cls, name: str, members: list[str], exclude: list[str] | None = None, extra: str = ""
    ) -> str:
        """A uv workspace root's `pyproject.toml`."""
        table = f"\n[tool.uv.workspace]\nmembers = {members!r}\n".replace("'", '"')
        if exclude:
            table += f"exclude = {exclude!r}\n".replace("'", '"')
        return cls._pyproject_manifest(name) + table + extra

    @staticmethod
    def _pyproject_of(files: dict[str, str], **kwargs: Any) -> Pyproject:
        """The `pyproject` module over a workspace holding `files` (path: contents)."""
        tree = core().directory()
        for path, contents in files.items():
            tree = tree.with_new_file(path, contents)
        return pyproject(tree.as_workspace(), **kwargs)

    @function
    async def pyproject_manifest_parsing(self) -> None:
        """`[tool.uv.sources]` and the declared dependencies read as uv reads them."""
        m = self._pyproject_manifest
        found = self._pyproject_of(
            {
                # Source keys normalize, and a path resolves against the declaring project.
                "apps/web/pyproject.toml": m(
                    "web", '[tool.uv.sources]\nMy_Lib = { path = "../../libs/my-lib" }\n', "my.lib"
                ),
                "libs/my-lib/pyproject.toml": m("my-lib"),
                # A marker-split source keeps each alternative's path.
                "split/pyproject.toml": m(
                    "split",
                    "[tool.uv.sources]\n"
                    'torch = [{ path = "wheels/a.whl", marker = "sys_platform == \'linux\'" }, { index = "pytorch" }]\n',
                    "torch",
                ),
                # A dotted key under `[tool.uv]` is a source too.
                "dotted/pyproject.toml": m("dotted", '[tool.uv]\nsources.lib = { path = "lib" }\n', "lib"),
                "dotted/lib/pyproject.toml": m("lib"),
                # Extras, dependency groups (not their `include-group` entries) and legacy dev-dependencies declare too.
                "declared/pyproject.toml": m(
                    "declared",
                    "[project.optional-dependencies]\nviz = [\"Tabulate>=0.9; python_version>'3'\"]\n"
                    '[dependency-groups]\ndev = ["pytest", { include-group = "lint" }]\nlint = ["ruff[all]"]\n'
                    '[tool.uv]\ndev-dependencies = ["mypy==1.0"]\n'
                    "[tool.uv.sources]\n"
                    + "".join(
                        f'{name} = {{ path = "libs/{name}" }}\n'
                        for name in ["my-lib", "tabulate", "pytest", "ruff", "mypy", "lint"]
                    ),
                    "My_Lib @ file:///x",
                ),
                **{
                    f"declared/libs/{name}/pyproject.toml": m(name)
                    for name in ["my-lib", "tabulate", "pytest", "ruff", "mypy", "lint"]
                },
                "generated/pyproject.toml": m("generated", '[tool.dagger]\ngenerated = "core"\n'),
                "other-tool/pyproject.toml": m("other-tool", "[tool.dagger]\nother = 1\n"),
            }
        )
        projects = found.projects()
        self._assert_equal(await projects.get("apps/web").local_dependencies(), ["libs/my-lib"])
        self._assert_equal(
            await projects.get("split").include(), ["split", "split/**", "split/wheels/a.whl", "split/wheels/a.whl/**"]
        )
        self._assert_equal(await projects.get("dotted").local_dependencies(), ["dotted/lib"])
        self._assert_equal(
            await projects.get("declared").local_dependencies(),
            [f"declared/libs/{name}" for name in ["my-lib", "mypy", "pytest", "ruff", "tabulate"]],
        )
        self._assert_equal(await projects.get("generated").generated(), True)
        self._assert_equal(await projects.get("other-tool").generated(), False)
        self._assert_equal(await projects.get("apps/web").generated(), False)

    @function
    async def pyproject_invalid_manifest(self) -> None:
        """A malformed `pyproject.toml` fails discovery naming its file, unless excluded and needed by none."""
        files = {
            "good/pyproject.toml": self._pyproject_manifest("good"),
            "good/uv.lock": "",
            "bad/pyproject.toml": "[project\n",
        }
        self._assert_equal(await self._pyproject_of(files, exclude=["bad"]).projects().get("good").name(), "good")
        try:
            await self._pyproject_of(files).projects().keys()
        except QueryError as exc:
            if "bad/pyproject.toml" not in str(exc):
                raise AssertionError(f"expected the error to name bad/pyproject.toml, got: {exc}") from exc
            return
        raise AssertionError("expected a malformed pyproject.toml to fail discovery")

    @function
    async def pyproject_standalone_project(self) -> None:
        """A project with its own lockfile is its workspace's only member, and loads only its own tree."""
        found = self._pyproject_of({"app/pyproject.toml": self._pyproject_manifest("app"), "app/uv.lock": ""})
        app = found.projects().get("app")
        workspace = found.workspaces().get("app")
        self._assert_equal(await app.workspace(), "app")
        self._assert_equal(await app.local_dependencies(), [])
        self._assert_equal(await app.include(), ["app", "app/**"])
        self._assert_equal(await app.exclude(), await workspace.manifest_exclude())
        self._assert_equal(await workspace.members(), ["app"])
        self._assert_equal(
            await workspace.manifest_include(),
            ["app/uv.lock", "app/uv.toml", "app/pyproject.toml", "app/.python-version"],
        )

    @function
    async def pyproject_ancestor_manifests(self) -> None:
        """A workspace's manifests hold the `pyproject.toml` of every project above it, which uv reads."""
        found = self._pyproject_of(
            {
                "parent/pyproject.toml": self._pyproject_manifest("parent"),
                "parent/app/pyproject.toml": self._pyproject_manifest("app"),
                "parent/app/uv.lock": "",
            }
        )
        self._assert_equal(
            await found.workspaces().get("parent/app").manifest_include(),
            [
                "parent/app/uv.lock",
                "parent/app/uv.toml",
                "parent/app/pyproject.toml",
                "parent/app/.python-version",
                "parent/pyproject.toml",
                "parent/.python-version",
            ],
        )

    @function
    async def pyproject_uv_workspace_members(self) -> None:
        """`[tool.uv.workspace]` members and exclude select the members; the rest stay out of the source."""
        m = self._pyproject_manifest
        found = self._pyproject_of(
            {
                "ws/pyproject.toml": self._pyproject_uv_workspace(
                    "root", ["packages/*", "./tools/cli/"], ["packages/skip"]
                ),
                "ws/uv.lock": "",
                "ws/packages/a/pyproject.toml": m("a"),
                "ws/packages/skip/pyproject.toml": m("skip"),
                "ws/packages/a/nested/pyproject.toml": m("nested"),
                "ws/tools/cli/pyproject.toml": m("cli"),
                "ws/tools/other/pyproject.toml": m("other"),
            }
        )
        workspace = found.workspaces().get("ws")
        self._assert_equal(await workspace.members(), ["ws", "ws/packages/a", "ws/tools/cli"])
        projects = found.projects()
        self._assert_equal(await projects.get("ws/packages/a").workspace(), "ws")
        self._assert_equal(await projects.get("ws/packages/skip").workspace(), None)
        self._assert_equal(await projects.get("ws/tools/other").workspace(), None)
        exclude = await workspace.exclude()
        self._assert_equal(
            exclude[len(await workspace.manifest_exclude()) :],
            [
                "ws/packages/a/nested",
                "ws/packages/a/nested/**",
                "ws/packages/skip",
                "ws/packages/skip/**",
                "ws/tools/other",
                "ws/tools/other/**",
            ],
        )

    @function
    async def pyproject_workspace_without_uv_table(self) -> None:
        """A workspace with no `[tool.uv.workspace]` has its root project alone; a bare lockfile has none."""
        m = self._pyproject_manifest
        found = self._pyproject_of(
            {
                "pyproject.toml": m("root"),
                "pylock.toml": "",
                "sub/pyproject.toml": m("sub"),
                "locks/pylock.toml": "",
            }
        )
        root = found.workspaces().get(".")
        self._assert_equal(await root.members(), ["."])
        self._assert_equal(await root.lockfiles(), ["pylock.toml"])
        self._assert_equal((await root.manifest_include())[0], "pylock.toml")
        self._assert_equal(await found.projects().get("sub").workspace(), None)
        locks = found.workspaces().get("locks")
        self._assert_equal(await locks.members(), [])
        self._assert_equal(await locks.include(), ["locks", "locks/**"])

    @function
    async def pyproject_dependency_resolution(self) -> None:
        """Path sources resolve transitively, through cycles, by normalized name, and only for declared packages."""
        m = self._pyproject_manifest
        found = self._pyproject_of(
            {
                # A path source outside the workspace root still loads.
                "nested/app/pyproject.toml": m(
                    "app", '[tool.uv.sources]\nlib = { path = "../my-lib", editable = true }\n', "lib"
                ),
                "nested/app/uv.lock": "",
                "nested/my-lib/pyproject.toml": m("lib"),
                # Transitive, and cyclic.
                "chain/app/pyproject.toml": m("app", '[tool.uv.sources]\nb = { path = "../b" }\n', "b"),
                "chain/b/pyproject.toml": m("b", '[tool.uv.sources]\nc = { path = "../c" }\n', "c"),
                "chain/c/pyproject.toml": m("c"),
                "cycle/a/pyproject.toml": m("a", '[tool.uv.sources]\nb = { path = "../b" }\n', "b"),
                "cycle/b/pyproject.toml": m("b", '[tool.uv.sources]\na = { path = "../a" }\n', "a"),
                # Missing and escaping sources: a missing path stays in, one above the root is left out.
                "missing/sub/pyproject.toml": m(
                    "sub",
                    "[tool.uv.sources]\n"
                    'gone = { path = "../gone/pkg" }\n'
                    'outside = { path = "../../../outside" }\n'
                    'wheel = { path = "../wheels/w.whl" }\n',
                    "gone",
                    "outside",
                    "wheel",
                ),
                "missing/sub/uv.lock": "",
            }
        )
        projects = found.projects()
        app = projects.get("nested/app")
        self._assert_equal(await app.local_dependencies(), ["nested/my-lib"])
        self._assert_equal(await app.include(), ["nested/app", "nested/app/**", "nested/my-lib", "nested/my-lib/**"])
        nested = found.workspaces().get("nested/app")
        self._assert_equal(await nested.local_dependencies(), ["nested/my-lib"])
        if "nested/my-lib/pyproject.toml" not in await nested.manifest_include():
            raise AssertionError("expected the path dependency's pyproject.toml in the manifests")
        self._assert_equal(await projects.get("nested/my-lib").workspace(), None)
        self._assert_equal(await projects.get("chain/app").local_dependencies(), ["chain/b", "chain/c"])
        self._assert_equal(await projects.get("cycle/a").local_dependencies(), ["cycle/b"])
        sub = projects.get("missing/sub")
        self._assert_equal(await sub.local_dependencies(), [])
        self._assert_equal(
            await sub.include(),
            [
                "missing/sub",
                "missing/sub/**",
                "missing/gone/pkg",
                "missing/gone/pkg/**",
                "missing/wheels/w.whl",
                "missing/wheels/w.whl/**",
            ],
        )
        if "missing/wheels/w.whl" not in await found.workspaces().get("missing/sub").manifest_include():
            raise AssertionError("expected the wheel, no project, whole in the manifests")

    @function
    async def pyproject_workspace_sources(self) -> None:
        """Workspace sources name members by normalized name; members inherit the root's sources, overridden by their own."""
        m = self._pyproject_manifest
        uv_workspace = self._pyproject_uv_workspace
        found = self._pyproject_of(
            {
                # Sources for packages a project doesn't declare are ignored.
                "pyproject.toml": uv_workspace(
                    "root",
                    ["libs/*", "apps/*"],
                    extra='[tool.uv.sources]\na = { workspace = true }\nb = { workspace = true }\nmy-lib = { workspace = true }\nshared = { path = "vendor/a" }\n',
                ),
                "uv.lock": "",
                "libs/a/pyproject.toml": m("a", "", "b"),
                "libs/b/pyproject.toml": m("b"),
                "libs/my_lib/pyproject.toml": m("My.Lib"),
                "apps/web/pyproject.toml": m("web", "", "my-lib", "shared"),
                "apps/api/pyproject.toml": m(
                    "api", '[tool.uv.sources]\nshared = { path = "../../vendor/b" }\n', "shared"
                ),
                "vendor/a/pyproject.toml": m("vendor-a"),
                "vendor/b/pyproject.toml": m("vendor-b"),
                "tool/pyproject.toml": m("tool", '[tool.uv.sources]\na = { path = "../libs/a" }\n', "a"),
                "tool/uv.lock": "",
            }
        )
        projects = found.projects()
        self._assert_equal(await projects.get("libs/a").local_dependencies(), ["libs/b"])
        self._assert_equal(await projects.get("libs/b").local_dependencies(), [])
        self._assert_equal(await projects.get("tool").local_dependencies(), ["libs/a", "libs/b"])
        web = projects.get("apps/web")
        self._assert_equal(await web.local_dependencies(), ["libs/my_lib", "vendor/a"])
        self._assert_equal(
            await web.include(), ["apps/web", "apps/web/**", "libs/my_lib", "libs/my_lib/**", "vendor/a", "vendor/a/**"]
        )
        self._assert_equal(await projects.get("apps/api").local_dependencies(), ["vendor/b"])

    @function
    async def pyproject_unrelated_nested(self) -> None:
        """A root project's source leaves out the projects nested in it that it doesn't need."""
        m = self._pyproject_manifest
        found = self._pyproject_of(
            {
                "pyproject.toml": m("root", '[tool.uv.sources]\nlib = { path = "lib" }\n', "lib"),
                "uv.lock": "",
                "lib/pyproject.toml": m("lib"),
                "lib/tests/fixture/pyproject.toml": m("fixture"),
                "tools/a/pyproject.toml": m("a"),
                "tools/a/deep/pyproject.toml": m("deep"),
            }
        )
        root = found.projects().get(".")
        self._assert_equal(await root.nested(), ["lib", "tools/a"])
        self._assert_equal(await root.include(), ["**", "lib", "lib/**"])
        exclude = await root.exclude()
        self._assert_equal(
            exclude[len(await found.workspaces().get(".").manifest_exclude()) :],
            ["lib/tests/fixture", "lib/tests/fixture/**", "tools/a", "tools/a/**"],
        )

    @function
    async def pyproject_nested_workspaces(self) -> None:
        """A project belongs to the deepest workspace that has it as a member; a root's markers sort by name."""
        found = self._pyproject_of(
            {
                "pyproject.toml": self._pyproject_uv_workspace("outer", ["**"]),
                "uv.lock": "",
                "inner/pyproject.toml": self._pyproject_uv_workspace("inner", ["pkg"]),
                "inner/uv.lock": "",
                "inner/pkg/pyproject.toml": self._pyproject_manifest("pkg"),
                "a/pyproject.toml": self._pyproject_manifest("a"),
                "a/uv.lock": "",
                "a/pylock.toml": "",
            }
        )
        projects = found.projects()
        self._assert_equal(await projects.get("inner/pkg").workspace(), "inner")
        self._assert_equal(await projects.get(".").workspace(), ".")
        self._assert_equal(await found.workspaces().get("a").lockfiles(), ["pylock.toml", "uv.lock"])

    @function
    async def pyproject_layout(self) -> None:
        """`layout` copies every project's and workspace's path and patterns, named as their fields."""
        found = pyproject(self._pyproject_tree().as_workspace(), exclude=["**/tests/_packages/**"])
        layout = json.loads(await found.layout())
        project = found.projects().get("packages/a")
        self._assert_equal(
            next(item for item in layout["projects"] if item["path"] == "packages/a"),
            {
                "path": "packages/a",
                "include": await project.include(),
                "exclude": await project.exclude(),
                "filesInclude": await project.files_include(),
                "filesExclude": await project.files_exclude(),
            },
        )
        workspace = found.workspaces().get(".")
        self._assert_equal(
            layout["workspaces"],
            [
                {
                    "path": ".",
                    "members": await workspace.members(),
                    "localDependencies": await workspace.local_dependencies(),
                    "include": await workspace.include(),
                    "exclude": await workspace.exclude(),
                    "manifestInclude": await workspace.manifest_include(),
                    "manifestExclude": await workspace.manifest_exclude(),
                }
            ],
        )

    # ---- deptry module checks ----

    def _deptry_project(self, pyproject: str, sources: dict[str, str]) -> Directory:
        """A standalone project from `pyproject` and `sources`, with a uv.lock locking deptry in its `dev` group."""
        name = tomllib.loads(pyproject)["project"]["name"]
        d = (
            core()
            .directory()
            .with_new_file("pyproject.toml", pyproject)
            .with_new_file("uv.lock", _deptry_lock(name, source="editable", groups={"dev": ["0.25.1"]}))
        )
        for path, content in sources.items():
            d = d.with_new_file(path, content)
        return d

    @staticmethod
    async def _deptry_check_all(src: Directory, subset: list[str] | None = None) -> None:
        """Run deptry on every project in `src` (or the `subset` of them), as `dagger check` does."""
        projects = deptry(src.as_workspace()).projects()
        if subset is not None:
            projects = projects.subset(subset)
        for project in await projects.list_():
            await _run_check(project.check())

    # ---- zensical module checks ----

    @check
    @function
    async def all_zensical(self) -> None:
        """Run all checks for the `zensical` module in parallel."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(_in_span, self.zensical_discovers_projects)
            tg.start_soon(_in_span, self.zensical_builds_module_docs)
            tg.start_soon(_in_span, self.zensical_strict_fails_on_broken_link)
            tg.start_soon(_in_span, self.zensical_site_settings)

    @function
    async def zensical_discovers_projects(self) -> None:
        """`projects` finds one site per zensical.toml, in the innermost uv workspace holding it.

        Docs in a workspace member build that member's package; docs outside
        every uv workspace have none.
        """
        src = (
            core()
            .directory()
            .with_new_file("pyproject.toml", '[project]\nname = "root"\nversion = "0"\n')
            .with_new_file("uv.lock", "version = 1\n")
            .with_new_file("zensical.toml", "[project]\n")
            .with_new_file("member/pyproject.toml", '[project]\nname = "member"\nversion = "0"\n')
            .with_new_file("member/zensical.toml", "[project]\n")
            .with_new_file("nested/uv.lock", "version = 1\n")
            .with_new_file("nested/pyproject.toml", '[project]\nname = "nested"\nversion = "0"\n')
            .with_new_file("nested/zensical.toml", "[project]\n")
        )
        projects = zensical(src.as_workspace()).projects()
        paths = await projects.keys()
        if paths != [".", "member", "nested"]:
            raise AssertionError(f"expected ['.', 'member', 'nested'], got {paths}")
        workspaces = {path: await projects.get(path).workspace() for path in paths}
        if workspaces != {".": ".", "member": ".", "nested": "nested"}:
            raise AssertionError(f"unexpected workspaces: {workspaces}")

    @function
    async def zensical_builds_module_docs(self) -> None:
        """The deptry module's docs build in its uv workspace, with its `docs` group."""
        site = zensical(_src("deptry").as_workspace()).projects().get(".").site()
        entries = await site.entries()
        if "index.html" not in entries:
            raise AssertionError(f"expected index.html in the built site, got {entries}")

    @function
    async def zensical_strict_fails_on_broken_link(self) -> None:
        """With `strict` (the default), a broken link fails the build."""
        src = _src("deptry").with_new_file("docs/index.md", "[broken](missing.md)\n")
        try:
            await _run_check(zensical(src.as_workspace()).projects().get(".").check())
        except CheckFailedError:
            return
        raise AssertionError("expected the strict build to fail on a broken link")

    @check
    @function
    async def all_deptry(self) -> None:
        """Run all checks for the `deptry` module in parallel."""
        tests = [
            self.deptry_discovers_projects,
            self.deptry_clean_flat_layout,
            self.deptry_clean_src_layout,
            self.deptry_detects_issue,
            self.deptry_project_settings,
            self.deptry_subset,
            self.deptry_projects_exclude,
            self.deptry_config_opts_in_nonstandard_layout,
            self.deptry_skips_project_without_layout_or_config,
            self.deptry_version_from_lock,
        ]

        async def run(test: Callable[[], Awaitable[None]]) -> None:
            # Most fixtures are a single project at `.`: the test's name says which one a span belongs to.
            with get_tracer().start_as_current_span(f"Test deptry: {test.__name__.removeprefix('deptry_')}"):
                await test()

        async with anyio.create_task_group() as tg:
            for test in tests:
                tg.start_soon(run, test)

    @function
    async def deptry_version_from_lock(self) -> None:
        """Each project runs the deptry its uv workspace's uv.lock locks in the `group` setting's group, `dev`
        by default, and a project without one fails."""
        pyproject = '[project]\nname = "{name}"\nversion = "0"\ndependencies = []\n'
        src = (
            core()
            .directory()
            .with_new_file("pyproject.toml", '[tool.uv.workspace]\nmembers = ["member"]\n')
            .with_new_file(
                "uv.lock", _deptry_lock("root", source="virtual", groups={"dev": ["0.24.0"], "lint": ["0.25.1"]})
            )
            .with_new_file("member/pyproject.toml", pyproject.format(name="member"))
            .with_new_file("member/member/__init__.py", "")
            .with_new_file("unlocked/pyproject.toml", pyproject.format(name="unlocked"))
            .with_new_file("unlocked/unlocked/__init__.py", "")
        )
        member = deptry(src.as_workspace()).projects().get("member")
        if (version := await member.version()) != "0.24.0":
            raise AssertionError(f"expected the dev group's 0.24.0, got {version}")
        # The locked version installs and runs.
        await _run_check(member.check())
        lint = deptry(src.as_workspace(), group="lint").projects().get("member")
        if (version := await lint.version()) != "0.25.1":
            raise AssertionError(f"expected the lint group's 0.25.1, got {version}")
        try:
            await deptry(src.as_workspace()).projects().get("unlocked").version()
        except QueryError as exc:
            # The module's error is in the stderr of the failed call, not its message.
            if "no unlocked/uv.lock" not in getattr(exc, "stderr", str(exc)):
                raise
        else:
            raise AssertionError("expected a project without a uv.lock to fail")

    @function
    async def deptry_discovers_projects(self) -> None:
        """`projects` finds one entry per pyproject.toml that declares dependencies.

        A tooling-only pyproject (no `[project].dependencies`) and a
        Dagger-generated one (`[tool.dagger] generated`) are left out.
        """
        pyproject = '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
        src = (
            core()
            .directory()
            .with_new_file("a/pyproject.toml", pyproject)
            .with_new_file("a/x/__init__.py", "")
            .with_new_file("b/c/pyproject.toml", pyproject)
            .with_new_file("b/c/x/__init__.py", "")
            .with_new_file("tool/pyproject.toml", "[tool.ruff]\nline-length = 100\n")
            .with_new_file("a/sdk/pyproject.toml", pyproject + '[tool.dagger]\ngenerated = "runtime"\n')
            .with_new_file("a/sdk/src/x/__init__.py", "")
        )
        projects = await deptry(src.as_workspace()).projects().keys()
        if projects != ["a", "b/c"]:
            raise AssertionError(f"expected ['a', 'b/c'], got {projects}")

    @function
    async def deptry_clean_flat_layout(self) -> None:
        """A flat-layout project whose deps are all declared and used passes."""
        src = self._deptry_project(
            '[project]\nname = "flatpkg"\nversion = "0"\ndependencies = ["requests"]\n',
            {
                "flatpkg/__init__.py": "import requests\nfrom flatpkg import foo\n",
                "flatpkg/foo.py": "",
            },
        )
        await self._deptry_check_all(src)

    @function
    async def deptry_clean_src_layout(self) -> None:
        """A `src`-layout project passes: its own package isn't misreported as third-party.

        Regression test for `--known-first-party`: a bare `deptry .` on a src
        layout flags the project's own imports as DEP001/DEP003.
        """
        src = self._deptry_project(
            '[project]\nname = "src-pkg"\nversion = "0"\ndependencies = ["requests"]\n',
            {
                "src/src_pkg/__init__.py": "import requests\nimport src_pkg.foo\n",
                "src/src_pkg/foo.py": "",
            },
        )
        await self._deptry_check_all(src)

    @function
    async def deptry_project_settings(self) -> None:
        """A project's `[tool.typesafe_daggerverse.deptry]` table overrides the module's `args`."""
        pyproject = '[project]\nname = "badpkg"\nversion = "0"\ndependencies = ["requests"]\n'
        sources = {"src/badpkg/__init__.py": "x = 1\n"}
        # The unused dependency fails the check (see `deptry_detects_issue`) unless the project ignores the rule.
        table = '\n[tool.typesafe_daggerverse.deptry]\nargs = ["--ignore", "DEP002"]\n'
        await self._deptry_check_all(self._deptry_project(pyproject + table, sources))
        try:
            await (
                deptry(
                    self._deptry_project(
                        pyproject + "\n[tool.typesafe_daggerverse.deptry]\nversion = 1\n", sources
                    ).as_workspace()
                )
                .projects()
                .keys()
            )
        except QueryError:
            return
        raise AssertionError("expected a key that is no project setting to fail")

    @function
    async def deptry_detects_issue(self) -> None:
        """A project with an unused dependency fails the check."""
        src = self._deptry_project(
            '[project]\nname = "badpkg"\nversion = "0"\ndependencies = ["requests"]\n',
            {"src/badpkg/__init__.py": "x = 1\n"},
        )
        try:
            await self._deptry_check_all(src)
        except CheckFailedError:
            return
        raise AssertionError("expected deptry to fail for an unused dependency")

    @function
    async def deptry_projects_exclude(self) -> None:
        """`exclude` leaves matching projects out of `projects`."""
        pyproject = '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
        src = (
            core()
            .directory()
            .with_new_file("a/pyproject.toml", pyproject)
            .with_new_file("a/x/__init__.py", "")
            .with_new_file("tests/_packages/b/pyproject.toml", pyproject)
            .with_new_file("tests/_packages/b/x/__init__.py", "")
        )
        projects = await deptry(src.as_workspace(), exclude=["**/tests/_packages/**"]).projects().keys()
        if projects != ["a"]:
            raise AssertionError(f"expected ['a'], got {projects}")

    @function
    async def deptry_subset(self) -> None:
        """A `subset` of the projects checks only those, so a broken-but-unselected tree passes."""
        good = self._deptry_project(
            '[project]\nname = "goodpkg"\nversion = "0"\ndependencies = ["requests"]\n',
            {"goodpkg/__init__.py": "import requests\n"},
        )
        bad = self._deptry_project(
            '[project]\nname = "badpkg"\nversion = "0"\ndependencies = ["requests"]\n',
            {"badpkg/__init__.py": "x = 1\n"},
        )
        src = core().directory().with_directory("good", good).with_directory("bad", bad)
        await self._deptry_check_all(src, subset=["good"])

    @function
    async def deptry_config_opts_in_nonstandard_layout(self) -> None:
        """A `[tool.deptry]` section opts a non-standard-layout project in.

        The project has neither a `src` nor a flat package directory, but
        declares `[tool.deptry]`, so it is checked rather than skipped. Here it
        has an unused dependency and must fail.
        """
        src = self._deptry_project(
            '[project]\nname = "flatmod"\nversion = "0"\ndependencies = ["requests"]\n\n[tool.deptry]\n',
            {"run.py": "x = 1\n"},
        )
        try:
            await self._deptry_check_all(src)
        except CheckFailedError:
            return
        raise AssertionError("expected deptry to check a [tool.deptry]-configured project and fail")

    @function
    async def deptry_skips_project_without_layout_or_config(self) -> None:
        """A project with no `src`/flat layout and no `[tool.deptry]` is left out of `projects`."""
        src = self._deptry_project(
            '[project]\nname = "flatmod"\nversion = "0"\ndependencies = ["requests"]\n',
            {"run.py": "x = 1\n"},
        )
        projects = await deptry(src.as_workspace()).projects().keys()
        if projects:
            raise AssertionError(f"expected no projects, got {projects}")

    # ---- pyrefly module checks ----

    _PYREFLY_FIXTURE = "pyrefly/tests/_packages/typed"

    @check
    @function
    async def all_pyrefly(self) -> None:
        """Run all checks for the `pyrefly` module in parallel."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(_in_span, self.pyrefly_discovers_workspaces)
            tg.start_soon(_in_span, self.pyrefly_clean)
            tg.start_soon(_in_span, self.pyrefly_base_container_at_root)
            tg.start_soon(_in_span, self.pyrefly_fails_on_type_error)
            tg.start_soon(_in_span, self.pyrefly_baseline)
            tg.start_soon(_in_span, self.pyrefly_workspace_settings)
            tg.start_soon(_in_span, self.pyrefly_go_test)

    def _pyrefly_broken_source(self) -> Directory:
        return _src(self._PYREFLY_FIXTURE).with_new_file("src/typed/broken.py", 'count: int = "one"\n')

    @function
    async def pyrefly_discovers_workspaces(self) -> None:
        """`workspaces` holds the uv workspaces that install `pyrefly`, and no other."""
        pyproject = '[project]\nname = "x"\nversion = "0"\n'
        src = (
            core()
            .directory()
            .with_new_file("checked/pyproject.toml", pyproject)
            .with_new_file("checked/uv.lock", 'version = 1\n\n[[package]]\nname = "pyrefly"\nversion = "1.4.1"\n')
            .with_new_file("unchecked/pyproject.toml", pyproject)
            .with_new_file("unchecked/uv.lock", "version = 1\n")
        )
        paths = await pyrefly(src.as_workspace()).workspaces().keys()
        if paths != ["checked"]:
            raise AssertionError(f"expected ['checked'], got {paths}")

    @function
    async def pyrefly_clean(self) -> None:
        """`check` passes in a workspace with no type error."""
        await _run_check(pyrefly(_src(self._PYREFLY_FIXTURE).as_workspace()).workspaces().get(".").check())

    @function
    async def pyrefly_base_container_at_root(self) -> None:
        """A base container whose working directory is `/` still checks only the workspace."""
        base = _base().with_workdir("/")
        workspace = pyrefly(_src(self._PYREFLY_FIXTURE).as_workspace(), base_container=base).workspaces().get(".")
        await _run_check(workspace.check())

    @function
    async def pyrefly_fails_on_type_error(self) -> None:
        """`check` fails on a type error."""
        try:
            await _run_check(pyrefly(self._pyrefly_broken_source().as_workspace()).workspaces().get(".").check())
        except CheckFailedError:
            return
        raise AssertionError("expected pyrefly check to fail on a type error")

    @function
    async def pyrefly_baseline(self) -> None:
        """`update_baseline` records the type errors, and `check` then passes."""
        fixture = _src(self._PYREFLY_FIXTURE)
        # `[tool.pyrefly]` is the fixture's last table.
        config = await fixture.file("pyproject.toml").contents() + 'baseline = "pyrefly-baseline.json"\n'
        broken = self._pyrefly_broken_source().with_new_file("pyproject.toml", config)

        def workspace(source: Directory) -> PyreflyWorkspace:
            return pyrefly(source.as_workspace()).workspaces().get(".")

        recorded = workspace(broken).update_baseline()
        if await recorded.added_paths() != ["pyrefly-baseline.json"]:
            raise AssertionError(f"expected only the baseline to be added, got {await recorded.added_paths()}")
        await _run_check(workspace(broken.with_changes(recorded)).check())

    @function
    async def pyrefly_workspace_settings(self) -> None:
        """A workspace's `[tool.typesafe_daggerverse.pyrefly]` table overrides the module's settings."""
        pyproject = await _src(self._PYREFLY_FIXTURE).file("pyproject.toml").contents()

        def workspace(table: str) -> PyreflyWorkspace:
            source = self._pyrefly_broken_source().with_new_file(
                "pyproject.toml", f"{pyproject}\n[tool.typesafe_daggerverse.pyrefly]\n{table}"
            )
            return pyrefly(source.as_workspace()).workspaces().get(".")

        # The type error fails the check (see `pyrefly_fails_on_type_error`) unless the workspace ignores its kind.
        await _run_check(workspace('args = ["--ignore", "bad-assignment"]\n').check())
        try:
            await workspace("allExtras = false\n").check().pass_()
        except QueryError:
            return
        raise AssertionError("expected a key that is no setting to fail")

    @function
    async def pyrefly_go_test(self) -> None:
        """Run the pyrefly module's Go unit tests (the settings overrides, engine-free)."""
        await _go_test("pyrefly").sync()

    # ---- tach module checks ----

    _TACH_FIXTURE = "tach/tests/_packages/layered"

    @check
    @function
    async def all_tach(self) -> None:
        """Run all checks for the `tach` module in parallel."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(_in_span, self.tach_discovers_projects)
            tg.start_soon(_in_span, self.tach_clean)
            tg.start_soon(_in_span, self.tach_fails_on_layer_violation)
            tg.start_soon(_in_span, self.tach_version_from_lock_group)
            tg.start_soon(_in_span, self.tach_project_settings)
            tg.start_soon(_in_span, self.tach_lock_parsing)

    def _tach_project(self, source: Directory, **kwargs: Any) -> TachProject:
        return tach(source.as_workspace(), **kwargs).projects().get(".")

    def _tach_broken_source(self) -> Directory:
        """The fixture with `low` importing `high`, a layer above it."""
        return _src(self._TACH_FIXTURE).with_new_file(
            "src/layered/low.py", "from layered.high import doubled\n\nvalue = 1\n"
        )

    @function
    async def tach_discovers_projects(self) -> None:
        """`projects` holds the projects whose root holds a `tach.toml`, other than generated ones."""
        pyproject_ = '[project]\nname = "x"\nversion = "0"\n'
        generated = pyproject_ + "\n[tool.dagger]\ngenerated = true\n"
        src = (
            core()
            .directory()
            .with_new_file("checked/pyproject.toml", pyproject_)
            .with_new_file("checked/tach.toml", 'source_roots = ["src"]\n')
            .with_new_file("unchecked/pyproject.toml", pyproject_)
            .with_new_file("generated/pyproject.toml", generated)
            .with_new_file("generated/tach.toml", 'source_roots = ["src"]\n')
        )
        paths = await tach(src.as_workspace()).projects().keys()
        if paths != ["checked"]:
            raise AssertionError(f"expected ['checked'], got {paths}")

    @function
    async def tach_clean(self) -> None:
        """`check` passes in a project whose imports keep to its layers."""
        await _run_check(self._tach_project(_src(self._TACH_FIXTURE)).check())

    @function
    async def tach_fails_on_layer_violation(self) -> None:
        """`check` fails on an import from a higher layer, and its error carries tach's report."""
        try:
            await _run_check(self._tach_project(self._tach_broken_source()).check())
        except CheckFailedError as exc:
            if "Layer 'low'" not in str(exc):
                raise AssertionError(f"expected tach's report in the error, got: {exc}") from exc
            return
        raise AssertionError("expected tach check to fail on a layer violation")

    @function
    async def tach_version_from_lock_group(self) -> None:
        """`version` is the tach the uv.lock locks in `group` of its root project, and fails for a group without it."""
        fixture = _src(self._TACH_FIXTURE)
        if (version := await self._tach_project(fixture).version()) != "0.35.3":
            raise AssertionError(f"expected the fixture's locked 0.35.3, got {version}")
        try:
            await self._tach_project(fixture, group="lint").version()
        except QueryError as exc:
            if "uv add --group lint tach" not in str(exc):
                raise AssertionError(f"expected the error to say how to lock tach, got: {exc}") from exc
            return
        raise AssertionError("expected a group without tach to fail")

    @function
    async def tach_project_settings(self) -> None:
        """A project's `[tool.typesafe_daggerverse.tach]` table overrides only the module settings it sets."""
        pyproject_ = await _src(self._TACH_FIXTURE).file("pyproject.toml").contents()

        def project(tables: str, group: str) -> TachProject:
            source = _src(self._TACH_FIXTURE).with_new_file("pyproject.toml", f"{pyproject_}\n{tables}")
            return self._tach_project(source, group=group)

        # The module's `lint` group has no tach (see `tach_version_from_lock_group`); the project's `dev` does.
        if (
            version := await project('[tool.typesafe_daggerverse.tach]\ngroup = "dev"\n', "lint").version()
        ) != "0.35.3":
            raise AssertionError(f"expected the project's group to win, got {version}")
        # Another module's table keeps the module's group.
        if (
            version := await project('[tool.typesafe_daggerverse.deptry]\nargs = ["-v"]\n', "dev").version()
        ) != "0.35.3":
            raise AssertionError(f"expected the module's group to stay, got {version}")
        try:
            await project('[tool.typesafe_daggerverse.tach]\ngroups = ["dev"]\n', "dev").version()
        except QueryError as exc:
            if "[tool.typesafe_daggerverse.tach]" not in str(exc):
                raise AssertionError(f"expected the error to name the table, got: {exc}") from exc
            return
        raise AssertionError("expected a key that is no setting to fail")

    @function
    async def tach_lock_parsing(self) -> None:
        """`version` reads the root project's group only, and a group's own version when the lock holds several tachs."""
        lock = (
            "version = 1\n"
            '\n[[package]]\nname = "root"\nversion = "0"\nsource = { virtual = "." }\n'
            '[package.dev-dependencies]\ndev = [{ name = "ruff" }]\ntach = [{ name = "tach" }]\n'
            '\n[[package]]\nname = "member"\nversion = "0"\nsource = { editable = "member" }\n'
            '[package.dev-dependencies]\ndev = [{ name = "tach" }]\n'
            '\n[[package]]\nname = "ruff"\nversion = "0.15.0"\n'
            '\n[[package]]\nname = "tach"\nversion = "0.33.4"\n'
        )
        several = (
            "version = 1\n"
            '\n[[package]]\nname = "root"\nversion = "0"\nsource = { virtual = "." }\n'
            '[package.dev-dependencies]\ndev = [{ name = "tach", version = "0.33.4" }]\n'
            '\n[[package]]\nname = "tach"\nversion = "0.33.4"\n'
            '\n[[package]]\nname = "tach"\nversion = "0.30.0"\n'
        )

        def project(uv_lock: str, group: str) -> TachProject:
            source = (
                core()
                .directory()
                .with_new_file("pyproject.toml", '[project]\nname = "root"\nversion = "0"\n')
                .with_new_file("tach.toml", 'source_roots = ["src"]\n')
                .with_new_file("uv.lock", uv_lock)
            )
            return self._tach_project(source, group=group)

        self._assert_equal(await project(lock, "tach").version(), "0.33.4")
        self._assert_equal(await project(several, "dev").version(), "0.33.4")
        # A member's group doesn't count: only the root project's.
        try:
            await project(lock, "dev").version()
        except QueryError as exc:
            if "uv add --group dev tach" not in str(exc):
                raise AssertionError(f"expected the error to say how to lock tach, got: {exc}") from exc
            return
        raise AssertionError("expected the root project's dev group, which has no tach, to fail")

    # ---- ty module checks ----

    _TY_FIXTURE = "ty/tests/_packages/typed"
    # The same project, locking a ty older than the module supports.
    _TY_OLD_FIXTURE = "ty/tests/_packages/old-ty"

    @check
    @function
    async def all_ty(self) -> None:
        """Run all checks for the `ty` module in parallel."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(_in_span, self.ty_discovers_workspaces)
            tg.start_soon(_in_span, self.ty_clean)
            tg.start_soon(_in_span, self.ty_base_container_at_root)
            tg.start_soon(_in_span, self.ty_fails_on_type_error)
            tg.start_soon(_in_span, self.ty_fixes)
            tg.start_soon(_in_span, self.ty_fails_on_invalid_config)
            tg.start_soon(_in_span, self.ty_baseline)
            tg.start_soon(_in_span, self.ty_rejects_old_ty)
            tg.start_soon(_in_span, self.ty_workspace_settings)
            tg.start_soon(_in_span, self.ty_go_test)

    def _ty_workspace(self, source: Directory, **kwargs: Any) -> TyWorkspace:
        return ty(source.as_workspace(), **kwargs).workspaces().get(".")

    def _ty_broken_source(self) -> Directory:
        return _src(self._TY_FIXTURE).with_new_file("src/typed/broken.py", 'count: int = "one"\n')

    async def _ty_with_config(self, table: str) -> Directory:
        """The fixture with `table` appended to its `pyproject.toml`."""
        pyproject = await _src(self._TY_FIXTURE).file("pyproject.toml").contents()
        return _src(self._TY_FIXTURE).with_new_file("pyproject.toml", f"{pyproject}\n{table}")

    async def _ty_fails(self, workspace: TyWorkspace, message: str) -> None:
        try:
            await workspace.check().changeset().sync()
        except QueryError:
            return
        raise AssertionError(message)

    @function
    async def ty_discovers_workspaces(self) -> None:
        """`workspaces` holds the uv workspaces that install `ty`, and no other."""
        pyproject = '[project]\nname = "x"\nversion = "0"\n'
        src = (
            core()
            .directory()
            .with_new_file("checked/pyproject.toml", pyproject)
            .with_new_file("checked/uv.lock", 'version = 1\n\n[[package]]\nname = "ty"\nversion = "1.0.0"\n')
            .with_new_file("unchecked/pyproject.toml", pyproject)
            .with_new_file("unchecked/uv.lock", "version = 1\n")
        )
        paths = await ty(src.as_workspace()).workspaces().keys()
        if paths != ["checked"]:
            raise AssertionError(f"expected ['checked'], got {paths}")

    @function
    async def ty_clean(self) -> None:
        """`check` changes nothing in a workspace with no type error."""
        if not await self._ty_workspace(_src(self._TY_FIXTURE)).check().changeset().is_empty():
            raise AssertionError("expected check to change nothing in a clean workspace")

    @function
    async def ty_base_container_at_root(self) -> None:
        """A base container whose working directory is `/` still checks only the workspace."""
        workspace = self._ty_workspace(_src(self._TY_FIXTURE), base_container=_base().with_workdir("/"))
        if not await workspace.check().changeset().is_empty():
            raise AssertionError("expected check to change nothing in a clean workspace")

    @function
    async def ty_fails_on_type_error(self) -> None:
        """`check` fails on a type error ty can't fix."""
        await self._ty_fails(self._ty_workspace(self._ty_broken_source()), "expected check to fail on a type error")

    @function
    async def ty_fixes(self) -> None:
        """`check` returns the fixes ty makes, here an unused suppression comment removed."""
        source = _src(self._TY_FIXTURE).with_new_file(
            "src/typed/suppressed.py", "value: int = 1  # ty: ignore[invalid-assignment]\n"
        )
        fixed = self._ty_workspace(source).check().changeset()
        if (paths := await fixed.modified_paths()) != ["src/typed/suppressed.py"]:
            raise AssertionError(f"expected only the suppressed file to change, got {paths}")
        if (after := await fixed.layer().file("src/typed/suppressed.py").contents()) != "value: int = 1\n":
            raise AssertionError(f"expected the unused suppression removed, got {after!r}")

    @function
    async def ty_fails_on_invalid_config(self) -> None:
        """`check` fails when ty can't run, such as on an invalid configuration."""
        source = await self._ty_with_config("[tool.ty.rules]\nno-such-rule = 1\n")
        await self._ty_fails(self._ty_workspace(source), "expected check to fail on an invalid configuration")

    @function
    async def ty_baseline(self) -> None:
        """`update_baseline` records the type errors, and `check` then passes."""
        fixture = _src(self._TY_FIXTURE)
        # `[tool.ty.src]` is the fixture's last table, so `baseline` goes in a `[tool.ty]` of its own.
        pyproject = await fixture.file("pyproject.toml").contents()
        broken = self._ty_broken_source().with_new_file(
            "pyproject.toml", f'{pyproject}\n[tool.ty]\nbaseline = "ty-baseline.json"\n'
        )
        recorded = self._ty_workspace(broken).update_baseline()
        if (added := await recorded.added_paths()) != ["ty-baseline.json"]:
            raise AssertionError(f"expected only the baseline to be added, got {added}")
        if not await self._ty_workspace(broken.with_changes(recorded)).check().changeset().is_empty():
            raise AssertionError("expected check to pass with the errors in the baseline")

    @function
    async def ty_rejects_old_ty(self) -> None:
        """`check` fails on a workspace that locks a ty older than 1.0.0, naming the version."""
        try:
            await self._ty_workspace(_src(self._TY_OLD_FIXTURE)).check().changeset().sync()
        except QueryError as exc:
            if "0.0.113" not in str(exc):
                raise AssertionError(f"expected the error to name the locked version, got: {exc}") from exc
            return
        raise AssertionError("expected check to fail on ty 0.0.113")

    @function
    async def ty_workspace_settings(self) -> None:
        """A workspace's `[tool.typesafe_daggerverse.ty]` table overrides the module's settings."""
        pyproject = await _src(self._TY_FIXTURE).file("pyproject.toml").contents()

        def workspace(table: str) -> TyWorkspace:
            source = self._ty_broken_source().with_new_file(
                "pyproject.toml", f"{pyproject}\n[tool.typesafe_daggerverse.ty]\n{table}"
            )
            return self._ty_workspace(source)

        # The type error fails the check (see `ty_fails_on_type_error`) unless the workspace ignores its rule.
        if not await workspace('args = ["--ignore", "invalid-assignment"]\n').check().changeset().is_empty():
            raise AssertionError("expected check to pass with the rule ignored")
        await self._ty_fails(workspace("allExtras = false\n"), "expected a key that is no setting to fail")

    @function
    async def ty_go_test(self) -> None:
        """Run the ty module's Go unit tests (the settings overrides and version gate, engine-free)."""
        await _go_test("ty").sync()

    @function
    async def zensical_site_settings(self) -> None:
        """A site's `[tool.typesafe_daggerverse.zensical]` table overrides the module's settings."""
        src = _src("deptry")
        pyproject = await src.file("pyproject.toml").contents()
        # The broken link fails the strict build (see `zensical_strict_fails_on_broken_link`).
        src = src.with_new_file("docs/index.md", "[broken](missing.md)\n").with_new_file(
            "pyproject.toml", f"{pyproject}\n[tool.typesafe_daggerverse.zensical]\nstrict = false\n"
        )
        await _run_check(zensical(src.as_workspace()).projects().get(".").check())
