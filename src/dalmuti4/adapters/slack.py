"""Slack adapter: slash commands and interactivity in, Web API out.

# oft: impl -> req~dom.dalmuti4.adapter-slack~1

Shape: adapter-boundary. Slack types stop here; nothing above this module knows
what a block kit element is.

NOT the Events API. This line read "Events API and interactivity in" while
nothing here ever handled `url_verification` or `event_callback` — the same
false claim the `/slack/events` route made from the other side, and it outlived
that route's removal by one commit. The two inbound shapes this adapter parses
are a slash command's flat form and a `block_actions` interaction's
`payload=<urlencoded JSON>`, which are exactly the two routes `http_api`
declares.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, replace

from .. import commands
from ..contracts import (
    CONFIG_TOKEN_REF,
    AppConfig,
    Audience,
    GameCommand,
    InboundRequest,
    InstallDecision,
    Variant,
    ViewIntent,
)
from .protocol import DeliveryResult, IntentKind

SIGNATURE_VERSION = "v0"
"""Slack's signing scheme version, part of the signed base string."""

TIMESTAMP_TOLERANCE_SECONDS = 300
"""Requests older than this are replays and are refused (req~sec.authn~1)."""

ACK_DEADLINE_SECONDS = 3.0
"""Slack's hard deadline. Anything slower acknowledges first and follows up."""

SLACK_API_BASE = "https://slack.com/api"

_USER_ID_PATTERN = re.compile(r"\bU[A-Z0-9]{8,}\b")
"""A Slack user id as it appears in rendered text.

Slack ids are `U` plus 8-11 upper-alphanumerics. The length floor is what
keeps ordinary words out: no English word in this bot's vocabulary is a
9+-character run of capitals and digits starting with U, while every real id
is. Game ids (32 lowercase hex) and game codes (a word plus digits) cannot
match. Where the Mattermost sibling needs a server lookup to turn an id into
a @username, Slack needs none — ``<@U...>`` is Slack's own mention syntax —
so this pattern is the whole mechanism."""


def _with_mentions(text: str) -> str:
    """Wrap every Slack user id in rendered text as ``<@U...>`` so it renders
    as a mention and notifies the named player.

    The same splice `MattermostAdapter` performs with a username lookup;
    Slack's mention syntax takes the raw id, so no call is needed. Ids that
    are already inside a mention are not produced by any renderer here, and
    an id Slack does not recognise renders as plain text rather than failing
    delivery."""
    return _USER_ID_PATTERN.sub(lambda m: f"<@{m.group(0)}>", text)
"""Web API root. The real transport POSTs to ``<base>/<method>``; tests inject a
fake transport so no request ever leaves the process."""

_HTTP_TIMEOUT_SECONDS = 5.0
"""Deadline for the WHOLE outbound exchange — connect, headers and body.
A socket timeout bounds each recv, not the total: a peer trickling response
bytes (status line, headers, or body) just under the per-recv ceiling would
hold the thread past this bound forever. `_bounded_exchange` enforces the
total by running the exchange on a daemon worker thread the caller joins
for the budget — DNS, multi-address connects and the TLS handshake cannot
be woken by a socket close (verified on this platform), so they sit inside
the bound this way and the caller's thread is freed AT the bound no matter
which phase is stuck; inside the worker an entry-armed timer closes the
socket at the absolute deadline so the interruptible phases (status line,
headers, a dribbled body) reap the worker promptly. A caller that left
recorded the delivery failed, so the worker checks the abandoned flag
after the connect/handshake completes and BEFORE the request bytes go out
— a stalled pre-request phase can never ship a mutation the records call
failed. The irreducible residual: a deadline expiring while the request is
already on the wire cannot recall it — the platform may still apply the
post while the delivery was recorded failed; healing rides the next board
delivery, and an unrecorded prompt degrades exactly like the accepted
ephemeral-fallback cell. A hung Slack endpoint must FAIL the delivery (an
error the `_call` wrapper turns into delivered=False), never block the
request thread — an unbounded outbound call would blow Slack's 3s ack
deadline and self-DoS the process (req~q.performance~1). It also keeps a
first-board claim comfortably inside the claim takeover window's
render-plus-transport assumption."""


def _bounded_exchange(url: str, method: str, payload: object,
                      token: str) -> bytes:
    """One outbound request inside `_HTTP_TIMEOUT_SECONDS`, total — every phase.

    The exchange runs on a daemon worker thread the caller joins for the
    budget: DNS resolution (`getaddrinfo` has no timeout knob), multi-address
    connect attempts, and the TLS handshake all sit inside the bound this way
    — a socket-close watchdog cannot wake those phases (verified: closing the
    connection from another thread does not interrupt a blocked connect or
    handshake on this platform, so arming the timer earlier buys nothing
    there). Inside the worker, an entry-armed timer still closes the socket at
    the absolute deadline so the interruptible phases (status line, headers,
    a dribbled body) reap the worker promptly instead of lingering to the
    OS's schedule. Raises `urllib.error.HTTPError` on a 4xx/5xx status,
    exactly as urlopen did, so the caller's failure mapping is unchanged.
    An exchange abandoned at the deadline leaves one daemon worker thread
    alive until its uninterruptible phase ends: retention is the stalled-call
    arrival rate × worker lifetime — per-op progress bounds connect and
    reads; DNS resolution has no code-owned bound at all (getaddrinfo has no
    timeout knob — the worker lives until the OS resolver's own timeout),
    and a byte-dribbling TLS handshake is bounded only by byte volume × rate. The admission cap does NOT bound them: an abandoned worker
    outlives its spawner's slot release, and scheduler-originated deliveries
    take no admission slot at all. No code-owned ceiling counts them; the
    accepted cell lives in docs/finding-register.md §10.
    """
    deadline = time.monotonic() + _HTTP_TIMEOUT_SECONDS
    done = threading.Event()
    abandoned = threading.Event()
    outcome: list[object] = []

    def _run() -> None:
        try:
            outcome.append(_wire_exchange(url, method, payload, token,
                                          deadline, abandoned))
        except Exception as exc:  # any wire fault becomes the outcome
            outcome.append(exc)
        finally:
            done.set()

    threading.Thread(target=_run, daemon=True).start()
    if not done.wait(_HTTP_TIMEOUT_SECONDS):
        # The caller is leaving with the delivery recorded failed — the
        # worker must not ship a mutation the records call failed.
        abandoned.set()
        raise TimeoutError("outbound exchange exceeded the total deadline")
    result = outcome[0]
    if isinstance(result, BaseException):
        raise result
    return result  # type: ignore[return-value]


