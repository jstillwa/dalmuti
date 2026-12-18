"""Gate for rt.dependencies.

Verify method: clean-environment install.

# oft: test -> req~rt.dependencies~1
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


def test_clean_environment_install_and_cold_import(tmp_path) -> None:
    """A clean environment installs from the lock file and imports the
    package with no additional step.
    """
    if shutil.which("uv") is None:
        pytest.skip("uv not available on this runner")

    import support.clean_clone as cc

    repo = Path(__file__).resolve().parent.parent
    clone = cc.materialize_clean_clone(repo, tmp_path / "clone").resolve()

    # cold-import in a fresh interpreter, from an empty directory with
    # PYTHONPATH stripped, so nothing but the clone's own install can
    # satisfy the import. Import `dalmuti4.app` -- the `[project.scripts]`
    # entrypoint target -- rather than the bare (near-empty) top-level
    # package, so the locked runtime dependency (psycopg, pulled in via
    # `.store`) is actually exercised, not just the package namespace.
    venv_py = clone / ".venv" / "bin" / "python"
    empty_cwd = tmp_path / "empty"
    empty_cwd.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [str(venv_py), "-c", "import dalmuti4.app; print(dalmuti4.app.__file__)"],
        cwd=empty_cwd, env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0 and not result.stderr, result.stderr
    imported_from = Path(result.stdout.strip()).resolve()
    assert imported_from.is_relative_to(clone), (
        f"cold import did not resolve inside the clean clone: {imported_from}")
    assert not imported_from.is_relative_to(repo.resolve()), (
        f"cold import resolved to the repo checkout, not the clean clone: {imported_from}")
