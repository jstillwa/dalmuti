"""Gate for rt.logs-as-streams.

Verify method: every emitted log line is JSON on stdout.

# oft: test -> req~rt.logs-as-streams~1
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout

from dalmuti4 import telemetry
from dalmuti4.contracts import AppConfig


def test_every_log_line_is_json_on_stdout() -> None:
    """req~rt.logs-as-streams~1: the process writes structured JSON to stdout
    and never to a file or stderr, so the platform can collect it."""
    config = AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )
    telemetry.configure_logging(config)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        telemetry.log_event("gate.probe", {"game_id": "G1", "n": 1})
        telemetry.log_event("gate.second", {"game_id": "G2"})

    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    assert lines, "log_event must write to stdout"
    for line in lines:
        payload = json.loads(line)          # raises if any line is not JSON
        assert "event" in payload, f"a log line must name its event: {payload}"


def test_the_composition_root_log_writer_emits_json(capsys) -> None:
    """`app._log` is a second stdout emitter the gate never touched, so the
    "rt.logs-as-streams - every log line is JSON on stdout" scenario was
    proven for one writer only."""
    from dalmuti4 import app

    app._log("boot.started", {"port": 8000, "platforms": ["slack"]})
    line = capsys.readouterr().out.strip()
    assert line, "app._log wrote nothing to stdout"
    parsed = json.loads(line)
    assert parsed["event"] == "boot.started"
    assert parsed["port"] == 8000
    assert parsed["platforms"] == ["slack"]


def test_every_stdout_writer_in_src_goes_through_a_json_encoder() -> None:
    """A bare `print(...)` of a non-JSON string would satisfy neither the
    requirement nor a downstream log shipper."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "dalmuti4"
    offenders = []
    for mod in sorted(src.rglob("*.py")):
        for number, text in enumerate(
                mod.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = text.strip()
            if not stripped.startswith("print("):
                continue
            if "json.dumps" in stripped:
                continue
            offenders.append(f"{mod.relative_to(src)}:{number}: {stripped}")
    assert offenders == [], (
        "stdout writer(s) that do not emit JSON: " + "; ".join(offenders))