def _wire_exchange(url: str, method: str, payload: object, token: str,
                   deadline: float, abandoned: threading.Event) -> bytes:
    """The socket phases of `_bounded_exchange`, on its worker thread.

    The entry-armed timer closes the connection at the absolute deadline:
    shutting a live socket down is what wakes a blocked recv (close alone
    does not). Connect is called explicitly so the abandoned flag is
    checked between the phases that cannot be woken (DNS, connect, TLS
    handshake) and the request bytes going out: a caller who already left
    recorded the delivery failed, and the request must not follow.
    """
    parts = urllib.parse.urlsplit(url)
    cls = (http.client.HTTPSConnection if parts.scheme == "https"
           else http.client.HTTPConnection)
    conn = cls(parts.hostname, parts.port, timeout=_HTTP_TIMEOUT_SECONDS)

    def _abort() -> None:
        sock = conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        conn.close()

    abort = threading.Timer(max(deadline - time.monotonic(), 0.0), _abort)
    abort.daemon = True
    abort.start()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    try:
        # DNS, connect and the TLS handshake happen here (http.client
        # connects lazily inside request() otherwise), so the abandoned
        # check lands between the unwakeable phases and the mutation.
        conn.connect()
        if abandoned.is_set() or conn.sock is None:
            # conn.sock is None here means the abort timer closed the vetted
            # connection in the gap since the check — and http.client's
            # send() would silently auto-open a FRESH connection (auto_open
            # is on by default) and ship the mutation past the deadline.
            raise TimeoutError("caller already left; the mutation must not "
                               "ship after a recorded-failed delivery")
        conn.request(method, target,
                     body=None if payload is None else json.dumps(payload).encode(),
                     headers=headers)
        response = conn.getresponse()
        raw = response.read()
        status, reason, resp_headers = (response.status, response.reason,
                                        response.headers)
    finally:
        abort.cancel()
        conn.close()
    if status >= 400:
        raise urllib.error.HTTPError(url, status, reason, resp_headers, None)
    return raw

_CREATE_FLAGS = ("manual-pass", "taxation-choice", "lesser-roles")
"""The `create` verb's bare lobby flags; every other trailing token is read
as the round count. Shared by the round-count scan and the flag checks so
the two cannot disagree about what a flag is."""

_STATUS_ALL_FLAG = "all"
"""The `status` verb's one flag: broadcast the answer to the channel. A bare
keyword rather than a value-carrying pair, exactly like `create`'s flags —
presence is the whole signal, and it is accepted in any position after the
verb so the player does not have to learn an order (D-019's flag rule)."""

# The transport contract: given a fully-formed URL, a bearer token, and a JSON
# payload, perform the POST and return Slack's decoded response body as a dict
# (``{"ok": bool, "ts"|"error": ...}``). Injectable so the delivery path can be
# tested without a network.
HttpPost = Callable[[str, str, dict], dict]


@dataclass(frozen=True)
class SlackCredentials:
    """What the Slack adapter needs from configuration.

    `bot_token` is the CONFIG token: the resolver for a single-workspace
    deployment that holds no installation store, and the fallback the
    per-workspace seam hands back for the config token's own workspace. It is
    never used for a workspace the token does not belong to — see
    `SlackAdapter.__init__`'s `token_for_game`.
    """

    signing_secret: str
    bot_token: str


DEAD_TOKEN_ERRORS = frozenset({"invalid_auth", "account_inactive",
                               "token_revoked"})
"""Slack's dead-token verdicts.

Any of them means the workspace's stored token is no good any more — the app
was uninstalled, the token revoked, or the account deactivated. The docs scope
`account_inactive` to bot tokens and `token_revoked` to user tokens; all three
tombstone the installation, because a token Slack refuses is dead to us
whatever its kind. Tombstoning is what stops the scheduler retrying into a
dead workspace twice a minute forever."""


