"""Migration entrypoint: `python -m dalmuti4.migrate`, run as a release step.

# oft: impl -> req~data.migration~1

Wired rather than stubbed, because Railway's pre-deploy hook calls it on every
deploy: with no migrations present it reports so and exits 0, and once
migrations exist it applies them before the new process serves traffic.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .app import ConfigError, load_config
from .store import apply_migrations, schema_version

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def main(argv: list[str] | None = None) -> int:
    """Apply pending migrations, or report that there are none.

    Postcondition: exits non-zero on any failure so the release aborts before
    the new process serves traffic; the schema is left at a known version.
    """
    _ = argv
    try:
        config = load_config()
    except ConfigError as exc:
        print(json.dumps({"event": "migrate.config_error", "error": str(exc)}),
              flush=True)
        return 2
    if not MIGRATIONS_DIR.is_dir() or not any(MIGRATIONS_DIR.glob("*.sql")):
        print(json.dumps({"event": "migrate.none_present",
                          "dir": str(MIGRATIONS_DIR)}), flush=True)
        return 0
    try:
        applied = apply_migrations(config, MIGRATIONS_DIR)
        print(json.dumps({"event": "migrate.applied", "count": applied,
                          "schema_version": schema_version(config)}), flush=True)
    except Exception as exc:
        print(json.dumps({"event": "migrate.failed",
                          "error": f"{type(exc).__name__}: {exc}"}), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
