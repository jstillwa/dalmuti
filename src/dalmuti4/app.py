"""Composition root: the one place configuration becomes constructed objects.

# oft: impl -> req~rt.build-release-run~1
# oft: impl -> req~rt.config~1
# oft: impl -> req~rt.disposability~1
# oft: impl -> req~rt.dependencies~1
# oft: impl -> req~ops.deployment~1
# oft: impl -> req~ops.cost~1
# oft: impl -> req~ops.reliability-backups~1
# oft: impl -> req~q.maintainability~1

Shape: composition-root. Config loading, construction, the health surface and
signal handling all live here, so the process boots and answers its gate
independently of game logic. Every dependency this module constructs is fully
implemented; nothing in this package raises NotImplementedError.

The HTTP server here is `http.server` from the standard library, chosen so the
release artifact boots with no third-party runtime dependency and the boot gate
tests the real composition rather than a mock (D-006).
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FrameType
from typing import Callable

from .adapters.mattermost import MattermostAdapter, MattermostCredentials
from .adapters.slack import SlackAdapter, SlackCredentials, slack_own_team
from . import http_api
from .contracts import AppConfig, InboundRequest
from .http_api import HEALTH_PATH, MAX_BODY_BYTES
from .pacing import Scheduler
from .slack_oauth import SlackInstallations, handle_get as _slack_install_get
from .slack_oauth import parse_query as _parse_query
from .store import Repository, apply_migrations

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
"""Committed SQL migrations, applied as an explicit release step in build_app."""

DRAIN_TIMEOUT_SECONDS = 10.0
"""How long in-flight requests get after the listener stops accepting
(req~rt.disposability~1). Railway's grace period is longer, leaving headroom
for the force-exit path to log."""

REQUEST_READ_TIMEOUT_SECONDS = 30.0
"""Per-connection read deadline, enforced before any request parsing.

The body read runs BEFORE auth, rate limiting, or routing, so an
unauthenticated client that declares a Content-Length and then withholds the
bytes would otherwise pin one handler thread per connection for the process
lifetime. The deadline sits well above a legitimate platform POST (Slack
retries after 3s) and above DRAIN_TIMEOUT_SECONDS, so a wedged handler still
outlives the drain window and exits through the overrun path rather than
shortening clause (b) for slow-but-alive requests."""

REQUEST_TOTAL_DEADLINE_SECONDS = 60.0
"""Absolute budget for one request's connection, read through response.

The per-read timeout bounds a STALLED peer (no bytes at all); it cannot bound
a SLOW-TRICKLING one, because a socket timeout applies per recv — a byte
every few seconds keeps every individual read inside the deadline while the
handler thread (and its admission slot) is held indefinitely. The watchdog
enforcing this budget closes the connection outright at the deadline, so any
read still dribbling — request line, headers, or a Content-Length body — has
its socket yanked from under it and the handler exits through its fault
path, releasing the slot. One budget spans the whole connection: the server
speaks HTTP/1.0 (one request per connection), so no idle keep-alive peer can
outlive it. Well above REQUEST_READ_TIMEOUT_SECONDS (an honest POST reads in
milliseconds) and above DRAIN_TIMEOUT_SECONDS, so the drain window's overrun
accounting is unchanged."""

MAX_CONCURRENT_HANDLERS = 64
"""Concurrent in-flight handler threads admitted before shedding.