class SlackAdapter:
    """Realizes the PlatformAdapter protocol against Slack."""

    def __init__(
        self,
        credentials: SlackCredentials,
        config: AppConfig,
        http_post: HttpPost | None = None,
        installations: object | None = None,
    ) -> None:
        """Hold credentials, configuration, and the per-workspace token seam.

        `http_post` is the injectable outbound transport: it defaults to a real
        bounded urllib POST against the Slack Web API, and a test supplies a fake
        that records calls and returns a canned ``{"ok": ...}`` body so delivery
        is exercised without a network.

        `installations` is the token seam — `slack_oauth.SlackInstallations` in
        production, wired by the composition root. It is duck-typed to three
        members (`token_for_game`, `decision`, `deactivate_token`) so a test can
        pass a two-line fake and this module never imports the seam (which would
        be an adapter -> store edge).

        None means this adapter IS a single-workspace deployment:
        `credentials.bot_token` is then the only token there is, self-install
        always uses it, and a dead-token verdict has nothing to tombstone — the
        v1 shape, kept for tests and for a deployment that has not moved to
        OAuth. Production always passes the real seam, so a deployment WITH an
        installation store can never quietly fall back to that branch.
        """
        self.credentials = credentials
        self.config = config
        self._http_post: HttpPost = http_post if http_post is not None else _default_http_post
        self._installations = installations

    def _token_for(self, game_id: str) -> str | None:
        """The token this delivery posts with, or None when there is none."""
        if self._installations is None:
            return self.credentials.bot_token or None
        return self._installations.token_for_game(game_id)  # type: ignore[attr-defined]

    def installation_decision(self, workspace_id: str) -> InstallDecision:
        """What the lazy self-install should do for this workspace.

        Only the config token's OWN workspace may self-install under the config
        reference; every other workspace must install through /slack/install.
        With no seam there is only one workspace in the deployment, so the
        config token answers for it.
        """
        if self._installations is None:
            return InstallDecision(
                installed=False,
                token_ref=(CONFIG_TOKEN_REF if self.credentials.bot_token
                           else None))
        return self._installations.decision(workspace_id)  # type: ignore[attr-defined]

    def verify(self, request: InboundRequest) -> bool:
        """Verify the v0 signature over the raw body.

        Postcondition: compares with a constant-time comparison, and refuses a
        timestamp outside TIMESTAMP_TOLERANCE_SECONDS before parsing the body
        at all (delegated to req~sec.authn~1).
        """
        secret = self.credentials.signing_secret
        if not secret:
            return False
        headers = _lower_headers(request.headers)
        timestamp = headers.get("x-slack-request-timestamp")
        signature = headers.get("x-slack-signature")
        if not timestamp or not signature:
            return False
        try:
            ts_int = int(timestamp)
        except (TypeError, ValueError):
            return False
        # Replay defense: reject a stale timestamp BEFORE the body is HMACed or
        # parsed at all, so an attacker cannot resubmit a captured request.
        # Integer arithmetic on both sides: mixing the float clock with an
        # unbounded attacker int coerces it through float and raises
        # OverflowError out of verification instead of failing closed.
        if abs(int(time.time()) - ts_int) > TIMESTAMP_TOLERANCE_SECONDS:
            return False
        base = signing_base_string(timestamp, request.body)
        expected = (
            f"{SIGNATURE_VERSION}="
            + hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
        )
        # Compare bytes, not str: `signature` is the attacker-controlled header
        # value, and hmac.compare_digest raises TypeError on a str containing a
        # non-ASCII character. `expected` is a hex digest (pure ASCII); encoding
        # both sides to bytes makes a non-ASCII signature simply mismatch rather
        # than raise, keeping verify's never-raise/fail-closed contract intact.
        return hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8"))

    def to_command(self, request: InboundRequest) -> GameCommand:
        """Translate a slash command or block action into a GameCommand.

        Postcondition: `actor_id` is taken from the verified payload's user id.
        Postcondition: `event_id` is Slack's event identifier, so a retry maps
        to the same idempotency key.
        Postcondition: an unrecognized payload shape raises ValueError, which
        the caller answers with an "unsupported action" reply.
        """
        try:
            form = urllib.parse.parse_qs(
                request.body.decode("utf-8"), keep_blank_values=True
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("unsupported action: undecodable body") from exc
        if "payload" in form:
            return self._interaction_to_command(form["payload"][0], request.platform)
        return self._slash_to_command(form, request.platform)

    def _slash_to_command(
        self, form: dict[str, list[str]], platform: str
    ) -> GameCommand:
        command = _first(form, "command")
        user_id = _first(form, "user_id")
        channel_id = _first(form, "channel_id")
        team_id = _first(form, "team_id")
        trigger_id = _first(form, "trigger_id")
        text = _first(form, "text")
        # `trigger_id` is REQUIRED, not merely read: it becomes the event_id
        # verbatim, and `find_event_receipt` keys on `(platform, event_id)` with
        # no channel scoping. An absent one yielded `event_id=""` — one receipt
        # shared by every verb, user and channel in the deployment, swallowing
        # commands while the ack still claimed they were applied.
        if not command or not user_id or not channel_id or not trigger_id:
            raise ValueError("unsupported action: incomplete slash command")
        # Empty slash text is the verb-less form every chat client sends when
        # a player types the bare `/dalmuti`: it routes as `status`, the
        # read-only recovery verb, rather than being refused for having no
        # words. `status` is a query verb, so the default can neither mutate
        # state nor consume a receipt.
        tokens = text.split() or ["status"]
        verb = tokens[0]
        args: dict[str, str] = {"workspace_id": team_id}
        if verb == "create" and len(tokens) > 1:
            args["variant"] = tokens[1]
            # `create <variant> [rounds] [flags...]` in ANY order after the
            # variant — see the Mattermost adapter's matching branch. The
            # round count is the first NON-FLAG token wherever the player put
            # it, so the flag-first order no longer drops it silently, and
            # route() remains the single place that decides what a bad value
            # means (D-019).
            extras = [t for t in tokens[2:] if t not in _CREATE_FLAGS]
            if extras:
                args["round_limit"] = extras[0]
            if len(extras) > 1:
                raise ValueError(
                    f"unsupported action: create takes <variant> [rounds] "
                    f"[flags...] — got extra {' '.join(extras[1:])!r}")
            if "manual-pass" in tokens[2:]:
                args["manual_pass"] = "1"  # nosec B105 - lobby flag, not a credential
            if "taxation-choice" in tokens[2:]:
                args["taxation_choice"] = "1"
            if "lesser-roles" in tokens[2:]:
                args["lesser_roles"] = "1"
        elif verb == "play" and len(tokens) >= 3:
            args["rank"] = tokens[1]
            args["count"] = tokens[2]
            # `play <rank> <count> [wilds] [game_id]` — the wilds token is a
            # bare integer count of the variant's wild card (a Jester in Great
            # Dalmuti), the third field buttons carry and the typed form was
            # missing; a game id is never one (`commands._is_game_shaped`: a
            # short code or a 32-hex id), so position three splits cleanly.
            # The optional last token names the game to act on, which is what
            # makes the command usable in the DM the turn prompt that
            # advertises it lives in.
            rest = tokens[3:]
            if (rest and rest[0].isdigit()
                    and not commands._is_game_shaped(rest[0])):
                args["wilds"] = rest[0]
                rest = rest[1:]
            named = (commands.game_id_from_token(rest[0]) if rest else None)
            if named is not None:
                args["game_id"] = named
                rest = rest[1:]
            # Refuse on ANY unconsumed token, not only on a two-plus tail: a
            # single leftover rank-shaped token (`play 12 12 1 5`,
            # `play 12 12 Q`) is outside the grammar and must answer in
            # words, never silently vanish (D-019).
            if rest:
                raise ValueError(
                    f"unsupported action: play takes <rank> <count> [wilds] "
                    f"[game] — got extra {' '.join(rest)!r}")
        elif verb == "status" and len(tokens) >= 2:
            # `status [game] [all]` — the game token is the only positional
            # argument, and it matters most in a DM, which is where a lost
            # prompt is looked for. `all` is a FLAG in any position after
            # the verb (the same style `create`'s flags use) and asks for
            # the answer to be broadcast to the channel; the first
            # NON-FLAG token stays the game token wherever the player put
            # it.
            rest = [t for t in tokens[1:] if t != _STATUS_ALL_FLAG]
            if len(rest) < len(tokens) - 1:
                args["broadcast"] = "1"
            named = (commands.game_id_from_token(rest[0]) if rest else None)
            if named is not None:
                args["game_id"] = named
            elif len(rest) == 1:
                # A lone token the parser could not place is a rank-shaped
                # token — the one shape that can never be a game — so the
                # command answers in words instead of silently resolving
                # the channel's live game (non-rank garbage still passes
                # through to route's refusal: the pass-through contract).
                raise ValueError(
                    f"unsupported action: status takes [game] [all] — "
                    f"{rest[0]!r} is not a game")
            if len(rest) > 1:
                # Name EVERY unconsumed token: when the first was not the
                # game, it is part of the tail too (`status 5 ace351`
                # refuses naming both, not just ace351).
                tail = rest[1:] if named is not None else rest
                raise ValueError(
                    f"unsupported action: status takes [game] [all] — got "
                    f"extra {' '.join(tail)!r}")
        elif verb == "tax" and len(tokens) >= 2:
            # `/dalmuti tax <rank> [rank] [game]` -- the typed form of a
            # taxation button, the only way to send a card the 5-button prompt
            # did not show, and the only way to send BOTH owed cards at once
            # (the top role owes two, so pressing twice means waiting for a
            # re-prompt in between).
            #
            # Ranks are POSITIONAL: tokens[1] is the first pick VERBATIM —
            # a rank shape (bare integer or single-letter face, per
            # `commands._is_rank_token`) or a malformed token the layer
            # refuses, never a token silently skipped because a later one
            # looked ranker. tokens[2] is the second pick unless it is
            # GAME-SHAPED (`commands._is_game_shaped`: a short code or a
            # 32-hex id — the strict form, not `game_id_from_token`'s
            # permissive pass-through, so a garbage token like `queen` stays
            # the second pick instead of being read as the game and dropping
            # the real trailing code); a token that is neither rank shape nor
            # game shape is STILL the second pick, so the layer refuses it in
            # place rather than the parser dropping it. The game, when
            # present, is the first game-shaped token after the picks.
            args["rank"] = tokens[1]
            picks = 1
            if len(tokens) > 2 and not commands._is_game_shaped(tokens[2]):
                args["rank2"] = tokens[2]
                picks = 2
            rest = tokens[1 + picks:]
            named = (commands.game_id_from_token(rest[0]) if rest else None)
            if named is not None:
                args["game_id"] = named
                rest = rest[1:]
            # Same consumption-keyed rule as play: anything left over is
            # outside the grammar and answers in words, never vanishes (D-019).
            if rest:
                raise ValueError(
                    f"unsupported action: tax takes <rank> [rank] [game] — "
                    f"got extra {' '.join(rest)!r}")
        elif len(tokens) > 1:
            if (verb not in commands.VERB_ARGUMENTS
                    and commands.resolve_handler(verb) is not None):
                # A known verb with no grammar slots owns no tail: `join
                # extra`, `pass now`, `start foo` would otherwise commit the
                # verb with the player's words silently dropped (D-019).
                raise ValueError(
                    f"unsupported action: {verb} takes no arguments — "
                    f"got {' '.join(tokens[1:])!r}")
            args["text"] = " ".join(tokens[1:])
        return GameCommand(
            game_id="",
            channel_id=channel_id,
            # actor_id is the VERIFIED platform user id, never a body-supplied
            # field — req~sec.authn~1.
            actor_id=user_id,
            verb=verb,
            args=args,
            event_id=trigger_id,
            platform=platform,
        )

    def _interaction_to_command(self, payload_json: str, platform: str) -> GameCommand:
        try:
            data = json.loads(payload_json)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("unsupported action: malformed interaction payload") from exc
        user_id = (data.get("user") or {}).get("id")
        channel_id = (data.get("channel") or {}).get("id")
        team_id = (data.get("team") or {}).get("id") or ""
        actions = data.get("actions") or []
        # Slack supplies a per-interaction `trigger_id`; it is REQUIRED here
        # rather than falling back to the action's own id. `action_id` is only
        # unique WITHIN a message's block ("pass", "play:3:2"), so falling back
        # to it collapses every click of that button across the deployment onto
        # a single `(platform, event_id)` receipt — after which route()'s
        # short-circuit replays the first outcome and swallows the rest, ack and
        # all, with no audit row.
        trigger_id = data.get("trigger_id")
        if not user_id or not channel_id or not actions or not trigger_id:
            raise ValueError("unsupported action: incomplete interaction payload")
        verb, args = _parse_action(actions[0])
        args["workspace_id"] = team_id
        event_id = str(trigger_id)
        # No `game_id` and no `expected_version`: a Slack button carries no
        # freshness claim, so neither of route()'s staleness guards can fire
        # for it — an accepted, recorded weaker guarantee (D-026). The v0
        # whole-body signature still binds the actor, authorization still
        # requires the acted seat, and Slack prompts are ephemeral messages
        # that vanish on reload, so the stale-click window is narrow where
        # Mattermost's persistent DMs (D-020) made it unbounded and earned
        # the signed claims (mmv3) Slack does not yet mirror.
        return GameCommand(
            game_id="",
            channel_id=channel_id,
            actor_id=user_id,
            verb=verb,
            args=args,
            event_id=event_id,
            platform=platform,
        )

    def deliver(self, intent: ViewIntent) -> DeliveryResult:
        """Realize an intent through the Slack Web API.

        Postcondition: PUBLIC intents post or update in place via
        chat.postMessage / chat.update; PRIVATE intents use an ephemeral
        message or DM.
        Postcondition: `intent.audience` is authoritative for public/private
        routing — a PRIVATE audience always resolves to a private method
        (chat.postEphemeral), even if `intent.kind` is mislabeled as a public
        kind (e.g. "post_public"); only a PUBLIC audience consults `kind` at
        all, and then only to choose between chat.postMessage and chat.update
        (delegated to req~q.security~1).
        Postcondition: an undeliverable private intent returns delivered=False
        and posts nothing publicly (delegated to req~q.security~1).
        """
        # Player ids become @mentions before anything is sent, exactly as
        # the Mattermost adapter does at the top of its deliver: without this
        # every surface printed 9-character opaque ids at the player, and a
        # public reminder naming the awaited seat notified nobody.
        intent = replace(intent, text=_with_mentions(intent.text))
        method, private = _method_for(intent)
        if private and not intent.recipient_id:
            # A private surface with no recipient cannot be delivered privately;
            # report failure rather than leaking it to a public channel.
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=False,
                error="private intent has no recipient",
            )
        payload = _build_api_payload(method, intent)
        # One method is chosen up front from the intent kind. There is no retry
        # branch anywhere below, so a private delivery that fails is reported as
        # delivered=False and is never re-attempted through a public method —
        # the no-downgrade guarantee is structural (req~q.security~1).
        return self._call(f"{SLACK_API_BASE}/{method}", payload, intent.game_id)

    def acknowledge(self, request: InboundRequest, text: str,
                    *, decided: bool = True) -> bytes:
        """Return Slack's immediate acknowledgement body, carrying `text`.

        Postcondition: returns without doing any game processing or touching
        a transport — `text` has already been decided by the caller
        (`http_api._ack_reply`) before this runs — so it always returns well
        inside ACK_DEADLINE_SECONDS (delegated to req~q.performance~1). The
        append below costs no call either: Slack hands the message being
        replaced back in the interaction payload.
        Postcondition: a BUTTON press appends its outcome to the prompt it sat
        on and drops the controls, so the DM keeps the turn it recorded. A
        prompt replaced by its own four-word ack destroys the pile, the trick,
        the table and the hand the player was acting on — the whole reason the
        prompt is a durable DM (D-020) rather than an ephemeral.
        Postcondition: a SLASH command, or an interaction whose payload carries
        no message, answers with the outcome alone. There is nothing to append
        to, and an acknowledgement is owed either way.
        Postcondition: only a DECIDED outcome replaces the original post
        (`decided`, delegated to req~dom.dalmuti4.adapter-interface~1's
        acknowledge contract on ct.inbound-request/ct.view-intent). An
        undecided interaction ack answers the plain ephemeral shape — nothing
        committed, the pressed prompt's buttons stay live, and the player's
        retry is the button they just pressed.
        """
        # Slack's slash-command and block-action response contract shares one
        # accepted immediate shape: `response_type` plus the ephemeral `text`
        # shown to the acting user. Building it here — rather than in
        # `http_api._ack_reply` — is what makes this member the actual
        # mechanism req~dom.dalmuti4.adapter-slack~1's obstacle names, not a
        # platform-agnostic body built elsewhere while this sat unreachable.
        text = _with_mentions(text)
        body: dict[str, object] = {"response_type": "ephemeral", "text": text}
        original = _pressed_message_text(request)
        if original and decided:
            # No `blocks`: the spent prompt keeps its words and loses its
            # controls, which is the same retirement the Mattermost adapter
            # performs by clearing the attachment's actions. A button for a
            # turn that is over is a control that exists only to deny you.
            body["text"] = f"{original}\n{text}"
            body["replace_original"] = True
        return json.dumps(body).encode("utf-8")

    def _report_dead_token(self, token: str, error: str) -> None:
        """Hand a token Slack refused as dead to the installation store.

        Best-effort: a store fault while tombstoning must not turn a delivery
        failure into a raise out of the adapter, so the callback is guarded and
        the log line is the trace either way.
        """
        from .. import telemetry
        telemetry.increment("platform_api_failures")
        telemetry.log_event("slack.token_dead", {"error": error})
        if self._installations is None:
            return
        try:
            self._installations.deactivate_token(token)  # type: ignore[attr-defined]
        except Exception as exc:
            telemetry.log_event("slack.token_deactivate_failed",
                                {"error": f"{type(exc).__name__}: {exc}"})

    def is_interaction(self, request: InboundRequest) -> bool:
        """A Slack block-action interaction carries a `payload` form field; a
        typed slash command does not. Never raises: an unparseable body is a
        typed command, not a crash."""
        try:
            form = urllib.parse.parse_qs(
                request.body.decode("utf-8"), keep_blank_values=True
            )
        except ValueError:
            return False
        return "payload" in form

    def rewrite_spent_prompt(self, _message_ref: str,
                              _text: str) -> DeliveryResult:
        """No-op on Slack. A DM turn prompt is delivered as a
        `chat.postEphemeral` message (D-026), and ephemeral messages cannot
        be updated by ref — so a typed play/pass/tax has no spent prompt to
        retire here. The caller's durable DM outcome line carries the record
        instead. Slack prompt rewrite is deferred alongside the rest of the
        Slack integration work. The parameters are the protocol's shape and
        are unused here; the underscore names keep that a fact the linter
        can see rather than a comment."""
        return DeliveryResult(
            delivered=False, message_ref=None, fallback_used=False,
            error="slack prompts are ephemeral and cannot be rewritten",
        )

    def follow_up(self, response_url: str, intent: ViewIntent) -> DeliveryResult:
        """Deliver a late outcome to the interaction's response_url.

        Postcondition: this is the path every interaction slower than
        ACK_DEADLINE_SECONDS takes.
        """
        payload = _build_response_url_payload(intent)
        return self._call(response_url, payload, intent.game_id)

    def _call(self, url: str, payload: dict,
              game_id: str) -> DeliveryResult:
        """POST via the injected transport and map Slack's reply to a result.

        The caller has already chosen the target method; this helper resolves
        the token, performs the call, and reports the outcome, so a failure is
        never silently swallowed and never retried elsewhere.

        The token is resolved HERE, per delivery, through the seam — a REQUIRED
        argument with no default. A delivery whose game resolves to no token
        fails rather than posting with a credential that was never granted: with
        a per-workspace installation store there is no such thing as "the" bot
        token, so a default would be one workspace's token reaching another's
        channel, which Slack refuses silently and the player's reminder is simply
        lost.
        """
        token = self._token_for(game_id)
        if not token:
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=False,
                error="no bot token for this workspace; install via "
                      "/slack/install",
            )
        try:
            response = self._http_post(url, token, payload)
        except Exception as exc:  # transport/network failure is a delivery failure
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=False,
                error=f"transport error: {exc}",
            )
        if not isinstance(response, dict) or not response.get("ok", False):
            error = "unknown_error"
            if isinstance(response, dict):
                error = str(response.get("error", "unknown_error"))
            # A DEAD token is a durable fact, not a transient fault: the app was
            # uninstalled, the token revoked, the account deactivated. Tombstone
            # the installation so the scheduler stops retrying into a workspace
            # that can never answer, instead of burning a delivery twice a
            # minute forever.
            if error in DEAD_TOKEN_ERRORS:
                self._report_dead_token(token, error)
            # For a private intent this is the terminal outcome: withheld, never
            # downgraded to a public post.
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=False,
                error=error,
            )
        # Fail closed before anything is recorded: a no-`ts` reply from the
        # durable post/update methods names no message this adapter could
        # ever update, and a `delivered=True` with a null ref would silently
        # skip the board-row save that keys on it (the Mattermost adapter's
        # id guard is the same boundary). Ephemeral shapes —
        # `chat.postEphemeral`, whose reply carries `message_ts`, and the
        # interaction response_url, which answers bare `ok` — carry no
        # durable ref by design and record nothing.
        if (url.startswith(f"{SLACK_API_BASE}/chat.")
                and not url.endswith("/chat.postEphemeral")
                and not response.get("ts")):
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=False,
                error="post reply carried no Slack message ts",
            )
        # `ts` is Slack's server-side epoch-seconds stamp — the shared
        # delivery clock, immune to local process/replica skew. Ephemeral
        # replies key it as `message_ts` and carry no `ts`, which is also the
        # reply that records no prompt row (the ref is already None there).
        raw_ts = response.get("ts") or response.get("message_ts")
        try:
            order = float(raw_ts) if raw_ts else None
        except (TypeError, ValueError):
            order = None
        return DeliveryResult(
            delivered=True,
            message_ref=response.get("ts"),
            fallback_used=False,
            error=None,
            delivered_order=order,
        )


