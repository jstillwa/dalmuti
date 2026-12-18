"""Gate for ops.reliability-backups.

Verify method: the documented restore procedure exists and is reviewed.

# oft: test -> req~ops.reliability-backups~1
"""

from __future__ import annotations

from pathlib import Path

RUNBOOK = (Path(__file__).resolve().parent.parent
           / "docs" / "ops" / "restore-runbook.md")


def test_restore_procedure_is_documented_and_reviewed() -> None:
    """req~ops.reliability-backups~1: the restore steps are documented and
    reviewed, naming the RPO/RTO targets the requirement states."""
    assert RUNBOOK.is_file(), f"no restore runbook at {RUNBOOK}"
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "RPO" in text and "24 hour" in text.replace("24 hours", "24 hour")
    assert "RTO" in text
    assert "Reviewed:" in text, "the runbook must carry a review date"
    assert "DATABASE_URL" in text, "the steps must name how the service is repointed"
