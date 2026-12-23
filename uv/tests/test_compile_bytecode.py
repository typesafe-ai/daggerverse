import subprocess
import venv
from pathlib import Path

import pytest
from uv.bytecode import _COMPILE_SCRIPT


class TestCompileBytecode:
    @pytest.fixture
    def site_packages(self, tmp_path: Path) -> Path:
        venv.create(tmp_path, symlinks=True)
        (site_packages,) = tmp_path.glob("lib/python*/site-packages")
        for name in ("one", "two"):
            (site_packages / f"{name}.py").write_text(f"NAME = {name!r}\n")
        return site_packages

    def _compile(self, site_packages: Path) -> str:
        python = site_packages.parents[2] / "bin" / "python"
        argv = [python, "-B", "-W", "ignore", "-c", _COMPILE_SCRIPT.read_text()]
        return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()

    def _written(self, site_packages: Path) -> dict[str, int]:
        return {pyc.name.split(".")[0]: pyc.stat().st_mtime_ns for pyc in site_packages.rglob("*.pyc")}

    def test_leaves_compiled_files_untouched(self, site_packages: Path):
        assert self._compile(site_packages) == "Compiled 2 of 2 files"
        before = self._written(site_packages)
        (site_packages / "three.py").touch()
        assert self._compile(site_packages) == "Compiled 1 of 3 files"
        after = self._written(site_packages)
        assert after.pop("three")
        assert after == before

    def test_recompiles_changed_sources(self, site_packages: Path):
        self._compile(site_packages)
        before = self._written(site_packages)
        (site_packages / "one.py").write_text("NAME = 'changed'\n")
        assert self._compile(site_packages) == "Compiled 1 of 2 files"
        after = self._written(site_packages)
        assert after["one"] != before["one"]
        assert after["two"] == before["two"]

    def test_replaces_timestamp_bytecode(self, site_packages: Path):
        python = site_packages.parents[2] / "bin" / "python"
        timestamp = ["-m", "compileall", "-q", "--invalidation-mode", "timestamp", site_packages]
        subprocess.run([python, *timestamp], check=True)
        assert self._compile(site_packages) == "Compiled 2 of 2 files"
        # PEP 552 flags: 1 is an unchecked hash-based `.pyc`.
        assert {pyc.read_bytes()[4] for pyc in site_packages.rglob("*.pyc")} == {1}

    def test_skips_files_it_cannot_write(self, site_packages: Path):
        (site_packages / "package").mkdir()
        (site_packages / "package" / "__init__.py").touch()
        (site_packages / "package" / "__pycache__").touch()  # not a directory: fails for root too
        assert self._compile(site_packages) == "Compiled 3 of 3 files"
        assert set(self._written(site_packages)) == {"one", "two"}

    def test_skips_files_that_do_not_compile(self, site_packages: Path):
        (site_packages / "python2.py").write_text("print 'hello'\n")
        assert self._compile(site_packages) == "Compiled 3 of 3 files"
        assert set(self._written(site_packages)) == {"one", "two"}