def signing_base_string(timestamp: str, body: bytes) -> bytes:
    """Build the string Slack signs.

    Postcondition: uses the exact received bytes; any re-serialization would
    change the signature and is a defect.
    """
    return f"{SIGNATURE_VERSION}:{timestamp}:".encode("utf-8") + body


# --- intent -> Slack method mapping ---------------------------------------

# Slack expresses all four protocol intents natively (block kit carries the
# action buttons), so `fallback_used` is always False on this platform; the
# documented capability-gap fallback lives in the Mattermost adapter, where
# block kit degrades to interactive attachments.
def _resolve_intent_kind(intent: ViewIntent) -> IntentKind:
    """Map a platform-neutral ViewIntent onto one of the four protocol intents.

    `intent.audience` is checked FIRST and picks the family: a PRIVATE
    audience only ever resolves to a private IntentKind (SEND_PRIVATE or
    PROMPT_WITH_ACTIONS), and a PUBLIC audience only ever resolves to a
    public one (POST_PUBLIC, UPDATE_PUBLIC, or PROMPT_WITH_ACTIONS) —
    regardless of what `intent.kind` claims. This means a mislabeled kind
    (e.g. kind="post_public" on a PRIVATE-audience intent) can never flip the
    family (req~q.security~1). An explicit IntentKind value on `intent.kind`
    still wins WITHIN that audience-correct family; otherwise the kind is
    derived from whether the surface is the in-place board or carries
    actions.
    """
    try:
        explicit = IntentKind(intent.kind)
    except ValueError:
        explicit = None

    if intent.audience is Audience.PRIVATE:
        if explicit in (IntentKind.SEND_PRIVATE, IntentKind.PROMPT_WITH_ACTIONS):
            return explicit
        return (
            IntentKind.PROMPT_WITH_ACTIONS
            if intent.actions
            else IntentKind.SEND_PRIVATE
        )
    # PUBLIC: the board is updated in place; a surface with actions prompts;
    # everything else is a fresh public post.
    if explicit in (
        IntentKind.UPDATE_PUBLIC,
        IntentKind.POST_PUBLIC,
        IntentKind.PROMPT_WITH_ACTIONS,
    ):
        return explicit
    if intent.kind == "board":
        return IntentKind.UPDATE_PUBLIC
    if intent.actions:
        return IntentKind.PROMPT_WITH_ACTIONS
    return IntentKind.POST_PUBLIC


