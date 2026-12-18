"""Structured logging, audit events, and counters.

# oft: impl -> req~ops.observability~1
# oft: impl -> req~sec.errors-logging~1
# oft: impl -> req~rt.logs-as-streams~1
"""

from __future__ import annotations

import json
import sys
import threading
from dataclasses import dataclass

from .contracts import AppConfig, AuditEvent

REDACTED = "[redacted]"
"""Replacement for any value that could carry hand contents or a secret."""

_SECRET_KEYS = frozenset({
    "signing_secret", "slack_signing_secret", "bot_token", "slack_bot_token",
    "mattermost_token", "token", "secret", "password", "authorization",
})
_HIDDEN_KEYS = frozenset({"hands", "hand", "pile", "deck", "cards"})

_COUNTER_NAMES = ("games_created", "plays_accepted", "plays_rejected",
                  "platform_api_failures", "auto_actions_taken",
                  "games_awaiting_reminder", "datastore_failures",
                  "auth_failures")

_lock = threading.Lock()
_counts: dict[str, int] = {name: 0 for name in _COUNTER_NAMES}


@dataclass(frozen=True)
class Counters:
    """The counters req~ops.observability~1 requires, exposed on health."""

    games_created: int
    plays_accepted: int
    plays_rejected: int
    platform_api_failures: int
    auto_actions_taken: int
    """Actions the scheduler took ON A PLAYER'S BEHALF: `auto_pass`, the
    `decline_revolution` an unanswered declaration window resolves, and the
    `TAXATION_DEFAULT` that settles an unanswered choice window on the digest
    default (D-023) — it picks the exchange for every seat that never chose.

    Two scheduler outcomes are deliberately EXCLUDED, both for the reason
    `AutoAction`'s own docstring already argues. EXPIRE_LOBBY is not an action
    taken for a player at all — it is the lobby's own documented lifecycle
    transition (`lobby.host_inactive`'s OPEN branch, D-003's 7-day threshold),
    and it takes no discretionary act. ESCALATE_TO_HOST likewise decides
    nothing for anyone: it unsets `host_seat` so that a human may act, which is
    the opposite of acting in their place.

    So this is not "how often the scheduler intervened" — it is "how often a
    move was made for someone who did not make it", which is the number worth
    alerting on. If it is ever redefined as the broader interventions count,
    ESCALATE_TO_HOST belongs in it and EXPIRE_LOBBY still does not."""
    games_awaiting_reminder: int
    """Games the LAST tick owed a reminder — not games that are stalled.

    It was called `stalled_games`, which it structurally could not be. The
    value comes from `scan_due`'s `send_reminder` flag, and `scan_due` sets
    that only when `classify_due_action` returned NONE — which is to say only
    while the stall threshold has NOT passed. A genuinely stalled game is
    excluded from this number BY CONSTRUCTION, so the gauge could never once
    have shown the thing its name promised, and an operator alerting on it was
    alerting on healthy pacing.

    Read as a gauge with a ONE-TICK lifetime: `observe_games_awaiting_reminder`
    overwrites it every tick, so it describes the most recent scan and not a
    running total. The stall itself is visible through `auto_actions_taken`
    (the scheduler acting for a player is what a stall produces) and through
    the `AUTO_PASS`/`ESCALATE_TO_HOST` audit rows."""
    datastore_failures: int
    """Commits and creates lost to a datastore fault the user saw as "a
    temporary problem". The player is told; without this the OPERATOR was not —
    that branch of `commands.route` emitted no audit, no log and no counter,
    alone among its siblings. Counted rather than audited because
    `repo.write_audit` targets the datastore that just failed."""
    auth_failures: int
    """Requests refused at `verify` — any authentication failure, whatever the
    cause. Does NOT count authorization denials, which are audited instead as
    `command.denied` events."""


def configure_logging(config: AppConfig) -> None:
    """Install the structured stdout logger.

    Postcondition: every emitted line is a single JSON object written to
    stdout unbuffered; no file handling or rotation happens in process
    (req~rt.logs-as-streams~1).
    """
    _ = config  # log_event writes JSON to stdout directly; nothing stateful to install
    log_event("logging.configured", {"platforms": list(config.enabled_platforms)})


def log_event(event: str, fields: dict[str, object]) -> None:
    """Emit one structured log line.

    Postcondition: `fields` passes through `scrub` first, so a caller cannot
    leak a hand by logging state (delegated to req~sec.errors-logging~1).
    """
    line = {"event": event, **scrub(fields)}
    print(json.dumps(line, default=str), file=sys.stdout, flush=True)


def _scrub_value(value: object) -> object:
    """Recurse through nested dicts and lists/tuples, scrubbing as we go."""
    if isinstance(value, dict):
        return scrub(value)
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item) for item in value]
    return value


def scrub(fields: dict[str, object]) -> dict[str, object]:
    """Replace secret and hidden-card values with REDACTED.

    Postcondition: applies to exception payloads on the same terms as normal
    records — an unhandled traceback is not an exemption.
    Postcondition: total; recurses through nested dicts and lists/tuples at
    any depth, redacting any secret- or hidden-card key wherever it appears
    (including inside a list of dicts), and passes primitive scalars through
    unchanged.
    """
    out: dict[str, object] = {}
    for key, value in fields.items():
        if str(key).lower() in _SECRET_KEYS or str(key).lower() in _HIDDEN_KEYS:
            out[key] = REDACTED
        else:
            out[key] = _scrub_value(value)
    return out


def audit(event: AuditEvent) -> None:
    """Emit a security or integrity audit event.

    Postcondition: emitted for every authentication failure, authorization
    denial, and rejected play, carrying game id, actor id and outcome — and
    never hand contents, signing secrets or bot tokens.
    """
    log_event(f"audit.{event.event}", {
        "game_id": event.game_id, "actor_id": event.actor_id,
        "outcome": event.outcome, **event.detail,
    })


def increment(counter_name: str, amount: int = 1) -> None:
    """Advance a named counter (thread-safe)."""
    with _lock:
        _counts[counter_name] = _counts.get(counter_name, 0) + amount


def snapshot() -> Counters:
    """Current counter values, for the health endpoint."""
    with _lock:
        return Counters(**{name: _counts.get(name, 0) for name in _COUNTER_NAMES})


def observe_games_awaiting_reminder(count: int) -> None:
    """Record how many games the current tick owes a reminder.

    Postcondition: a game going quiet is visible as a metric rather than only
    as an unread channel message (req~ops.observability~1).
    Postcondition: SET, not incremented — this is a gauge describing the most
    recent scan, so each tick replaces the previous tick's value.

    Named for what it measures. As `observe_stalled_games` it claimed to count
    stalls, which it cannot: see `Counters.games_awaiting_reminder`.
    """
    with _lock:
        _counts["games_awaiting_reminder"] = count


def reset() -> None:
    """Zero every counter. Test support only."""
    with _lock:
        for name in _COUNTER_NAMES:
            _counts[name] = 0