Admission is bounded before any work an unauthenticated client can reach —
one connection per handler thread means N slow bodies pin N threads. A
cap is generous for a Slack/Mattermost bot's honest traffic (handlers are
short-lived: ack-then-deliver, with outbound calls already adapter-bounded).
A trusted front proxy's limits do NOT substitute for this bound: the bot
bounds its own admission, the same way it bounds its own per-workspace
rate limit (req~q.performance~1)."""

_REQUIRED_ENV = ("DATABASE_URL",)
"""Variables with no safe default. A missing one refuses startup by name."""


class ConfigError(RuntimeError):
    """Raised when configuration is absent, unparseable, or unusable.

    Recognized-but-broken counts as unusable: a well-formed URL whose driver is
    not installed refuses startup rather than falling back silently
    (req~rt.config~1's canned-config obstacle).
    """


def _require_int(name: str, default: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        if default is None:
            raise ConfigError(f"{name} is required and was not set")
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _require_port(name: str, default: int) -> int:
    value = _require_int(name, default)
    if not 1 <= value <= 65535:
        raise ConfigError(f"{name} must be between 1 and 65535, got {value}")
    return value


def _require_positive_int(name: str, default: int) -> int:
    """`_require_int` with a lower bound of 1, for the operational intervals.

    A non-positive interval parses but is UNUSABLE — the ConfigError contract's
    third word — and letting one through turns a config typo into production
    behaviour instead of a refused boot: a zero or negative
    `SCHEDULER_TICK_SECONDS` makes `Event.wait` return immediately, so the
    scheduler busy-loops against Postgres; a non-positive stall, reminder, or
    lobby-expiry interval stamps every fresh deadline due at or before the
    committing instant, so the next tick auto-acts on every awaited action —
    auto-pass, auto-decline, taxation default, lobby expiry — with no human
    grace period at all.
    """
    value = _require_int(name, default)
    if value < 1:
        raise ConfigError(f"{name} must be a positive integer, got {value}")
    return value


def load_config() -> AppConfig:
    """Build AppConfig from the environment, or refuse to start.

    Postcondition: returns a fully populated AppConfig, or raises ConfigError
    naming the offending variable. There is no partially-configured result and
    no silent default for a required value.
    Postcondition: a deterministic shuffle seed outside test mode is refused,
    because a predictable deal is a cheating vector
    (delegated to req~q.security~1).
    """
    missing = [n for n in _REQUIRED_ENV if not os.environ.get(n)]
    if missing:
        raise ConfigError(f"missing required configuration: {', '.join(missing)}")

    # Mattermost is the primary deployment target, so a FORGOTTEN
    # ENABLED_PLATFORMS yields the platform actually deployed rather than the
    # one the project was scaffolded against. The variable is still the only
    # thing that decides; this only settles what "unset" means.
    platforms = tuple(
        p.strip() for p in os.environ.get("ENABLED_PLATFORMS", "mattermost").split(",")
        if p.strip()
    )
    if not platforms:
        raise ConfigError("ENABLED_PLATFORMS resolved to no platforms")
    for name in platforms:
        if name not in ("slack", "mattermost"):
            raise ConfigError(f"ENABLED_PLATFORMS names unknown platform {name!r}")

    seed_raw = os.environ.get("DALMUTI_DETERMINISTIC_SEED")
    seed: int | None = None
    if seed_raw:
        if os.environ.get("DALMUTI_TEST_MODE") != "1":
            raise ConfigError(
                "DALMUTI_DETERMINISTIC_SEED is set outside test mode; a "
                "predictable shuffle is refused"
            )
        seed = int(seed_raw)

    config = AppConfig(
        database_url=os.environ["DATABASE_URL"],
        port=_require_port("PORT", 8000),
        enabled_platforms=platforms,
        reminder_interval_hours=_require_positive_int("REMINDER_INTERVAL_HOURS", 24),
        stall_threshold_hours=_require_positive_int("STALL_THRESHOLD_HOURS", 48),
        taxation_reminder_interval_hours=_require_positive_int(
            "TAXATION_REMINDER_INTERVAL_HOURS", 4),
        taxation_stall_threshold_hours=_require_positive_int(
            "TAXATION_STALL_THRESHOLD_HOURS", 24),
        lobby_expiry_days=_require_positive_int("LOBBY_EXPIRY_DAYS", 7),
        scheduler_tick_seconds=_require_positive_int("SCHEDULER_TICK_SECONDS", 300),
        slack_signing_secret=os.environ.get("SLACK_SIGNING_SECRET"),
        slack_bot_token=os.environ.get("SLACK_BOT_TOKEN"),
        slack_client_id=os.environ.get("SLACK_CLIENT_ID"),
        slack_client_secret=os.environ.get("SLACK_CLIENT_SECRET"),
        mattermost_token=os.environ.get("MATTERMOST_TOKEN"),
        mattermost_bot_token=os.environ.get("MATTERMOST_BOT_TOKEN"),
        mattermost_url=os.environ.get("MATTERMOST_URL"),
        public_base_url=os.environ.get("PUBLIC_BASE_URL"),
        deterministic_seed=seed,
    )
    if "slack" in platforms and not config.slack_signing_secret:
        # SLACK_BOT_TOKEN is deliberately NOT required any more: an empty token
        # store at boot is "nobody has installed yet", which is a valid state
        # for a publicly distributed app. The old guard refused that boot, which
        # made the OAuth flow unreachable — the very state it was meant to
        # enable. The client pair is not required either: `/slack/install`
        # answers 503 until it is set (rollout step 1 merges with the pair
        # absent deliberately).
        raise ConfigError(
            "slack is enabled but SLACK_SIGNING_SECRET is unset"
        )
    if "mattermost" in platforms:
        # Named INDIVIDUALLY rather than as one "A or B is unset" message,
        # because each of these is a distinct credential with a distinct
        # failure: MATTERMOST_TOKEN missing 401s everything inbound,
        # MATTERMOST_BOT_TOKEN missing 401s everything outbound, and
        # PUBLIC_BASE_URL missing leaves every rendered button with nowhere to
        # send its click. A message naming all three when one is absent tells
        # the operator to go and check three things.
        #
        # MATTERMOST_BOT_TOKEN deliberately does NOT fall back to
        # MATTERMOST_TOKEN. That fallback is precisely the defect this
        # separation exists to remove — it would boot cleanly and then fail
        # every outbound call at runtime, which is the silent-default class
        # req~rt.config~1 refuses ("no value has a silent fallback").
        missing_mm = [
            name for name, value in (
                ("MATTERMOST_TOKEN", config.mattermost_token),
                ("MATTERMOST_BOT_TOKEN", config.mattermost_bot_token),
                ("MATTERMOST_URL", config.mattermost_url),
                ("PUBLIC_BASE_URL", config.public_base_url),
            ) if not value
        ]
        if missing_mm:
            raise ConfigError(
                f"mattermost is enabled but {', '.join(missing_mm)} "
                f"{'is' if len(missing_mm) == 1 else 'are'} unset"
            )
        # Presence is not usability: a relative, scheme-less,
        # unsupported-scheme or hostless value passes the truthiness check
        # and then fails at runtime — the constructs-but-cannot-deliver
        # state load_config exists to refuse. Named per-variable, matching
        # the missing-value shape above.
        _validate_url_values(config)
    return config


def _validate_url_values(config: AppConfig) -> None:
    """Both Mattermost URL values, through the one usability check."""
    _require_usable_url("MATTERMOST_URL", config.mattermost_url)  # type: ignore[arg-type]
    _require_usable_url("PUBLIC_BASE_URL", config.public_base_url)  # type: ignore[arg-type]


def _require_usable_url(name: str, value: str) -> None:
    """A URL the adapters can actually call: absolute http(s) with a host.

    Both values are concatenated with paths from the root —
    `base_url.rstrip("/") + "/api/v4/..."` and the button callback built on
    `public_base_url` — so a value carrying a path, query or fragment would
    silently misplace the API root rather than fail loudly at construction.
    The port must parse too: a bad one passes every string check and then
    raises at first connection attempt, after the deployment has already
    reported ready.
    """
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(
            f"mattermost is enabled but {name} is not a usable absolute "
            f"http(s) URL: {value!r}")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ConfigError(
            f"mattermost is enabled but {name} must be the server root "
            f"(no path, query or fragment): {value!r}")
    try:
        # The one urlsplit accessor that VALIDATES: it raises on a
        # non-numeric or out-of-range port.
        _ = parts.port
    except ValueError as exc:
        raise ConfigError(
            f"mattermost is enabled but {name} carries an unusable port: "
            f"{value!r}") from exc


@dataclass
class App:
    """Every constructed dependency, plus the process-level machinery.

    Constructing this object either yields a fully operable set of dependencies
    or raises naming the piece that could not be built — there is no
    "constructs but cannot deliver" middle state.
    """

    config: AppConfig
    repository: Repository
    scheduler: Scheduler
    adapters: dict[str, object]
    # The per-workspace Slack token seam, or None when Slack is not enabled (or
    # when this is a Mattermost-only deployment). `do_GET` hands it to the two
    # public install routes; None there answers 503 rather than pretending the
    # feature exists.
    installations: "SlackInstallations | None" = None
    server: ThreadingHTTPServer | None = None
    _shutting_down: threading.Event | None = None

    def dependency_readiness(self) -> dict[str, bool]:
        """Per-dependency readiness, as reported on the health surface.

        Postcondition: a dependency whose readiness check raises or is not yet
        implemented is reported False — never omitted and never assumed
        healthy, so the endpoint claims no readiness it has not verified.
        """
        readiness: dict[str, bool] = {}
        try:
            readiness["repository"] = bool(self.repository.is_ready())
        except Exception:  # a failed check reports not-ready, never raises
            readiness["repository"] = False
        for name, adapter in self.adapters.items():
            readiness[f"adapter:{name}"] = adapter is not None
        return readiness

    def health_payload(self) -> dict[str, object]:
        """The body served at the health endpoint."""
        from . import telemetry
        readiness = self.dependency_readiness()
        return {
            "status": "live",
            "ready": all(readiness.values()),
            "dependencies": readiness,
            "platforms": list(self.config.enabled_platforms),
            "counters": vars(telemetry.snapshot()),
        }


def _reconcile_missing_deadlines(repository: Repository, now: str) -> int:
    """Derive fresh deadlines for rowless or version-mismatched live games.

    Best-effort per game: one malformed legacy state skips that game with a
    log line rather than refusing the whole boot. Games that await nothing
    stay rowless, and stale rows on such games are removed. Rowless inserts
    and stale replacements use existing-row predicates so a racing commit's
    atomically fused deadline remains authoritative. Returns the number of
    fresh deadline rows written.
    """
    from . import pacing, telemetry

    missing_scan = getattr(repository, "live_games_missing_deadlines", None)
    mismatch_scan = getattr(
        repository, "live_games_with_mismatched_deadlines", None)
    insert = getattr(repository, "insert_deadline_if_missing", None)
    replace_stale = getattr(repository, "replace_stale_deadline", None)
    clear_stale = getattr(repository, "clear_deadline_if_version", None)
    jobs = []
    if missing_scan is not None and insert is not None:
        jobs.extend((record, None) for record in missing_scan())
    if mismatch_scan is not None and replace_stale is not None:
        jobs.extend(mismatch_scan())
    reconciled = 0
    for record, stale_version in jobs:
        try:
            if not pacing.awaits_deadline(record):
                if stale_version is not None and clear_stale is not None:
                    clear_stale(record.game_id, stale_version)
                continue
            deadline = pacing.next_deadline(record, now, repository.config)
            written = (insert(deadline) if stale_version is None
                       else replace_stale(stale_version, deadline))
            if written:
                reconciled += 1
        except Exception as exc:
            telemetry.log_event("boot.deadline_reconcile_failed", {
                "game_id": record.game_id,
                "error": f"{type(exc).__name__}: {exc}"})
    if reconciled:
        telemetry.log_event("boot.deadlines_reconciled",
                            {"count": str(reconciled)})
    return reconciled


def build_app(config: AppConfig) -> App:
    """Construct every dependency from configuration.

    Postcondition: raises with the failing component named rather than
    returning a half-built App; the caller exits non-zero without serving.
    Postcondition: this is the only function in the package that constructs
    anything — the seam req~q.maintainability~1 protects.
    """
    repository = Repository(config)
    # Explicit release step: bring the schema up to date BEFORE the request pool
    # serves traffic, never lazily on first request (req~ops.deployment~1).
    apply_migrations(config, MIGRATIONS_DIR)
    # Open the pool here, in the composition root, so the process either serves
    # with a live datastore or refuses to start. connect() raises naming the
    # unusable DATABASE_URL (store.py), which propagates out of build_app and is
    # reported by main() as a construction failure — never a half-built App that
    # boots and then fails on the first request.
    repository.connect()
    from . import commands
    commands.bind_repository(repository)
    # Reconcile rowless and version-mismatched live deadlines before traffic.
    # Every current write path folds a deadline into its game commit, so a hit
    # here is persisted state from an older writer or an external restore.
    _reconcile_missing_deadlines(repository, commands._now_iso())
    adapters: dict[str, object] = {}
    installations: SlackInstallations | None = None
    if "slack" in config.enabled_platforms:
        # The per-workspace token seam: one object serving BOTH the install
        # routes and every outbound delivery, so a token installed through OAuth
        # is what the scheduler posts with on its very next tick — no restart and
        # no second store. `config_own_team` is resolved here, at boot, so the
        # request path never pays for the `auth.test` lookup (and a transient
        # Slack outage at boot cannot refuse startup: an unresolvable team just
        # means the config-token fallback is never taken).
        #
        # `auth.test` rides the adapter's own transport (`slack_own_team`), so the
        # one outbound path serves both and a test that injects a recording
        # transport sees this call too.
        installations = SlackInstallations(
            repository, config,
            auth_test=lambda: slack_own_team(config.slack_bot_token or ""))
        installations.config_own_team()
        adapters["slack"] = SlackAdapter(
            SlackCredentials(
                signing_secret=config.slack_signing_secret or "",
                bot_token=config.slack_bot_token or "",
            ),
            config,
            installations=installations,
        )
    if "mattermost" in config.enabled_platforms:
        adapters["mattermost"] = MattermostAdapter(
            MattermostCredentials(
                # Two DIFFERENT config values. Passing `mattermost_token` into
                # both slots — which this did until the composition-root gate
                # was written — sends the inbound slash token on every outbound
                # REST call, and Mattermost answers 401 to all of them: no
                # prompts, no board, no hands. Every test constructed these two
                # fields from distinct values, so nothing but a gate against
                # build_app's OWN output could see it.
                webhook_token=config.mattermost_token or "",
                bot_token=config.mattermost_bot_token or "",
                base_url=config.mattermost_url or "",
                public_base_url=config.public_base_url or "",
            ),
            config,
        )

    # Hand the scheduler the same repository so its tick reads deadlines and
    # commits auto-actions through the live datastore; serve() starts it and the
    # shutdown drain stops (and joins) it so the daemon tick never blocks SIGTERM.
    scheduler = Scheduler(config, repository,
                          reminder_sink=_build_reminder_sink(repository, adapters),
                          view_sink=_build_view_sink(adapters))
    return App(config=config, repository=repository, scheduler=scheduler,
               adapters=adapters, installations=installations,
               _shutting_down=threading.Event())


def _build_reminder_sink(repository: object, adapters: dict) -> Callable:
    """Render a turn prompt for the awaited seat and deliver it best-effort.

    Lifted out of build_app so a test can drive the REAL tail instead of
    substituting a callable that skips render and delivery entirely.

    Delivers to the platform that OWNS the game, resolved via
    `_adapters_owning` (`games.installation_id -> installations.platform`),
    falling back to every configured adapter when ownership cannot be
    resolved. It previously always fanned out to all of them on the reasoning
    that "any other simply fails harmlessly" — which is true for a reminder,
    whose failure is only a wasted call, but the identical loop in
    `_build_view_sink` was NOT harmless: a non-owning platform's
    `channel_not_found` deletes the shared `board_messages` row. Both are
    narrowed together so the two sinks cannot drift apart again. Faults are
    swallowed — a reminder delivery must never disturb the tick."""
    def _deliver_reminder(record: object, seat: int) -> None:
        from . import http_api
        from .pacing import notify_turn

        channel = repository.channel_of(record.game_id)  # type: ignore[attr-defined]
        if channel is None:
            return
        targets = _adapters_owning(
            adapters, repository, record.game_id)  # type: ignore[attr-defined]
        for view in notify_turn(record, seat):  # type: ignore[arg-type]
            # The stale guard, re-read from the sink's OWN repository the way
            # `_send_reminder` re-read before handing over: a commit by the
            # awaited seat between that reload and here would leave this
            # render describing a table that has moved — a dead prompt in the
            # player's DM and a prompt row recorded at a version the durable
            # state has left. Same contract `http_api._deliver_views_for_
            # channel` applies to its prompt views, checked here because this
            # sink delivers directly rather than through the shared helper.
            loader = getattr(repository, "load_game", None)
            if loader is not None:
                live = loader(view.game_id)
                if (live is None or live.version != view.game_version
                        or live.status != "active"):
                    continue
            try:
                intent = http_api.render_view(view, channel, record)  # type: ignore[arg-type]
            except Exception as exc:
                from . import telemetry
                telemetry.log_event(
                    "delivery.render_error",
                    {"game_id": record.game_id, "error": str(exc)})  # type: ignore[attr-defined]
                continue
            for adapter in targets:
                # The recap DM first — the same delivery-time expansion the
                # shared helper applies, wired here because this sink
                # delivers directly: the stale guard above just re-read the
                # record, so the recap rides the same freshness the prompt
                # render below enjoys. `deliver_recap` no-ops on non-prompt
                # views and on empty windows.
                http_api.deliver_recap(adapter, view, record, channel)
                try:
                    result = adapter.deliver(intent)
                    # The delivery clock, captured the moment the platform
                    # call returns, matching `_deliver_views_for_channel`'s
                    # discipline: the prompt row floors on the
                    # player-visible delivery order, not the save order.
                    completed_at = time.time()
                except Exception:
                    result = None
                # A raised transport and a refusal are ONE outcome here — the
                # reminder did not reach the player — so they are handled
                # once, the shape `http_api.deliver_recap` already uses. A
                # reminder IS a fresh turn prompt, so a reminder the platform
                # would not take is a lost notification and records like one
                # (req~dom.dalmuti4.notifications~1).
                if result is None or getattr(result, "delivered", True) is False:
                    from . import telemetry
                    telemetry.increment("platform_api_failures")
                    # `repo=repository` for the reason `_save_prompt` below
                    # takes it: this sink delivers against the repository it
                    # was handed, and the prompt row and the audit row for one
                    # failed delivery must not land in two different stores.
                    http_api._record_prompt_delivery_failure(
                        view, record, repo=repository)  # type: ignore[arg-type]
                    continue
                # A reminder IS a fresh prompt post the player will act on,
                # so it records the prompt row exactly as an HTTP-caused
                # delivery does — without this, a player nudged back to the
                # table typed their turn against a prompt the rewrite path
                # had no ref for, and the spent post kept its live buttons
                # (the defect the row exists to close, on the async-play
                # path where reminders are the norm).
                if view.surface.value == "turn_prompt":
                    http_api._save_prompt(view, intent, result,
                                          completed_at, repo=repository)
    return _deliver_reminder


def _build_view_sink(adapters: dict) -> Callable:
    """Deliver views the SCHEDULER caused (auto-pass, host escalation).

    Shares `http_api._deliver_views_for_channel` — the SAME per-view body the
    HTTP path's `http_api._deliver_views` uses — instead of a bespoke
    render/deliver loop. That is what gives a scheduler-caused board update
    the same board-store bookkeeping (`_load_board` / stale-discard /
    `message_ref` reuse / `_save_board`) the HTTP path already had, so an
    auto-pass or host escalation updates the SAME channel message in place
    rather than posting a duplicate board every tick (req~ux.presentation~1).
    The HTTP path has a `GameCommand` to pull `channel_id` from; a scheduler
    tick has no command at all, so the channel is supplied directly instead —
    the one parameter difference the shared helper is built around.

    Takes no repository parameter, unlike `_build_reminder_sink`: the shared
    helper loads/saves exclusively through `commands._require_repository()`
    (bound in `build_app` before this sink is ever invoked), so record and
    board reads always resolve against whatever repository IS process-wide
    bound at call time — never against a repository this sink was "built
    with". Accepting one here as a parameter would misstate that dependency:
    `_build_view_sink(repoA, adapters)` with `commands` bound to `repoB`
    would silently deliver against `repoB`, not `repoA`.

    Failures (a render fault, a raised delivery, a `delivered=False` result)
    are captured by the shared helper's own telemetry
    (`delivery.render_error` / `platform_api_failures`, matching
    `_build_reminder_sink`'s sibling path) rather than swallowed silently —
    but never propagate, so one bad view can never kill the tick.
    """

    def _deliver(views: tuple, channel_id: str) -> None:
        from . import commands, http_api

        game_id = next((v.game_id for v in views if v.game_id), None)
        targets = _adapters_owning(adapters, commands._repository, game_id)
        for adapter in targets:
            # Every target's platform name rides the delivery so a not-found
            # verdict is attributable: the shared board row clears only on
            # the OWNING platform's verdict, and a fallback fan-out target's
            # channel_not_found must never be mistaken for it (codex F48-01).
            platform = next(
                (name for name, candidate in adapters.items()
                 if candidate is adapter), None)
            http_api._deliver_views_for_channel(adapter, views, channel_id,
                                                delivering_platform=platform)
    return _deliver


def _adapters_owning(adapters: dict, repository: object,
                     game_id: str | None) -> tuple:
    """The adapters a game's output should go to: just the owning platform's,
    or all of them when ownership cannot be resolved.

    A deployment with more than one enabled platform used to fan every board
    and reminder out to all of them. `board_messages` is keyed by game_id
    alone, so for a Mattermost-hosted game in a `slack,mattermost` deployment
    Slack's `channel_not_found` matched `_MESSAGE_GONE_MARKERS`, DELETED the
    shared row, and Mattermost then posted a fresh duplicate board — every
    scheduler board view. Unreachable on today's single-platform
    `ENABLED_PLATFORMS`, and one env-var edit away from being armed.

    Falls back to every adapter — today's behaviour — whenever the platform
    cannot be resolved: no game id, a repository that predates `platform_of`,
    a lookup that raises, an unknown installation, or a platform with no
    adapter configured. That direction of failure is deliberate. Narrowing to
    nothing would make an unresolvable game go SILENT, which is a worse outcome
    than the duplicate board this narrowing exists to prevent; and in the
    single-platform deployment the fallback and the narrowing agree anyway.

    Note on the reverse direction (a SLACK-hosted game in the same deployment):
    it is refuted only because Mattermost answers a bad channel with 400, not
    404, so its error misses the gone-markers and the row survives. A proxy
    that rewrote that to 404 would arm it. Recorded rather than relied on —
    this resolution is what actually closes both directions.
    """
    if not game_id or repository is None:
        return tuple(adapters.values())
    resolve = getattr(repository, "platform_of", None)
    if resolve is None:
        return tuple(adapters.values())
    try:
        platform = resolve(game_id)
    except Exception:
        return tuple(adapters.values())
    owner = adapters.get(platform) if platform else None
    return (owner,) if owner is not None else tuple(adapters.values())


def _client_ip(handler: object) -> str:
    """The peer address a request came from, for the public-route rate limit.

    `getattr` rather than attribute access because `client_address` comes from
    `socketserver`'s own setup and a test harness that drives a handler without a
    socket has no such attribute; an unknown peer is a distinct bucket rather
    than a crash, and it still counts, so the limiter cannot be bypassed by
    hiding the address.
    """
    address = getattr(handler, "client_address", None)
    try:
        return str(address[0])
    except (TypeError, IndexError):
        return "unknown"


def _platform_for_path(path: str) -> str:
    """The platform a webhook path belongs to, from its first segment.

    Used to tag the InboundRequest so the adapter stamps the command's
    platform; http_api.handle is authoritative for which adapter actually
    serves the route.
    """
    segments = path.split("?", 1)[0].strip("/").split("/")
    return segments[0] if segments and segments[0] else ""


def _make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "dalmuti4"
        # StreamRequestHandler.setup applies this to the connection socket, so
        # EVERY read on the connection — request line, headers, body — is
        # bounded (REQUEST_READ_TIMEOUT_SECONDS states the contract).
        timeout = REQUEST_READ_TIMEOUT_SECONDS

        def handle_one_request(self) -> None:
            # The total-deadline watchdog: armed per request, cancelled when
            # the request (its reads AND its response write) completes, so a
            # slow-trickling peer cannot stretch per-read timeouts into an
            # indefinite slot hold. A watchdog that fires closes the
            # connection; the blocked read raises, the handler exits, and the
            # admission slot releases. daemon=True so a late-armed timer can
            # never hold the interpreter open past `serve`'s return.
            watchdog = threading.Timer(
                REQUEST_TOTAL_DEADLINE_SECONDS, self._reap_connection)
            watchdog.daemon = True
            watchdog.start()
            try:
                super().handle_one_request()
            finally:
                watchdog.cancel()

        def _reap_connection(self) -> None:
            # Runs on the timer thread. shutdown() wakes a peer-blocked recv
            # (close() alone can leave it parked to its own timeout); close()
            # then unmaps the fd so no later read resurrects it. The
            # handler's own teardown runs shutdown_request, which tolerates
            # the double close.
            sock = getattr(self, "connection", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

        def do_GET(self) -> None:  # noqa: N802 - name fixed by the stdlib
            # Deny by default, then health, then the PUBLIC dispatch, then the
            # trailing else. The order is what makes a fourth public path
            # impossible to add by accident: it must be named in `_ROUTES` AND
            # handled in `slack_oauth.handle_get`, or it 404s here.
            bare = self.path.split("?", 1)[0]
            route = http_api._match("GET", bare)
            if route is None:
                self.send_response(404)
                self.end_headers()
                return
            if route.path != HEALTH_PATH:
                # The two public install routes. Their admission control (the
                # IP-keyed rate limit) runs INSIDE the handler, before any
                # datastore work, and no handler exception escapes: anything
                # unexpected becomes a logged 500 rather than a stack trace on
                # the wire.
                try:
                    answered = _slack_install_get(
                        route.path, _parse_query(self.path),
                        {k.lower(): v for k, v in self.headers.items()},
                        _client_ip(self), app.installations)
                except Exception as exc:
                    _log("http.get_error", {
                        "path": bare,
                        "error": f"{type(exc).__name__}: {exc}"})
                    answered = http_api.HttpResponse(
                        500, b"internal error",
                        {"Content-Type": "text/plain; charset=utf-8"})
                if answered is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self._write(answered)
                return
            payload = app.health_payload()
            body = json.dumps(payload).encode("utf-8")
            # Readiness is a status-line fact, not just a body field: a
            # platform healthcheck (Railway polls /healthz) keys on the HTTP
            # status, so an unready dependency must answer 503 — a 200 with
            # `"ready": false` would keep the instance classified healthy
            # through a datastore outage.
            self.send_response(200 if payload["ready"] else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - name fixed by the stdlib
            # The HTTP layer knows method+path (which the signed body does not
            # carry) and reads the raw bytes; http_api.plan owns routing,
            # auth, rate-limiting and dispatch. No handler exception escapes:
            # anything unexpected becomes a generic 500, logged, so a request
            # thread never dies with a stack trace on the wire.
            try:
                # The header is attacker-controlled and read BEFORE auth, so
                # parsing it is admission, not handling: an unparseable value
                # (non-integer digits, an overlong decimal) answers 400 here
                # rather than falling into the broad 500 below — an
                # unauthenticated client must not be able to mint 5xx.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    _log("http.bad_request", {
                        "error": "unparseable Content-Length"})
                    self._write(http_api.HttpResponse(
                        400, b"bad request",
                        {"Content-Type": "text/plain; charset=utf-8"}))
                    return
                # Never read more than the cap + 1 byte: length is
                # attacker-controlled and read BEFORE auth, so an
                # unauthenticated client must not be able to force an
                # allocation larger than the cap http_api.body_too_large
                # enforces. The +1 preserves the existing 413 on overflow.
                body = (
                    self.rfile.read(min(length, MAX_BODY_BYTES + 1))
                    if length > 0 else b""
                )
                request = InboundRequest(
                    platform=_platform_for_path(self.path),
                    # HTTP header names are case-insensitive, but a plain dict
                    # copy is not: an adapter's signature-header lookup (which
                    # lower-cases internally) must never miss a header a client
                    # sent with non-canonical casing and turn a valid request
                    # into a false 401. Normalize keys to lower-case here.
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body=body,
                    received_at=f"{time.time()}",
                )
                # plan() decides the whole request (deny/verify/rate-limit/route)
                # but performs NO outbound delivery — it returns the ack plus the
                # views still to send. See ack-then-deliver below.
                result = http_api.plan(
                    request, app.config, app.adapters, "POST", self.path,
                    client_ip=_client_ip(self),
                    installations=app.installations)
            except Exception as exc:  # never leak a stack trace to the client
                _log("http.error", {"error": f"{type(exc).__name__}: {exc}"})
                self._write(http_api.HttpResponse(
                    500, b"internal error",
                    {"Content-Type": "text/plain; charset=utf-8"}))
                return
            # ACK-THEN-DELIVER (FIX A, req~q.performance~1): write AND FLUSH the
            # acknowledgement to the client BEFORE any outbound platform call, so
            # a slow/hung Slack/Mattermost API (itself bounded by the adapter's
            # total-exchange watchdog) can never delay the ack past Slack's 3s deadline.
            # Only the OUTBOUND view delivery moved here; plan() already ran the
            # deny/verify/rate-limit/route ordering unchanged.
            self._write(result.response)
            try:
                self.wfile.flush()
            except Exception:  # a flush fault must not abort delivery bookkeeping
                pass
            http_api.deliver_pending(result)

        def _write(self, response: "http_api.HttpResponse") -> None:
            self.send_response(response.status)
            for name, value in response.headers.items():
                self.send_header(name, value)
            if "Content-Length" not in response.headers:
                self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            if response.body:
                self.wfile.write(response.body)

        def log_message(self, fmt: str, *args: object) -> None:
            _log("http.request", {"line": fmt % args})

    return Handler


def _log(event: str, fields: dict[str, object]) -> None:
    """Structured stdout line. The real logger is telemetry.configure_logging;
    this minimal writer exists so the composition root can report before that
    module is filled."""
    print(json.dumps({"event": event, **fields}), flush=True)


class _DrainableHTTPServer(ThreadingHTTPServer):
    """A ThreadingHTTPServer whose in-flight handler threads can be awaited
    with a DEADLINE, which `ThreadingMixIn` alone cannot do.

    `ThreadingMixIn.server_close()` is the listening socket's `close()` followed
    by `self._threads.join()`, and that join is a bare per-thread
    `thread.join()` with no timeout. Two class attributes decide whether it can
    block: `block_on_close` (True by default, which installs the real joinable
    `_Threads` list) and `daemon_threads` — because `_Threads.append` silently
    drops DAEMON threads, so only non-daemon handlers are ever joined. Ask for
    non-daemon handlers and a single wedged request blocks `server_close()`
    forever, before the drain window is ever consulted, until the platform
    SIGKILLs the process — precisely what req~rt.disposability~1's drain-overrun
    obstacle forbids.

    So handler threads here are daemon (which is also `http.server`'s own
    default for this class) and `block_on_close` is off, making `server_close()`
    the socket close and nothing more: neither it nor interpreter shutdown can
    hang on a wedged request. Daemon threads are, however, exactly what a
    `threading.enumerate()`-based wait must skip, so this class keeps its own
    registry of live handler threads for `_drain` to join against the window.
    """

    daemon_threads = True
    block_on_close = False

    _SHED_RESPONSE = (
        b"HTTP/1.0 503 Service Unavailable\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"Content-Length: 10\r\n"
        b"Connection: close\r\n\r\n"
        b"overloaded"
    )
    """The immediate answer a connection over the admission cap receives.

    Answered and closed on the accept thread WITHOUT spawning a handler, so a
    flood of connections cannot spend threads it is meant to be denied."""

    def __init__(self, address: tuple[str, int],
                 handler: type[BaseHTTPRequestHandler]) -> None:
        # Before super().__init__, which binds and activates the listener: a
        # handler thread must never find the registry missing.
        self._inflight: set[threading.Thread] = set()
        self._inflight_lock = threading.Lock()
        self._admission = threading.BoundedSemaphore(MAX_CONCURRENT_HANDLERS)
        super().__init__(address, handler)

    def process_request(self, request: object, client_address: object) -> None:
        """Spawn the handler thread, registering it BEFORE it starts.

        Registration happens here, not inside the worker, because this method
        runs on the `serve_forever` thread — the same thread that later runs
        `_drain`. A just-accepted request is therefore in the registry before
        the drain can possibly look at it, with no window in which an in-flight
        handler is invisible to the wait.

        Postcondition: an entry exists in the registry only for a thread that
        actually STARTED. `start()` raises RuntimeError when the OS refuses a new
        thread, and `socketserver._handle_request_noblock` swallows that (it
        calls `handle_error` and keeps serving), so an unstarted thread would
        otherwise sit in the registry until shutdown — where
        `threading.Thread.join` raises "cannot join thread before it is started"
        out of `serve`'s finally clause and the process exits NON-ZERO, breaking
        the very clause (c) this class exists to protect. Undoing the
        registration and re-raising keeps `handle_error` and the connection
        teardown the stdlib performs.
        """
        if not self._admission.acquire(blocking=False):
            self._shed(request)
            return
        thread = threading.Thread(target=self.process_request_thread,
                                  args=(request, client_address),
                                  daemon=self.daemon_threads)
        with self._inflight_lock:
            self._inflight.add(thread)
        try:
            thread.start()
        except BaseException:
            with self._inflight_lock:
                self._inflight.discard(thread)
            self._admission.release()
            raise

    def _shed(self, request: object) -> None:
        """Refuse an over-cap connection without a handler thread.

        The write is a fixed few dozen bytes, so it cannot stall the accept
        loop meaningfully; a vanished client (`ConnectionResetError`, broken
        pipe) is simply closed like the refusal it never read."""
        sock = getattr(request, "sendall", None)
        if callable(sock):
            try:
                request.sendall(self._SHED_RESPONSE)
            except OSError:
                pass
        self.shutdown_request(request)

    def process_request_thread(self, request: object,
                               client_address: object) -> None:
        """Serve one request, then deregister however it ends — returned,
        raised, or the connection torn down under it."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._inflight_lock:
                self._inflight.discard(threading.current_thread())
            self._admission.release()

    def inflight_threads(self) -> tuple[threading.Thread, ...]:
        """The handler threads still serving a request, as of this instant."""
        with self._inflight_lock:
            return tuple(self._inflight)


def serve(app: App) -> int:
    """Run the process until SIGTERM, then shut down in three phases.

    Postcondition (stop accepting): the listener is closed first, so no new
    connection is admitted once shutdown begins. `server_close()` returns at
    once rather than joining in-flight handlers itself
    (see `_DrainableHTTPServer`), so the drain window below is what actually
    bounds in-flight work — clause (b) is never waited out ahead of clause (a).
    Postcondition (finish in-flight): in-flight requests get up to
    DRAIN_TIMEOUT_SECONDS to complete their state write or roll back whole,
    awaited through the server's own registry of live handler threads.
    Postcondition (exit clean): returns 0 within the deadline; on drain
    overrun it logs the abandoned worker count and returns 0 anyway rather
    than hanging until the platform sends SIGKILL. Handler threads are daemon,
    so an abandoned one cannot hold the interpreter open past that return
    either.
    """
    shutting_down = app._shutting_down or threading.Event()
    server = _DrainableHTTPServer(("0.0.0.0", app.config.port),
                                  _make_handler(app))
    app.server = server

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        _log("shutdown.begin", {"signal": signum})
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    app.scheduler.start()

    _log("boot.ready", {"port": app.config.port,
                        "platforms": list(app.config.enabled_platforms)})
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        # Phase 1: stop accepting. serve_forever has returned, so the loop is
        # done; closing the socket makes it explicit and immediate. Immediate is
        # load-bearing: this must not be where in-flight work is waited out, or
        # the drain window below could never bound it (see _DrainableHTTPServer).
        server.server_close()
        _log("shutdown.stopped_accepting", {})

        # Phase 2: finish in-flight work within the drain window.
        drained = _drain(app, DRAIN_TIMEOUT_SECONDS)

        # Phase 3: exit clean either way.
        _log("shutdown.complete", {"drained": drained,
                                   "forced": not drained})
    return 0


def _inflight_threads(app: App) -> tuple[threading.Thread, ...]:
    """Every thread the drain must wait on.

    Two sources, because no single one covers both. HTTP handlers come from the
    server's own registry: they are deliberately daemon so a wedged request can
    never hang `server_close()` or interpreter shutdown, and daemon threads are
    exactly what an `enumerate()`-based wait has to skip. Anything else
    non-daemon comes from `threading.enumerate()`, since a non-daemon thread
    would block interpreter shutdown after `serve` returns and so belongs inside
    the window too.
    """
    threads: list[threading.Thread] = []
    registry = getattr(app.server, "inflight_threads", None)
    if callable(registry):
        threads.extend(registry())
    current = threading.current_thread()
    for thread in threading.enumerate():
        if thread is current or thread.daemon or thread in threads:
            continue
        threads.append(thread)
    return tuple(threads)


def _drain(app: App, timeout_seconds: float) -> bool:
    """Wait for in-flight work, returning False if the window expired.

    `timeout_seconds` is the whole budget req~rt.disposability~1 grants, not a
    per-thread allowance: stopping the scheduler and joining every worker draw
    down one shared monotonic deadline, so N slow workers cannot stretch a
    10-second window into N*10.
    Postcondition: in-flight REQUESTS have first claim on that budget, because
    clause (b) is about requests. The scheduler is therefore signalled with a
    zero wait and only joined for real with whatever survives the handler joins.
    Signalling it up front is not optional: `pacing.Scheduler.stop` sets the stop
    event before it joins, and until that event is set the tick
    loop is free to BEGIN another tick — one which would then be funded with
    whatever is left, i.e. possibly nothing. Funding it up front is equally not
    an option: a tick delivering two views against a hung endpoint runs the full
    10s on its own (`adapters.slack._HTTP_TIMEOUT_SECONDS` caps each outbound
    call at 5s), which
    would leave every in-flight request joined with a zero window and abandoned
    outright.
    Postcondition: returns False having logged the abandoned request COUNT (not
    just the first offender), so the caller can exit 0 anyway rather than hang
    until SIGKILL.
    Postcondition: the repository pool is closed unless a WORKER was abandoned —
    note that is keyed on workers, not on a clean drain overall, so a scheduler
    that overran with a possibly mid-write tick still reaches the close. That is
    safe, and so is skipping it: `ConnectionPool.close()` leaves checked-out
    connections alone by documented contract ("Currently used connections will
    not be closed until returned to the pool"), so it can neither interrupt an
    abandoned worker's transaction nor be required for correctness. Nothing needs
    closing when exit is imminent — losing the socket is what makes PostgreSQL
    roll back anything uncommitted. The close is tidiness on the path that has
    time for it.
    """
    deadline = time.monotonic() + timeout_seconds

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    # Signal only: stop the tick loop from starting more work without spending
    # any of the window that belongs to in-flight requests.
    app.scheduler.stop(0.0)
    abandoned: list[str] = []
    for thread in _inflight_threads(app):
        try:
            thread.join(timeout=remaining())
        except RuntimeError:
            pass
        if thread.is_alive():
            abandoned.append(thread.name)
    if abandoned:
        _log("shutdown.abandoned_worker",
             {"count": len(abandoned), "threads": sorted(abandoned)})
        return False
    # Requests are done (or there were none); the rest of the window is the
    # scheduler's to finish an in-flight tick in. Idempotent by contract.
    stopped = app.scheduler.stop(remaining())
    try:
        app.repository.close()
    except NotImplementedError:
        pass
    return bool(stopped)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint: `python3 -m dalmuti4`.

    Postcondition: exits non-zero with the offending value named when
    configuration or construction fails, and never serves health in that case.
    """
    _ = argv
    try:
        config = load_config()
    except ConfigError as exc:
        _log("boot.config_error", {"error": str(exc)})
        return 2
    from . import telemetry
    telemetry.configure_logging(config)
    try:
        app = build_app(config)
    except Exception as exc:  # construction failure names the component
        _log("boot.construction_error", {"error": f"{type(exc).__name__}: {exc}"})
        return 3
    return serve(app)


if __name__ == "__main__":
    sys.exit(main())