def _pressed_message_text(request: InboundRequest) -> str:
    """The text of the message a block action was pressed on, or "".

    Slack echoes the whole message back in the interaction payload, so the
    prompt an append has to preserve is already in hand — no re-read, and
    nothing for the ack deadline to worry about.

    Total by construction: a slash command carries no `payload` at all, and a
    payload that is unparseable, messageless, or textless yields "" rather than
    raising. `acknowledge` must answer every shape, and an acknowledgement that
    failed because the message could not be recovered would cost the player
    their turn's confirmation to protect its formatting.
    """
    try:
        form = urllib.parse.parse_qs(request.body.decode("utf-8"),
                                     keep_blank_values=True)
        if "payload" not in form:
            return ""
        data = json.loads(form["payload"][0])
    except (AttributeError, ValueError, TypeError):
        # ValueError is both parse failures here: the body's UTF-8 decode and
        # the payload's JSON load each raise a subclass of it.
        return ""
    if not isinstance(data, dict):
        return ""
    return str((data.get("message") or {}).get("text") or "")


def _method_for(intent: ViewIntent) -> tuple[str, bool]:
    """Return the Slack Web API method and whether it is a private surface.

    `intent.audience` is checked FIRST, before `intent.kind` is consulted at
    all, so a mislabeled kind can never flip a private surface public
    (req~q.security~1).
    An UPDATE_PUBLIC intent needs a message to update: with no `message_ref`
    this is the game's FIRST board, so it posts and the caller records the id
    the response carries. Calling chat.update without a ts would simply fail.
    """
    if intent.audience is Audience.PRIVATE:
        return "chat.postEphemeral", True
    kind = _resolve_intent_kind(intent)
    if kind is IntentKind.UPDATE_PUBLIC and intent.message_ref:
        return "chat.update", False
    return "chat.postMessage", False


