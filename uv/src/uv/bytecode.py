"""Bytecode compilation settings, shared by `builder` and `pip_venv`."""

import posixpath
from collections.abc import Awaitable, Callable
from pathlib import Path

from dagger.telemetry import get_tracer
from dagger_clients.core import Container

_COMPILE_SCRIPT = Path(__file__).with_name("compile_bytecode.py")


def with_compiled_bytecode(ctr: Container) -> Container:
    """`ctr`, set to compile what uv installs to unchecked hash-based `.pyc` files (`compile_bytecode`)."""
    return ctr.with_env_variable("UV_COMPILE_BYTECODE", "1").with_env_variable(
        "PYC_INVALIDATION_MODE", "UNCHECKED_HASH"
    )


async def sync_compiling_once(ctr: Container, sync: Callable[[Container], Awaitable[Container]]) -> Container:
    """`ctr` after `sync`, a `uv sync`, with each installed file compiled only once if `ctr` compiles bytecode.

    With hash-based `.pyc` files, every `uv sync` recompiles the whole environment
    (`uv pip install` doesn't), so its layer holds the bytecode of the layers below again.
    Compile in a step of our own instead, which writes only what is missing or outdated.
    """
    enabled, mode = await ctr.env_variable("UV_COMPILE_BYTECODE"), await ctr.env_variable("PYC_INVALIDATION_MODE")
    if enabled != "1" or mode != "UNCHECKED_HASH":
        return await sync(ctr)
    # Unset rather than overridden: uv rejects `--no-compile-bytecode` next to the variable.
    synced = await sync(ctr.without_env_variable("UV_COMPILE_BYTECODE"))
    environment = posixpath.join(await ctr.workdir(), await ctr.env_variable("UV_PROJECT_ENVIRONMENT") or ".venv")
    # `-B`: don't write timestamp-based `.pyc` files for the script's own imports.
    python = [posixpath.join(environment, "bin", "python"), "-B", "-W", "ignore"]
    with get_tracer().start_as_current_span("compile bytecode"):
        compiled = await synced.with_exec([*python, "-c", _COMPILE_SCRIPT.read_text(encoding="utf-8")]).sync()
    return compiled.with_env_variable("UV_COMPILE_BYTECODE", enabled)
