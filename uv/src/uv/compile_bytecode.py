"""Compiles the environment's missing or outdated `.pyc` files, leaving the others untouched.

Runs in the build container, as `python -c`, on the project's own Python: it can use
nothing but the standard library, and no syntax newer than the oldest Python supported.
"""

import sys
import sysconfig
from compileall import compile_file
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from importlib.util import MAGIC_NUMBER, cache_from_source, source_hash
from pathlib import Path
from py_compile import PycInvalidationMode

# The header of an unchecked hash-based `.pyc` (PEP 552), which the source's hash completes.
_HEADER = MAGIC_NUMBER + b"\1\0\0\0"


def _outdated(source: Path) -> bool:
    try:
        with open(cache_from_source(str(source)), "rb") as pyc:
            return pyc.read(16) != _HEADER + source_hash(source.read_bytes())
    except OSError:
        return True


if __name__ == "__main__":
    site_packages = {sysconfig.get_path("purelib"), sysconfig.get_path("platlib")}
    sources = {path for root in site_packages for path in Path(root).rglob("*.py") if path.is_file()}
    outdated = sorted(str(source) for source in sources if _outdated(source))
    if outdated:
        # Like uv, skip the files that don't compile (e.g. templates or Python 2 code) or can't be written.
        compile_quietly = partial(
            compile_file, force=True, quiet=2, invalidation_mode=PycInvalidationMode.UNCHECKED_HASH
        )
        with ProcessPoolExecutor() as pool:
            for _ in pool.map(compile_quietly, outdated, chunksize=16):
                pass
    sys.stdout.write(f"Compiled {len(outdated)} of {len(sources)} files\n")