def _build_api_payload(method: str, intent: ViewIntent) -> dict:
    payload: dict[str, object] = {"channel": intent.channel_id, "text": intent.text}
    if method == "chat.postEphemeral" and intent.recipient_id:
        payload["user"] = intent.recipient_id
    if method == "chat.update" and intent.message_ref:
        payload["ts"] = intent.message_ref
    if intent.actions:
        payload["blocks"] = _actions_to_blocks(intent.text, intent.actions,
                                               intent.variant)
    return payload


def _build_response_url_payload(intent: ViewIntent) -> dict:
    response_type = "ephemeral" if intent.audience is Audience.PRIVATE else "in_channel"
    payload: dict[str, object] = {
        "response_type": response_type,
        "text": intent.text,
        "replace_original": False,
    }
    if intent.actions:
        payload["blocks"] = _actions_to_blocks(intent.text, intent.actions,
                                               intent.variant)
    return payload


def _actions_to_blocks(text: str, actions: tuple[str, ...],
                       variant: "Variant | None" = None) -> list[dict]:
    """Render play-action tokens as a block kit actions block with buttons.

    Each token ("play {rank}:{count}[:{wilds}]" / "pick {rank}" / "pass") is
    split into its (verb, value): the button's `action_id` carries the verb (so
    `_parse_action`'s startswith recovers it) plus the value appended to stay
    UNIQUE within the block (Slack rejects duplicate action_ids), and the button
    `value` carries the rank:count the parser reads back. A human label from
    `presentation.action_label` is the button text (req~ux.accessibility~1).

    A bare verb (`pass`, and both of `presentation.REVOLUTION_ACTIONS`) splits
    to an EMPTY value, and the `value` key is then OMITTED rather than sent as
    `""`. Block Kit documents `value` as an optional string, so absent is a
    valid button; an empty string is not, and Slack's block validator answers
    `invalid_blocks` where it expects a non-empty one. That rejection would be
    silent here — `_call` would return `DeliveryResult(delivered=False, …)` and
    the revolution prompt would simply never reach the holder — and no test in
    this repo can catch it, because every test injects a fake transport and so
    never exercises Slack's schema validation. Dropping the key costs nothing:
    `_parse_action` recovers all three of these verbs from `action_id` alone."""
    from .. import presentation

    elements = []
    for token in actions:
        verb, value = presentation.action_parts(token)
        action_id = f"{verb}:{value}" if value else verb
        element = {
            "type": "button",
            "text": {"type": "plain_text",
                      "text": presentation.action_label(token, variant)},
            "action_id": action_id,
        }
        if value:
            element["value"] = value
        elements.append(element)
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "actions", "elements": elements},
    ]


