"""Materialize an isolated, from-scratch checkout for gates that need to
prove behavior against committed artifacts alone -- not the developer's
working tree, and never the developer's `.venv`.

Shared by the ops.deployment gate (which boots the clone) and the
rt.dependencies gate (which cold-imports from it): both need a clean clone
installed from `uv.lock` with no additional step.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def materialize_clean_clone(repo: Path, dest: Path) -> Path:
    """Archive `repo`'s HEAD into `dest` and `uv sync --frozen` it there.

    Returns `dest`. Operates entirely under `dest`; never touches `repo`
    itself, so a caller can assert against a truly clean install without
    perturbing the developer's own environment.
    """
    dest.mkdir(exist_ok=True)
    archive = dest.parent / f"{dest.name}.tar"
    subprocess.run(["git", "archive", "-o", str(archive), "HEAD"], cwd=repo, check=True)
    subprocess.run(["tar", "-xf", str(archive), "-C", str(dest)], check=True)
    subprocess.run(["uv", "sync", "--frozen"], cwd=dest, check=True)
    return dest