def _parse_action(action: dict) -> tuple[str, dict[str, str]]:
    """Decode a block action into a (verb, args) pair.

    A play button carries the proposed set in its value as ``rank:count`` (a
    wild count may follow as a third field); a pick button carries only the
    chosen rank; a pass button and either revolution button carry no value.
    """
    action_id = str(action.get("action_id", ""))
    value = str(action.get("value", ""))
    # Valueless verbs first: these are matched WHOLE rather than by prefix,
    # because `startswith` on a bare verb would also swallow any future verb
    # that happens to begin with the same letters.
    if action_id in ("declare_revolution", "decline_revolution"):
        return action_id, {}
    if action_id.startswith("play"):
        parts = value.split(":") if value else []
        args: dict[str, str] = {}
        if len(parts) >= 1 and parts[0]:
            args["rank"] = parts[0]
        if len(parts) >= 2 and parts[1]:
            args["count"] = parts[1]
        if len(parts) >= 3 and parts[2]:
            args["wilds"] = parts[2]
        return "play", args
    if action_id.startswith("tax"):
        # One rank per press (GD-018's free choice, a card at a time). The SEAT
        # comes from the actor in route, never from the button.
        return "tax", ({"rank": value} if value else {})
    if action_id.startswith("pick"):
        # The picker's first step: a rank only. The router answers it as a
        # read-only query that re-renders the prompt narrowed to that rank.
        return "pick", ({"rank": value} if value else {})
    if action_id.startswith("pass"):
        return "pass", {}
    raise ValueError(f"unsupported action: {action_id!r}")


# --- helpers ---------------------------------------------------------------

def _lower_headers(headers: dict[str, str]) -> dict[str, str]:
    """Case-insensitive header lookup: HTTP header names are not case sensitive."""
    return {k.lower(): v for k, v in headers.items()}


def _first(form: dict[str, list[str]], key: str) -> str:
    values = form.get(key)
    return values[0] if values else ""


def slack_own_team(token: str) -> str | None:
    """The workspace the configured `SLACK_BOT_TOKEN` belongs to, or None.

    `auth.test` is a plain bearer-token POST to the Web API, so it rides
    `_default_http_post` — the SAME transport every delivery uses. Two reasons
    that matters: a deployment has one outbound path to reason about, and a test
    that injects a recording transport sees this call too instead of the seam
    reaching around it to the network.

    Best-effort and never raising: an unreachable Slack at boot must not refuse
    startup, and an unresolvable team is the fail-closed None the caller treats
    as "this token serves no known workspace".
    """
    if not token:
        return None
    try:
        response = _default_http_post(
            f"{SLACK_API_BASE}/auth.test", token, {})
    except Exception as exc:
        from .. import telemetry
        telemetry.log_event("slack.auth_test_failed",
                            {"error": f"{type(exc).__name__}: {exc}"})
        return None
    team_id = response.get("team_id") if isinstance(response, dict) else None
    return str(team_id) if team_id else None


def _default_http_post(url: str, token: str, payload: dict) -> dict:
    """The real outbound transport: a bounded JSON POST to the Slack Web API.

    Pinned against a real local socket server (the deadline shapes), so the
    timeout behavior is exercised against production's wire shape, not a fake
    modeling it.
    """
    raw = _bounded_exchange(url, "POST", payload, token)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # A response_url POST answers with the literal body "ok", not JSON.
        return {"ok": raw.strip() == b"ok"}
