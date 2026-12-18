"""Mattermost adapter: slash commands and message actions in, REST API out.

# oft: impl -> req~dom.dalmuti4.adapter-mattermost~1

Shape: adapter-boundary. Same protocol as Slack, different platform truths:
token comparison instead of HMAC, and interactive attachments instead of
block kit. Mattermost types stop here; nothing above this module knows what a
message attachment is.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
from dataclasses import replace
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

from .. import commands
from ..contracts import (
    AppConfig,
    Audience,
    GameCommand,
    InboundRequest,
    ViewIntent,
)
from .protocol import DeliveryResult, IntentKind

MATTERMOST_API_PATH = "/api/v4/posts"
"""REST root for post creation and update. PUBLIC delivery POSTs here for a
game's FIRST board and PUTs to ``<root>/{post_id}`` to update that same post in
place afterwards (req~dom.dalmuti4.adapter-mattermost~1's "post update for the
in-place board"); PRIVATE delivery POSTs to ``<root>/ephemeral``. Tests inject a
fake transport so no request ever leaves the process."""

MATTERMOST_USERS_BY_IDS_PATH = "/api/v4/users/ids"
"""Bulk id->user lookup. Takes a JSON ARRAY of user ids and returns only the
users that exist, which is what makes the mention rewrite safe: an id-shaped
token that is not a user simply comes back absent and is left alone."""

_USER_ID_PATTERN = re.compile(r"\b[a-z0-9]{26}\b")
"""A Mattermost user id: 26 lower-case alphanumerics. Used to find the ids a
rendered board carries so they can be shown as @mentions.

Rewriting happens HERE and not in `presentation` for the same reason
attachments do: the renderer is platform-neutral and knows players only by the
opaque `actor_id` the adapter handed it, which on Mattermost IS the user id.
A board that printed those raw read `3mgxxc116bddzk55bxy49yw75e — 13 cards`,
which is unusable at a four-person table. Turning an id into a name is a
Mattermost display concern, and Mattermost types stop at this module."""

MATTERMOST_USERS_ME_PATH = "/api/v4/users/me"
"""Turns the bot token into an identity. The bot's own user id is needed to
name a direct channel, and nothing in configuration carries it."""

MATTERMOST_DIRECT_CHANNEL_PATH = "/api/v4/channels/direct"
"""Opens (or returns) the DM channel between two users. Takes a JSON ARRAY of
the two user ids, not an object — the one place this adapter sends a
non-dict body, and why the transport contract accepts a list."""

MAX_POST_MESSAGE_CHARS = 16383
"""Mattermost's default ``MaxPostSize``, enforced on PERSISTED posts. A longer
message is REFUSED outright (``model.post.is_valid.message_length.app_error``)
rather than truncated, so anything over this has to be split before it is sent.

Measured against a live server rather than assumed, because the two private
endpoints do NOT agree and the difference decides where splitting belongs:

  - ``POST /api/v4/posts`` — a 20,000-character body is REFUSED. This is the
    endpoint the DM fallback uses, so that path splits.
  - ``POST /api/v4/posts/ephemeral`` — the same body is ACCEPTED (201). An
    ephemeral post is never written to the posts table, so the length
    validation that guards persistence never runs on it. That path therefore
    does not split, and must not: chopping a rules digest into five ephemeral
    posts where one would do is a worse read for no benefit.

This is not a theoretical limit here: both vendored rules digests run to
~24-25 KB, half again over it. `presentation.render_rules` deliberately exempts
the digest from the interactive surfaces' character budget on the grounds that
"the platform's plain-text limit is well above" it — true of Slack, whose limit
is 40,000, and false of persisted Mattermost posts. Splitting is done at the
adapter, because the limit is Mattermost's and no other platform shares it."""

MATTERMOST_ACTIONS_PATH = "/mattermost/actions"
"""The route a rendered button POSTs its click to, as `http_api._ROUTES`
declares it. Named here because every button must carry its own callback URL:
Mattermost has no server-wide interactive-actions endpoint — the analogue of
Slack's single Interactivity Request URL does not exist — so the address is
per-button, built from `MattermostCredentials.public_base_url` plus this path.
A literal retyped into the renderer could drift from the route that serves it,
and the button would 404 with nothing failing anywhere else."""

EVENT_ID_PREFIX = "mm-"
"""Marks a derived idempotency key as Mattermost-originated. Mattermost carries
no single event id, so `to_command` derives a stable one (req~dom.dalmuti4.
repository~1's receipt dedup keys on it)."""

ACTION_SIGNATURE_FIELD = "sig"
"""Key under which a rendered button carries its HMAC inside `integration.
context`. `_parse_context` reads only `action` and `value`, so this extra key
never reaches a GameCommand's args."""

ACTION_SIGNATURE_VERSION = "mmv3"
"""Leads the signing base so the scheme can change without a rendered button
from the previous scheme validating under the new rule (the analogue of
Slack's `SIGNATURE_VERSION`).

mmv1 signed the action alone. mmv2 added the recipient and the channel, which
closed the impersonation path.

mmv3's full signed field set: `action`, `value`, `action_id`, `recipient_id`,
`ch` (the GAME channel — D-020 delivers private prompts as DMs, so the
callback envelope's own channel is the DM's, not the game's), `v` (the game
version) and `g` (the game id). `ch` closed the DM-channel gap. `v` rides the
command as `expected_version` (route refuses a stale same-game capability)
and `g` rides it as `GameCommand.game_id` (route's game-mismatch guard
refuses a button from a game that is no longer the channel's live one — a
rematch restarts versions at 1, so the version claim alone cannot catch a
cross-game replay). `g` also gives `_derive_action_event_id` an idempotency
key built from signed fields, since the field it used to use, `post_id`, is
unsigned and cannot be signed — the button is signed inside the payload that
CREATES the post, so `post_id` does not exist yet. Workspace id
is deliberately NOT signed: the adapter does not know it at render time
(credentials carry none, and one Mattermost server hosts many), so
`_action_to_command` simply drops it rather than trusting the callback
envelope's unsigned `team_id`.

`v` and `g` joined mmv3's field set WITHOUT a version bump, because mmv3 has
not shipped: this branch's action-capability-hardening series is still
assembling its field set before that first deploy, so there is no
already-shipped mmv3 button for a differently-signed one to be confused with.

BUMP THIS whenever the set of signed fields changes ONCE mmv3 has shipped.
`ch` joined mmv2's fields without a bump, which left two incompatible schemes
both calling themselves mmv2 — the precise failure this constant exists to
prevent for every scheme that ships."""

_ACK_LOOKUP_BUDGET_SECONDS = 2.0
"""How long an acknowledgement may wait on a username lookup, total.

The ack body IS the synchronous platform response, so its mention lookup runs
on a daemon worker the ack thread joins for this budget and then leaves.
A lookup that finishes in budget resolves the ids in THIS ack; one that does
not degrades this ONE ack to raw ids — the same shape a transport fault
produces on the delivery side — while the worker keeps running and warms the
cache for the next ack. The 2.0s budget sits comfortably inside Mattermost's
3.0s slash-command response window while giving cold-cache HTTPS lookups
sufficient time to complete over real network links.
"""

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
ephemeral-fallback cell. A hung Mattermost endpoint must FAIL the delivery
(an error the `_call` wrapper turns into delivered=False), never block the
request thread — an unbounded outbound call would delay the ack and
self-DoS the process (req~q.performance~1). It also keeps a first-board
claim comfortably inside the claim takeover window's render-plus-transport
assumption."""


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

# The transport contract mirrors Slack's, plus the one thing Mattermost needs
# and Slack does not: the HTTP METHOD. Slack expresses every call as a POST to a
# NAMED Web API method (chat.postMessage vs chat.update), so its transport never
# varies the verb; Mattermost distinguishes create from update by verb on the
# same resource (POST /api/v4/posts vs PUT /api/v4/posts/{post_id}), so the verb
# has to reach the transport. Given a fully-formed URL, a bearer token, a JSON
# payload, and the method, perform the request and return Mattermost's decoded
# response body as a dict (the created or updated post object, or an error
# object carrying ``status_code``). Injectable so the delivery path is tested
# without a network.
# `payload` is `dict | list` because `channels/direct` takes a JSON ARRAY of
# two user ids while every other call takes an object. Widening the annotation
# rather than adding a second transport keeps ONE injected seam, so a test that
# records outbound calls still sees all of them in one place.
HttpPost = Callable[[str, str, dict | list, str], dict]

# A second seam, for the one call that reads rather than writes: resolving the
# bot's own user id from its token. Separate from `HttpPost` because it carries
# no body and takes no method — folding it in would mean a POST transport with
# two dead parameters on every call.
HttpGet = Callable[[str, str], dict]


@dataclass(frozen=True)
class MattermostCredentials:
    """What the Mattermost adapter needs from configuration.

    Two tokens and two URLs, and no pair of them is interchangeable:

    - `webhook_token` is the slash-command token. It authenticates requests
      coming IN, and doubles as the HMAC key a rendered button's `context` is
      signed with.
    - `bot_token` is a bot access token. It authorizes calls going OUT, as
      ``Authorization: Bearer``.
    - `base_url` is the MATTERMOST SERVER — where outbound posts go.
    - `public_base_url` is THIS SERVICE — where a button click comes back to.

    Written out because the two collapses this dataclass has already suffered
    were both "these look like the same thing": `build_app` passed one config
    value as both tokens, and there was no field at all for our own host
    because `base_url` looked like it already meant it.
    """

    webhook_token: str
    bot_token: str
    base_url: str
    public_base_url: str


class MattermostAdapter:
    """Realizes the PlatformAdapter protocol against Mattermost."""

    def __init__(
        self,
        credentials: MattermostCredentials,
        config: AppConfig,
        http_post: HttpPost | None = None,
        http_get: HttpGet | None = None,
    ) -> None:
        """Hold credentials and configuration; open no connection here.

        Wired at Phase 5 so the composition root can construct this adapter and
        boot. `http_post` is the injectable outbound transport: it defaults to a
        real urllib POST against the Mattermost REST API, and a test supplies a
        fake that records calls and returns a canned post/error body so delivery
        is exercised without a network.
        """
        self.credentials = credentials
        self.config = config
        self._http_post: HttpPost = (
            http_post if http_post is not None else _default_http_post
        )
        self._http_get: HttpGet = (
            http_get if http_get is not None else _default_http_get
        )
        self._bot_id: str | None = None
        self._usernames: dict[str, str] = {}
        # ponytail: flat FIFO cap, 512 prompts ≈ a long game per channel; an
        # LRU is not worth it when presses follow posts within minutes.
        self._remembered_posts: dict[str, str] = {}
        self._remembered_posts_lock = threading.Lock()

    def verify(self, request: InboundRequest) -> bool:
        """Compare the request's token against the configured webhook token.

        Postcondition: constant-time comparison; a mismatch rejects before any
        game state is read (delegated to req~sec.authn~1).

        The two inbound shapes authenticate DIFFERENTLY, because Mattermost
        sends different things:

        - Slash commands and outgoing webhooks (form-encoded) carry the shared
          `token` in the body or an ``Authorization`` header, so token equality
          IS the authentication — there is no timestamp window.
        - Interactive message actions (JSON) carry NO token and no
          ``Authorization`` header. Mattermost posts back only `user_id`,
          `post_id`, `channel_id`, `team_id` and `context`. The single field it
          keeps confidential and echoes back verbatim is `context`, so the
          button carries its own HMAC signature there and verification
          recomputes it (`_verify_action_signature`).

        Dispatch is on body SHAPE, matching `to_command`, so neither shape can
        be authenticated by the other's rule: a form body can never satisfy the
        signature check, and a JSON body can never be waved through by pasting
        a bare token into it. Missing secret, missing token and missing/bad
        signature all fail closed. Comparisons are over BYTES, so a non-ASCII
        token simply mismatches rather than raising, keeping verify's
        never-raise/fail-closed contract intact.
        """
        secret = self.credentials.webhook_token
        if not secret:
            return False
        body = request.body or b""
        if body.lstrip()[:1] == b"{":
            return _verify_action_signature(body, secret)
        token = _extract_token(request)
        if not token:
            return False
        try:
            return hmac.compare_digest(token.encode("utf-8"),
                                       secret.encode("utf-8"))
        except ValueError:  # UnicodeEncodeError subclasses ValueError
            # A form/JSON string carrying a lone surrogate cannot be the
            # configured token; refused rather than raised.
            return False

    def to_command(self, request: InboundRequest) -> GameCommand:
        """Translate a slash command or message action into a GameCommand.

        Postcondition: `actor_id` comes from the verified payload's `user_id`,
        never a spoofable body field (req~sec.authn~1).
        Postcondition: `event_id` is derived from the post and action ids,
        because Mattermost supplies no single event identifier — the derivation
        is a pure function of stable payload fields, so a retry of the same
        interaction yields the SAME id and deduplicates (req~dom.dalmuti4.
        repository~1).
        Postcondition: an unrecognized payload shape raises ValueError, which
        the caller answers with an "unsupported action" reply.
        """
        body = request.body or b""
        # Interactive message actions POST a JSON object; slash commands and
        # outgoing webhooks POST form-encoded fields. Dispatch on the shape.
        if body.lstrip()[:1] == b"{":
            return self._action_to_command(body, request.platform)
        try:
            form = urllib.parse.parse_qs(
                body.decode("utf-8"), keep_blank_values=True
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("unsupported action: undecodable body") from exc
        return self._slash_to_command(form, request.platform)

    def _slash_to_command(
        self, form: dict[str, list[str]], platform: str
    ) -> GameCommand:
        command = _first(form, "command")
        text = _first(form, "text")
        user_id = _first(form, "user_id")
        channel_id = _first(form, "channel_id")
        team_id = _first(form, "team_id")
        post_id = _first(form, "post_id")
        trigger_id = _first(form, "trigger_id")
        # `trigger_id` is REQUIRED, not defaulted. A Mattermost slash carries no
        # `post_id`, so it is the only varying half of the derivation input:
        # without it the key was the hash of the literal command text, shared by
        # every verb, user and channel in the deployment. Fail closed, the way
        # every other refusal in this parser does.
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
            # variant — PR-047a puts the round limit at lobby creation, and
            # `commands.route` has parsed `args["round_limit"]` all along. The
            # round count is the first NON-FLAG token wherever the player put
            # it: reading only `tokens[2]` meant the flag-first order
            # (`create great-dalmuti manual-pass 10`) silently dropped the
            # count and dealt the 4-round default with nothing said — the
            # defect class D-019 was ratified to eliminate. Passed through
            # verbatim, including a non-numeric one: route()'s existing parse
            # is the single place that decides what a bad value means (D-019).
            extras = [t for t in tokens[2:] if t not in _CREATE_FLAGS]
            if extras:
                args["round_limit"] = extras[0]
            if len(extras) > 1:
                raise ValueError(
                    f"unsupported action: create takes <variant> [rounds] "
                    f"[flags...] — got extra {' '.join(extras[1:])!r}")
            # Flags are accepted in ANY position, because a player who omits
            # the round count should not have to learn that the flag moved.
            # Presence is the whole signal; route() checks only that the key
            # exists.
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
        # No single event id exists; derive a stable one so a resent slash
        # command maps to the same idempotency key. Both inputs are guaranteed
        # present by the guard above, so there is no fallback to collapse onto.
        event_id = _derive_event_id(post_id, trigger_id)
        return GameCommand(
            game_id="",
            channel_id=channel_id,
            # actor_id is the VERIFIED platform user id, never a body-supplied
            # field — req~sec.authn~1.
            actor_id=user_id,
            verb=verb,
            args=args,
            event_id=event_id,
            platform=platform,
        )

    def _action_to_command(self, body: bytes, platform: str) -> GameCommand:
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
            raise ValueError(
                "unsupported action: malformed action payload"
            ) from exc
        if not isinstance(data, dict):
            raise ValueError("unsupported action: action payload is not an object")
        user_id = data.get("user_id")
        channel_id = data.get("channel_id")
        post_id = data.get("post_id") or ""
        context = data.get("context")
        # `post_id` is REQUIRED as a completeness check on a well-formed
        # callback -- a real interactive-action POST always carries one, so
        # its absence means a malformed or hand-crafted request. It is no
        # longer what distinguishes one delivery from another for the
        # idempotency key: `post_id` is unsigned and attacker-controllable, so
        # deriving the key from it let a captured context replayed with a
        # mutated `post_id` mint a fresh key every time and bypass receipt
        # dedupe. See `_derive_action_event_id`, below, for what replaced it.
        if (
            not user_id
            or not channel_id
            or not post_id
            or not isinstance(context, dict)
            or not context
        ):
            raise ValueError("unsupported action: incomplete action payload")
        # The game channel is the SIGNED one. There is no fallback to the
        # envelope: `verify` has already refused any context without a
        # non-empty `ch`, so reaching here guarantees one, and a fallback
        # would reintroduce the unsigned-channel path verify just closed.
        channel_id = str(context[ACTION_CHANNEL_FIELD])
        # The GAME id, read the same way and for the same reason: `verify`
        # refuses a `g`-less or blank-`g` context (see
        # `_verify_action_signature`), so reaching here guarantees one. It
        # serves twice. First, the action idempotency key is keyed on it
        # INSTEAD OF `ch` -- a channel can host a SEQUENCE of games that each
        # restart at `game_version = 1`, so `(action_id, ch, recipient, v)`
        # collided across a rematch: same button, same channel, same player,
        # same early version, different game. `game_id` is a fresh
        # `uuid4().hex` minted per game (`commands.route`), so it cannot
        # collide that way. Second, it rides the command as
        # `GameCommand.game_id`, so `route`'s game-mismatch guard refuses a
        # button whose game is no longer the channel's live game. The
        # `expected_version` guard alone cannot: versions restart at 1 per
        # game, so a rematch reaches the OLD button's signed version and the
        # stale capability applies to the new game -- the exact rematch
        # collision the key fix above closed for dedup, reopened at
        # authorization time.
        game_id = str(context[ACTION_GAME_FIELD])
        verb, args = _parse_context(context)
        # Deliberately NO `workspace_id`. It would come from the callback
        # envelope's `team_id`, which is unsigned and attacker-controllable,
        # and it fed both the per-workspace rate limiter and the lazy
        # installation upsert — so a replayed action could vary it to evade the
        # limiter and to create installation rows.
        #
        # Nothing here needs it. The limiter falls back to `channel_id`, which
        # is the SIGNED game channel; self-install is skipped, which is correct
        # because an action targets a game that already exists and a game
        # cannot exist without its installation; and no action verb consumes a
        # workspace (only `create` does, and `create` never arrives from a
        # button). Signing one instead is not an option: the adapter does not
        # know the workspace at render time and a Mattermost server hosts many.
        action_id = str(context.get("id") or context.get("action") or "")
        # `post_id` is still REQUIRED — a callback without one is malformed —
        # but it is no longer part of the key. It is attacker-controllable and
        # unsigned, so deriving from it let a replay mint a fresh key at will.
        # `v` is read the same guarded way as `ch` and `g`: `verify` refuses a
        # `v`-less or blank-`v` context, so reaching here guarantees one, and
        # a soft default here would silently re-collapse every turn of one
        # game's given button onto a single key -- the same collapsed-key
        # failure a missing `post_id` used to cause on the slash path.
        claimed_version = str(context[ACTION_VERSION_FIELD])
        event_id = _derive_action_event_id(
            action_id, game_id, str(user_id), claimed_version)
        return GameCommand(
            game_id=game_id,
            channel_id=str(channel_id),
            actor_id=str(user_id),
            verb=verb,
            args=args,
            event_id=event_id,
            platform=platform,
            # The game version this button's capability was signed for --
            # `verify` guarantees a non-empty `v` reaches here (see above), so
            # a non-digit claim never reaches here — verify refuses it —
            # so the None branch is defense in depth for direct to_command
            # callers; `route` treats None as "no freshness claim", never
            # as version 0.
            expected_version=(int(claimed_version)
                              if claimed_version.isdecimal() else None),
        )

    def deliver(self, intent: ViewIntent) -> DeliveryResult:
        """Realize an intent through the Mattermost REST API.

        Postcondition: `intent.audience` is authoritative for public/private
        routing — a PRIVATE audience always resolves to a DIRECT MESSAGE or,
        failing that, an EPHEMERAL post, even if `intent.kind` is mislabeled as
        a public kind; only a PUBLIC audience creates/updates a channel post
        (delegated to req~q.security~1).
        Postcondition: an undeliverable private intent returns delivered=False
        and posts nothing publicly (delegated to req~q.security~1). The DM
        fallback does not weaken this: a direct message is addressed to the one
        recipient and is not a channel post, so the no-downgrade guarantee is
        intact — the fallback trades one PRIVATE channel for another, never
        private for public.
        Postcondition: an intent Mattermost cannot express natively as Slack's
        block kit does — one carrying interactive actions — is rendered through
        the documented interactive-attachments fallback and sets fallback_used,
        never dropped silently (delegated to req~q.compatibility~1).
        """
        # Player ids become @mentions ONCE, here, before any path branches.
        # This used to happen inside `_build_call`, which only the public and
        # ephemeral paths reach — so the board named people while a DM prompt
        # printed raw 26-character ids at the player. Reported from a live
        # game. Doing it at the top means the DM chunks and the interactive
        # ATTACHMENT text (which is where a prompt's words now live) get it too.
        # Cached per adapter, so this costs one lookup per unseen id.
        intent = replace(intent, text=self._with_mentions(intent.text))
        private = intent.audience is Audience.PRIVATE
        # Capability gap: Slack renders action buttons as native block kit;
        # Mattermost has no block kit, so any intent carrying actions is
        # realized through the documented interactive-attachments fallback and
        # reports it. A plain post expresses natively (fallback_used=False).
        fallback_used = bool(intent.actions)
        if private and not intent.recipient_id:
            # A private surface with no recipient cannot be delivered privately;
            # report failure rather than leaking it to a public channel.
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=False,
                error="private intent has no recipient",
            )
        if private:
            # DIRECT MESSAGE first, ephemeral only if that is refused (D-020).
            #
            # The order used to be the other way round, on the reasoning that an
            # ephemeral post "leaves no residue in a player's message history"
            # and was therefore the better surface wherever the permission
            # existed. That reasoning is now rejected. An ephemeral post is
            # never written to the posts table: it is pushed over the
            # recipient's websocket and exists only in that client's memory. So
            # a player who reloads, switches device, or is simply logged out
            # when it arrives LOSES THEIR TURN PROMPT — with it their hand and
            # their buttons — and the only healing paths are the 24h reminder
            # or the next commit by somebody else. For a turn-based game whose
            # prompt IS the interface, tidiness does not buy that.
            #
            # A DM persists, is readable on any device, and can be scrolled
            # back to. Ephemeral survives as the fallback because a DM is not
            # always possible (a server policy can restrict direct messages),
            # and because it keeps the no-downgrade guarantee: both surfaces are
            # PRIVATE, so a failure never reaches for a channel post.
            result = self._deliver_direct(intent, fallback_used)
            if result.delivered:
                return result
            return self._deliver_ephemeral(intent, fallback_used, result)
        url, payload, http_method = self._build_call(intent, private)
        # The method is chosen up front from `intent.audience`. There is no
        # retry/downgrade branch below, so a private delivery that fails is
        # reported delivered=False and is never re-attempted through a public
        # post — the no-downgrade guarantee is structural (req~q.security~1).
        return self._call(url, payload, fallback_used, http_method)

    def acknowledge(self, request: InboundRequest, text: str,
                    *, decided: bool = True) -> bytes:
        """Return Mattermost's immediate acknowledgement body, carrying `text`.

        Postcondition: returns without doing any game processing. Mention
        resolution may perform ONE `/users/ids` lookup, bounded to
        `_ACK_LOOKUP_BUDGET_SECONDS` (`_with_mentions`), and a warm cache
        costs no call at all; the pressed post's text comes from the
        remembered-posts cache (`_pressed_post_text`, action shape only,
        because Mattermost's action callback carries the post id and none of
        its content). A post this process never wrote quotes nothing.
        `text` itself has already been decided by the caller
        (`http_api._ack_reply`) before this runs; nothing here computes game
        state (delegated to req~q.performance~1).
        Postcondition: a platform user id reaches the player only when the
        lookup that names it cannot complete inside the budget — the same
        transport-fault degradation `deliver` documents, never a cache state.
        The renderers emit the opaque `actor_id` they were handed, and this is
        the second of the two places that turns one into an @mention — the
        first being `deliver`, which a synchronous slash response never enters.
        Postcondition: only a DECIDED outcome builds the `update` that retires
        the pressed post's controls
        (`decided`, delegated to req~dom.dalmuti4.adapter-interface~1's
        acknowledge contract on ct.inbound-request/ct.view-intent). An undecided ack answers `ephemeral_text` alone —
        nothing committed, the buttons stay live, and the player's retry is
        the button they just pressed.
        """
        # Player ids become @mentions here for the same reason `deliver` does it
        # at ITS top, and this is the OTHER place rendered text reaches a
        # player. `presentation` leaves platform ids in its output on purpose
        # (it knows players only by the opaque `actor_id` it was handed), so a
        # summary-bearing ack — `status` — printed 26-character ids at the
        # player while the board named them. Reported from a live game: the
        # slash response returns synchronously and never enters `deliver`.
        #
        # The lookup runs under `_ACK_LOOKUP_BUDGET_SECONDS`: the cache holds
        # every id an earlier surface resolved and costs nothing, and a cold
        # cache — the state every restart leaves behind, which used to answer
        # a first `status` with raw ids — gets one bounded round trip instead
        # of staying broken until the next delivery. A lookup that cannot
        # finish in budget releases the ack on time and leaves its ids raw
        # for this one response (req~q.performance~1).
        text = self._with_mentions(text,
                                   lookup_budget=_ACK_LOOKUP_BUDGET_SECONDS)
        # TWO shapes, because Mattermost reads two different envelopes — and
        # dispatch is on body SHAPE, exactly as `verify` and `to_command`
        # already dispatch (a JSON body is an interactive action, a form body
        # is a slash command).
        #
        # An INTERACTIVE ACTION reads `ephemeral_text` (a note to the clicker)
        # and `update` (a rewrite of the post the button sits on). It ignores
        # `response_type`/`text` entirely — so returning the slash shape here
        # meant a player clicked a button, the turn was applied, and they saw
        # NOTHING: their spent prompt sat there with its buttons intact.
        # Reported from a live playtest, not inferred.
        #
        # The `update` clears `attachments`, which is what retires the spent
        # prompt's controls. Leaving them would offer a player buttons for a
        # turn that is over — the same "controls that exist only to deny you"
        # defect the off-turn prompt had, arriving by a different route.
        # An UNDECIDED ack omits it entirely: no decision means no turn is
        # over, and rewriting the post would clear buttons that are still
        # live (the protocol member's `decided` contract).
        if (request.body or b"").lstrip()[:1] == b"{":
            if not decided:
                return json.dumps({"ephemeral_text": text}).encode("utf-8")
            original = self._pressed_post_text(request)
            appended = f"{original}\n{text}" if original else text
            # The words stay in the ATTACHMENT they were delivered in, so the
            # edited post renders exactly as it did with one line more; the
            # attachment carries no `actions`, which is what retires the spent
            # prompt's controls.
            return json.dumps({
                "ephemeral_text": text,
                "update": {"message": "",
                           "props": {"attachments": [{"text": appended}]}},
            }).encode("utf-8")
        # Mattermost's slash-command response contract mirrors Slack's:
        # `response_type` plus the ephemeral `text` shown to the acting user.
        # Building it here — rather than in `http_api._ack_reply` — is what
        # makes this member the actual mechanism req~dom.dalmuti4.
        # adapter-slack~1's obstacle names for this platform too, and keeps
        # both platforms' acks identical (req~q.compatibility~1).
        return json.dumps({"response_type": "ephemeral", "text": text}).encode("utf-8")

    def is_interaction(self, request: InboundRequest) -> bool:
        """A Mattermost interactive action arrives as a JSON body; a slash
        command as a form body. Never raises: an unparseable body is a typed
        command, not a crash — matching the shape `acknowledge` already
        dispatches on."""
        return (request.body or b"").lstrip()[:1] == b"{"

    def rewrite_spent_prompt(self, message_ref: str,
                              text: str) -> DeliveryResult:
        """Rewrite a player's spent DM prompt post with `text`, clearing its
        controls.

        The retirement a button press gets via the interaction `update`
        field, taken for a TYPED play/pass/tax that has no interaction
        response of its own. One PUT to ``/api/v4/posts/{message_ref}`` with
        the prompt's own text plus the outcome line in an attachment that
        carries no `actions` — the same shape `acknowledge`'s `update`
        builds, so a spent prompt loses its buttons exactly as a pressed one
        does. `text` is @mention-resolved here, the one place rendered text
        reaches a player.

        Postcondition: best-effort. A transport fault or a gone post reports
        `delivered=False` and never raises; the caller's durable DM outcome
        line still carries the record, and the caller forgets a gone post so
        the next delivered prompt re-establishes the row.
        """
        text = self._with_mentions(text)
        base = self.credentials.base_url.rstrip("/")
        url = f"{base}{MATTERMOST_API_PATH}/{message_ref}"
        payload = {
            "id": message_ref,
            "message": "",
            "props": {"attachments": [{"text": text}]},
        }
        return self._call(url, payload, False, "PUT")

    def _pressed_post_text(self, request: InboundRequest) -> str:
        """The text the post a button sits on currently shows, or "".

        Mattermost's action callback carries the post ID and nothing of its
        content, so the prompt an append must preserve comes from the
        remembered-posts cache — populated by this adapter's own POST/PUT when
        the post was written, the one source that needs no platform call.
        Re-RENDERING it from game state is not an option: by the time this
        runs the turn has been applied, so a fresh render would describe the
        table AFTER the play — the one thing a record of what you were acting
        on must not do.

        A cache miss — a post written before a process restart or by another
        replica — answers "": the update then carries the outcome line alone.
        Losing the quoted context is bad; spending the synchronous ack body
        on a platform round trip, or losing the acknowledgement, or leaving a
        spent prompt clickable, is worse.
        """
        try:
            post_id = str(json.loads(request.body or b"{}").get("post_id") or "")
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError,
                AttributeError):
            return ""
        return self._remembered_posts.get(post_id, "")

    def _build_call(self, intent: ViewIntent,
                    private: bool) -> tuple[str, dict, str]:
        """Choose the REST endpoint, HTTP method and body from the
        audience-authoritative routing decision already made by `deliver`.

        A PUBLIC intent that updates the in-place board — one whose kind
        resolves to UPDATE_PUBLIC AND which carries the `message_ref` of an
        already-posted board — is realized as ``PUT
        {base}/api/v4/posts/{message_ref}``; everything else is a fresh
        ``POST``. That is req~dom.dalmuti4.adapter-mattermost~1's "post update
        for the in-place board", and it is the SAME no-ref->post /
        ref->update rule `slack._method_for` applies, so the public board is
        one message per game on both platforms instead of a new post per
        committed turn here.

        Mattermost's update body repeats the post id (``id``): the call fails
        without it even though it is already in the path. It also treats an
        omitted updatable field as BLANK rather than unchanged, which is
        exactly right for this caller — every board render is a complete
        replacement of the message, never a patch — so no PATCH endpoint is
        needed. `channel_id` is not an updatable field and is therefore absent
        from the update body; the post cannot move channels.
        """
        base = self.credentials.base_url.rstrip("/")
        # Player ids become @mentions before anything is sent, so the board
        # names people instead of printing 26-character opaque ids.
        # Already mentioned by `deliver` before it branched here.
        message = intent.text
        props: dict[str, object] | None = None
        if intent.actions:
            props = {"attachments": _actions_to_attachments(
                intent, self.credentials.webhook_token,
                self.credentials.public_base_url)}
        if private:
            post: dict[str, object] = {
                "channel_id": intent.channel_id,
                "message": message,
            }
            if props is not None:
                # The attachment already carries `intent.text`, and Mattermost
                # renders BOTH the post message and the attachment — so leaving
                # the message set printed every turn prompt TWICE. Reported from
                # a live playtest. The attachment is the one that must keep the
                # text: it is what the buttons hang off, and the schema gate
                # requires a non-empty `attachment.text`.
                post["message"] = ""
                post["props"] = props
            payload: dict[str, object] = {
                "user_id": intent.recipient_id,
                "post": post,
            }
            return f"{base}{MATTERMOST_API_PATH}/ephemeral", payload, "POST"
        if _updates_in_place(intent):
            post_id = str(intent.message_ref)
            payload = {"id": post_id, "message": message}
            if props is not None:
                payload["props"] = props
            return f"{base}{MATTERMOST_API_PATH}/{post_id}", payload, "PUT"
        payload = {"channel_id": intent.channel_id, "message": message}
        if props is not None:
            payload["props"] = props
        return f"{base}{MATTERMOST_API_PATH}", payload, "POST"

    def _with_mentions(self, text: str, *,
                       lookup_budget: float | None = None) -> str:
        """Replace Mattermost user ids in `text` with @mentions.

        Postcondition: an id the server does not resolve is left EXACTLY as it
        was, so a false positive from the id-shaped pattern degrades to today's
        behaviour rather than mangling the board.
        Postcondition: never raises and never blocks delivery — a failed lookup
        returns the original text. A board with raw ids is bad; no board at all
        is worse.
        Postcondition: only a SUCCESSFUL lookup writes the cache, hits and
        misses alike. A transport fault or a non-list body caches NOTHING, so
        one transient failure never pins a real user's id as a permanent miss —
        the next render retries (the same policy `_bot_user_id` applies to the
        identity lookup).
        Postcondition: `lookup_budget` bounds the lookup this call may make.
        `None` (every delivered surface) waits out the transport's own
        deadline. A number (the synchronous ack path) runs the lookup on a
        daemon worker and joins it for at most that long — a worker still
        running at the budget keeps the cache warming in the background, but
        the caller's thread returns on time with whatever the cache holds,
        leaving the still-unresolved ids raw for this one rendering.
        """
        unresolved = {
            candidate for candidate in set(_USER_ID_PATTERN.findall(text))
            if candidate not in self._usernames
        }
        if unresolved:
            if lookup_budget is None:
                self._lookup_usernames(unresolved)
            else:
                self._lookup_usernames_within(unresolved, lookup_budget)
        from .. import presentation

        # The spliced mention is the one place PLATFORM-CONTROLLED text (a
        # username the server handed back) enters a rendered message, and
        # Mattermost reserves the broadcast usernames — but a reservation is
        # the platform's behaviour, not this repo's invariant, so the splice
        # neutralizes broadcast words itself rather than trusting it.
        return _USER_ID_PATTERN.sub(
            lambda m: presentation.escape_for_platform(
                f"@{self._usernames[m.group(0)]}", "mattermost")
            if self._usernames.get(m.group(0)) else m.group(0),
            text)

    def _lookup_usernames(self, unresolved: set[str]) -> None:
        """Resolve id-shaped candidates via `/users/ids`, caching behind a
        SUCCESSFUL reply only.

        Hits and misses alike are cached on success, so an id-shaped token
        that is not a user is looked up once per process rather than on every
        board render. A transport fault or a non-list body caches NOTHING —
        the never-cache-a-failure rule `_bot_user_id` also enforces — so one
        transient failure never pins a real user's id as a permanent miss.
        """
        try:
            users = self._http_post(
                f"{self.credentials.base_url.rstrip('/')}"
                f"{MATTERMOST_USERS_BY_IDS_PATH}",
                self.credentials.bot_token, sorted(unresolved), "POST")
        except Exception:
            return
        if not isinstance(users, list):
            return
        for user in users:
            if isinstance(user, dict) and user.get("id"):
                self._usernames[str(user["id"])] = str(
                    user.get("username") or "")
        for candidate in unresolved:
            self._usernames.setdefault(candidate, "")

    def _lookup_usernames_within(self, unresolved: set[str],
                                 budget: float) -> None:
        """`_lookup_usernames` bounded to `budget` seconds for the caller.

        The lookup runs on a daemon worker the caller joins for the budget and
        then leaves, the same shape `_bounded_exchange` uses for phases a
        socket close cannot wake: the worker finishes on its own schedule and
        writes the cache whenever it lands, so a lookup outpaced by the budget
        still warms the next rendering. The cache writes are single dict
        operations, safe to race against this thread's reads under the GIL —
        the worst case is an entry that lands one rendering late.
        """
        done = threading.Event()

        def _run() -> None:
            try:
                self._lookup_usernames(unresolved)
            finally:
                done.set()

        threading.Thread(target=_run, daemon=True).start()
        done.wait(budget)

    def _bot_user_id(self) -> str:
        """This bot's own user id, fetched once and remembered.

        A direct channel is named by the PAIR of users in it, so the bot has to
        know its own id before it can open one. Nothing in configuration
        carries it — the bot token is opaque — so it is resolved from
        ``/api/v4/users/me``, which is the one call that turns a token into an
        identity. Cached because it never changes for a given token, and a
        lookup per private delivery would double the request count of every
        turn prompt in the game.

        Returns "" if the lookup fails, which makes `_deliver_direct` report a
        failed delivery rather than raise — verify/deliver never raise.
        """
        # Only a SUCCESSFUL lookup is cached. Caching the failure would pin
        # `""` for the process's lifetime, and every later private delivery
        # would skip the direct-DM path and fall back to ephemeral — which
        # records no prompt row — so one transient identity fault would
        # downgrade every prompt in every game until a restart. A failure
        # answers `""` (never raises) and is retried on the next delivery.
        if self._bot_id is None:
            try:
                me = self._http_get(
                    f"{self.credentials.base_url.rstrip('/')}{MATTERMOST_USERS_ME_PATH}",
                    self.credentials.bot_token)
                if isinstance(me, dict) and me.get("id"):
                    self._bot_id = str(me["id"])
            except Exception:  # never cache a failure; retried next time
                return ""  # THIS call answers empty; the next retries
        # `or ""` keeps the declared -> str: a success-shaped reply that
        # carries no id leaves `_bot_id` None, and callers are falsy-safe.
        return self._bot_id or ""

    def _deliver_ephemeral(self, intent: ViewIntent, fallback_used: bool,
                           direct: DeliveryResult) -> DeliveryResult:
        """Deliver a private intent as an EPHEMERAL post — the fallback (D-020).

        Reached only when a direct message could not be delivered, which a
        server policy restricting DMs can cause. Both surfaces are private, so
        this is a fallback from one private channel to another and never
        downgrades toward a public post.

        Mattermost restricts `POST /api/v4/posts/ephemeral` to SYSTEM ADMINS, so
        on a deployment whose bot is not an admin this fallback fails too — and
        that is the honest outcome, reported rather than hidden. The DM failure
        is carried into the error string so an operator sees the real cause
        rather than only this call's own symptom.
        """
        url, payload, http_method = self._build_call(intent, private=True)
        result = self._call(url, payload, fallback_used, http_method)
        if result.delivered:
            # The ephemeral reply's `id` names a post that is NOT written to
            # the posts table (D-020's whole reason for preferring DMs), so it
            # is not a rewritable message: stripped here so the caller records
            # no prompt row against it. A recorded ref would cost every later
            # typed turn one guaranteed failed rewrite before the gone-post
            # cleanup fired, and the stamp is stripped with it — an unpersisted
            # post owns no delivery-order token.
            return DeliveryResult(
                delivered=True, message_ref=None,
                fallback_used=result.fallback_used, error=None,
                delivered_order=None)
        return DeliveryResult(
            delivered=False, message_ref=None, fallback_used=fallback_used,
            error=f"direct message refused ({direct.error}); "
                  f"ephemeral refused: {result.error}")

    def _deliver_direct(self, intent: ViewIntent,
                        fallback_used: bool) -> DeliveryResult:
        """Deliver a private intent as a direct message — the PRIMARY surface.

        Two calls: open (or re-open — the endpoint is idempotent and returns
        the existing channel) the DM channel between the bot and the recipient,
        then post into it. `channels/direct` takes a JSON ARRAY of the two user
        ids rather than an object, which is why the transport contract accepts
        a list payload as well as a dict.

        Primary rather than fallback since D-020: an ephemeral post is never
        written to the posts table, so a player who reloads or changes device
        loses their turn prompt, hand and buttons. A DM persists.
        """
        bot_id = self._bot_user_id()
        if not bot_id:
            return DeliveryResult(
                delivered=False, message_ref=None, fallback_used=fallback_used,
                error="could not identify the bot to open a direct message")
        base = self.credentials.base_url.rstrip("/")
        try:
            channel = self._http_post(
                f"{base}{MATTERMOST_DIRECT_CHANNEL_PATH}",
                self.credentials.bot_token,
                [bot_id, str(intent.recipient_id)], "POST")
        except Exception as exc:
            return DeliveryResult(
                delivered=False, message_ref=None, fallback_used=fallback_used,
                error=f"direct channel transport error: {exc}")
        if not isinstance(channel, dict) or _is_error_response(channel):
            return DeliveryResult(
                delivered=False, message_ref=None, fallback_used=fallback_used,
                error=f"direct channel refused: {_error_of(channel)}")
        # A success-shaped body still has to NAME the channel: the post below
        # is keyed by `channel_id`, so an id-less body would send the prompt
        # to None — a guaranteed-refused detour that reports a failed DM only
        # after a wasted platform call. The refusal happens here, at the
        # platform-response boundary, and the caller takes the ephemeral
        # fallback directly.
        channel_id = str(channel.get("id") or "")
        if not channel_id:
            return DeliveryResult(
                delivered=False, message_ref=None, fallback_used=fallback_used,
                error="direct channel reply carried no channel id")
        # An over-long message is REFUSED by Mattermost, so a 24 KB rules
        # digest has to go as several posts. The buttons (if any) ride the
        # LAST chunk, so a player never sees controls above the text they
        # belong to.
        chunks = split_for_post_limit(intent.text)
        url = f"{base}{MATTERMOST_API_PATH}"
        result = DeliveryResult(delivered=False, message_ref=None,
                                fallback_used=fallback_used,
                                error="nothing to deliver")
        for index, chunk in enumerate(chunks):
            post: dict[str, object] = {"channel_id": channel_id,
                                       "message": chunk}
            if intent.actions and index == len(chunks) - 1:
                # The attachment carries `intent.text` and Mattermost renders
                # the post message AND the attachment, so leaving both set
                # printed every turn prompt twice (reported from a live
                # playtest). Blank the message on the chunk that carries the
                # buttons; the attachment is what the buttons hang off and what
                # the schema gate requires non-empty text on.
                #
                # Only the LAST chunk is blanked. An oversized private intent is
                # split across several posts and the earlier chunks are the only
                # copy of their own text — blanking those would delete content.
                # A multi-chunk ACTIONABLE intent does not arise today (only the
                # rules digest splits, and it carries no actions), but the guard
                # is written so it stays correct if one ever does.
                post["message"] = "" if len(chunks) == 1 else chunk
                post["props"] = {"attachments": _actions_to_attachments(
                    intent, self.credentials.webhook_token,
                    self.credentials.public_base_url)}
            result = self._call(url, post, fallback_used, "POST")
            if not result.delivered:
                # Report the first failure rather than pressing on: a partial
                # digest that stops mid-clause with no error is worse than a
                # reported failure the caller can retry.
                return result
        return result

    def _call(self, url: str, payload: dict | list, fallback_used: bool,
              http_method: str = "POST") -> DeliveryResult:
        """Perform the chosen request via the injected transport and map
        Mattermost's reply to a result, preserving the capability-gap
        `fallback_used` flag.

        The single call site above has already chosen the endpoint and the
        method; this helper only performs it and reports the outcome, so a
        failure is never silently swallowed and never retried elsewhere.

        Contract: a post create or update whose downstream lifecycle keys on
        the platform ref (the prompt row, the in-place board) is DELIVERED
        only when the reply names THIS platform's identity field — `id`.
        `ts` is Slack's field, and it is never accepted here: a recorded
        Slack token as a Mattermost post id buys a rewrite that can never
        succeed. The ephemeral endpoint is the one exemption — its reply
        names no rewritable post and `_deliver_ephemeral` strips the ref, so
        any non-error body delivers.
        """
        try:
            response = self._http_post(url, self.credentials.bot_token, payload,
                                       http_method)
        except Exception as exc:  # transport/network failure is a delivery failure
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=fallback_used,
                error=f"transport error: {exc}",
            )
        if not isinstance(response, dict) or _is_error_response(response):
            # For a private intent this is the terminal outcome: withheld, never
            # downgraded to a public post.
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=fallback_used,
                error=_error_of(response),
            )
        # Fail closed before anything is recorded: an id-less post reply
        # names no post this adapter could ever update or rewrite, and a
        # `delivered=True` with a null ref would silently skip the prompt-row
        # and board-row saves that key on it.
        post_id = str(response.get("id") or "")
        if not post_id and not url.endswith(
                f"{MATTERMOST_API_PATH}/ephemeral"):
            return DeliveryResult(
                delivered=False,
                message_ref=None,
                fallback_used=fallback_used,
                error="post reply carried no Mattermost post id",
            )
        self._remember_post(payload, response)
        # `create_at` is the Mattermost server's own epoch-ms stamp for the
        # created post — the shared delivery clock, immune to this process's
        # (or a sibling replica's) local skew. Normalised to epoch SECONDS so
        # the ordering column holds one scale everywhere: Slack's `ts` is
        # seconds, the no-timestamp fallback is a local seconds clock, and a
        # mixed-scale pair would make a milliseconds stamp beat every seconds
        # stamp regardless of real delivery order. Absent on replies that are
        # not posts (a channel-open), which delivers no prompt and records no
        # row.
        raw_order = response.get("create_at")
        order = (float(raw_order) / 1000.0
                 if isinstance(raw_order, (int, float)) and raw_order
                 else None)
        return DeliveryResult(
            delivered=True,
            message_ref=post_id or None,
            fallback_used=fallback_used,
            error=None,
            delivered_order=order,
        )

    def _remember_post(self, payload: dict | list,
                       response: dict) -> None:
        """Remember the text of a post this adapter just wrote, keyed by id.

        A button press arrives naming only a post id, and `acknowledge` must
        answer without a platform call, so the words a press appends to are
        captured at the moment this adapter is the one writing them — the
        payload already holds exactly what `_pressed_post_text` needs. The
        channel-open never passes through `_call`, so no non-post reply is
        ever remembered.
        """
        if not isinstance(payload, dict):
            return
        post_id = str(response.get("id") or payload.get("id") or "")
        if not post_id:
            return
        text = ""
        for attachment in ((payload.get("props") or {}).get("attachments")
                           or ()):
            text = str((attachment or {}).get("text") or "")
            if text:
                break
        if not text:
            text = str(payload.get("message") or "")
        if not text:
            return
        # The server is a ThreadingHTTPServer: two concurrent posts at the
        # cap would otherwise evict the same oldest key and the second pop
        # would raise KeyError in a request thread.
        with self._remembered_posts_lock:
            if len(self._remembered_posts) >= 512:
                self._remembered_posts.pop(next(iter(self._remembered_posts)))
            self._remembered_posts[post_id] = text


def _updates_in_place(intent: ViewIntent) -> bool:
    """Whether a PUBLIC intent replaces an already-posted message.

    The exact mirror of `slack._method_for`'s rule, restated for Mattermost's
    REST shape. `intent.audience` is checked FIRST, before `intent.kind` is
    consulted at all, so a mislabeled kind can never turn a private surface
    into a public post edit (req~q.security~1) — and `deliver` has already
    routed every PRIVATE intent to the ephemeral endpoint before this is
    reached, so the audience check here is defence in depth rather than the
    only guard.

    An update needs a message to update: with no `message_ref` this is the
    game's FIRST board, so it is posted and the caller records the id the
    response carries. Slack resolves the kind through
    `slack._resolve_intent_kind`, whose PUBLIC branch yields UPDATE_PUBLIC for
    exactly two kind values — the explicit "update_public" and the board's own
    "board" — which is why those two, and only those two, are named here.
    """
    return (intent.audience is Audience.PUBLIC
            and bool(intent.message_ref)
            and intent.kind in (IntentKind.UPDATE_PUBLIC.value, "board"))


def _derive_event_id(post_id: str, action_id: str) -> str:
    """Derive a stable idempotency key from a post id and an action id.

    Postcondition: pure function of its inputs, so a retry of the same
    interaction — identical post id and action id — yields the identical id,
    which is what lets the receipt store deduplicate (req~dom.dalmuti4.
    repository~1). Volatile fields (timestamps, per-delivery nonces) are never
    part of the input.
    """
    raw = f"{post_id}\x1f{action_id}".encode("utf-8")
    return EVENT_ID_PREFIX + hashlib.sha256(raw).hexdigest()[:32]


def _derive_action_event_id(action_id: str, game_id: str,
                            recipient_id: str, game_version: str) -> str:
    """The idempotency key for one interactive action, from SIGNED fields only.

    Deliberately excludes `post_id`, which the old derivation used and which is
    NOT covered by the signature: one captured context replayed with a mutated
    `post_id` minted a fresh key every time and bypassed the receipt check.
    `post_id` cannot be signed — the button is signed inside the payload that
    creates the post — so the fix is to stop depending on it.

    Keyed on `game_id`, NOT `channel_id`. The first cut of this fix (keying on
    `channel_id` instead) still collided: a channel can host a SEQUENCE of
    games -- a rematch restarts at `game_version = 1`, and a `pass` button's
    `action_id` is the constant `"pass"` on every prompt regardless of which
    game rendered it -- so `(action_id, channel_id, recipient_id,
    game_version)` was byte-identical for a rematch's first `pass` and the
    previous game's. The second game's click then hit the first game's
    receipt: `route()` short-circuited, the player saw a SUCCESS ack, and the
    turn was never applied. `game_id` is a fresh `uuid4().hex` minted per game
    (`commands.route`), so it is unique across that sequence where the channel
    is not. `channel_id` stays signed and stays what `_action_to_command`
    routes on; it plays no part in this key.

    `game_version` supplies the per-turn uniqueness WITHIN one game: the same
    button re-rendered next turn derives a different key, while the same
    button clicked twice derives the same one.
    """
    raw = "\x1f".join(
        (action_id, game_id, recipient_id, game_version)).encode("utf-8")
    return EVENT_ID_PREFIX + hashlib.sha256(raw).hexdigest()[:32]


def _parse_context(context: dict) -> tuple[str, dict[str, str]]:
    """Decode an interactive action's `context` into a (verb, args) pair.

    A play button carries the proposed set in its value as ``rank:count`` (a
    wild count may follow as a third field); a pick button carries only the
    chosen rank; a pass button and either revolution button carry no value.
    """
    action = str(context.get("action", ""))
    value = str(context.get("value", ""))
    if action == "play":
        parts = value.split(":") if value else []
        args: dict[str, str] = {}
        if len(parts) >= 1 and parts[0]:
            args["rank"] = parts[0]
        if len(parts) >= 2 and parts[1]:
            args["count"] = parts[1]
        if len(parts) >= 3 and parts[2]:
            args["wilds"] = parts[2]
        return "play", args
    if action == "pick":
        return "pick", ({"rank": value} if value else {})
    if action == "tax":
        # One rank per press (GD-018's free choice, taken a card at a time), so
        # the value is a bare rank exactly like `pick`. The SEAT is filled in by
        # route from the actor, never trusted from the button.
        return "tax", ({"rank": value} if value else {})
    if action in ("pass", "declare_revolution", "decline_revolution"):
        return action, {}
    raise ValueError(f"unsupported action: {action!r}")


# --- intent -> Mattermost rendering ---------------------------------------

def _button_id(verb: str, value: str) -> str:
    """A per-button id in the only charset Mattermost permits.

    The reference is explicit: "id in the actions array may only consist of
    letters and numbers, no other characters are allowed." The obvious
    `f"{verb}:{value}"` violates it twice over — the colons, and the underscore
    in `declare_revolution` / `decline_revolution` — so every button this
    adapter rendered carried an illegal id. Legal Python, illegal Mattermost,
    and invisible to every test here because they all inject a fake transport
    and so never reach Mattermost's own validator.

    Postcondition: the result is `[A-Za-z0-9]+`, and distinct inputs give
    distinct results. The separator is a LETTER and every `value` component is
    a decimal number (rank, count, wilds — `presentation.action_parts` emits
    nothing else), so the join is unambiguous: `play`+`5:21` yields `playx5x21`
    and `play`+`52:1` yields `playx52x1`, which cannot be confused. Verbs
    survive underscore removal distinctly (`declarerevolution` vs
    `declinerevolution`).
    Postcondition: the verb still leads, so an id remains readable in a log and
    `id.startswith("play")` still classifies a button.
    """
    parts = [verb.replace("_", "")]
    parts.extend(part for part in value.split(":") if part)
    return "x".join(parts)


def _actions_to_attachments(intent: ViewIntent, secret: str,
                            public_base_url: str) -> list[dict]:
    """Render play-action tokens as Mattermost interactive-message attachments.

    The documented fallback for Slack's block kit: each token is split into its
    (verb, value); the integration `context` carries {action: verb, value:
    rank:count, id: the button's own id} exactly as `_parse_context` and
    `_action_to_command` read it back, the button `id` is unique and
    alphanumeric (`_button_id`), and `name` is the human label
    (req~ux.accessibility~1)."""
    from .. import presentation

    if intent.audience is not Audience.PRIVATE and intent.actions:
        # Every button is signed with its recipient, and verification accepts
        # exactly that one form, so a public button could be rendered and then
        # never pressed. Refuse here, where the mistake is, rather than at the
        # click. If public buttons are ever genuinely wanted, they need an
        # explicit signed audience claim and a decision about which verbs they
        # may invoke — not a silent empty-recipient accept path.
        raise ValueError(
            "public intent carrying actions: buttons are signed per recipient "
            "and a public button could never be verified")

    # Each button carries its OWN callback URL. Mattermost has no server-wide
    # interactive-actions endpoint to fall back on, so this is the only address
    # a click is ever sent to: with no `url` key the button is inert, and with
    # a relative one Mattermost resolves it against ITSELF and the press never
    # leaves the chat server. Absolute, from our own public host.
    callback_url = f"{public_base_url.rstrip('/')}{MATTERMOST_ACTIONS_PATH}"
    # Signed alongside the action, so the button authenticates WHO may press
    # it and WHERE, not merely what it does. The guard above already refused
    # any PUBLIC intent carrying actions, so every button reaching this point
    # is PRIVATE and `intent.recipient_id` is the one real presser it binds.
    recipient_id = intent.recipient_id or ""
    channel_id = intent.channel_id or ""
    # The GAME VERSION this prompt was rendered from, signed alongside the
    # rest and carried in the context as `ACTION_VERSION_FIELD`. It supplies
    # the per-turn uniqueness the action idempotency key needs: `post_id`
    # can't serve that role because the button is signed inside the payload
    # that CREATES the post, so `post_id` does not exist yet.
    game_version = str(intent.game_version)
    # The GAME id, signed alongside the rest and carried as
    # `ACTION_GAME_FIELD`. This is what makes the idempotency key unique
    # across a SEQUENCE of games in one channel: a rematch restarts at
    # `game_version = 1`, and a bare-verb button's `action_id` (e.g. `"pass"`)
    # is the same string on every prompt regardless of which game rendered
    # it, so `(action_id, ch, recipient, v)` alone collided between a
    # rematch's early turns and the previous game's. `game_id` is a fresh
    # `uuid4().hex` per game (`commands.route`), so it does not.
    game_id = intent.game_id or ""
    buttons = []
    for token in intent.actions:
        verb, value = presentation.action_parts(token)
        action_id = _button_id(verb, value)
        buttons.append({
            "id": action_id,
            "name": presentation.action_label(token, intent.variant),
            "type": "button",
            # `id` is duplicated into the context because Mattermost does not
            # echo the button's own `id` back on an interactive callback — only
            # `integration.context` survives the round trip. The inbound parser
            # (`_action_to_command`) reads `context["id"]` to derive a per-button
            # idempotency key; without it every play button on one post collapses
            # to the bare verb and route()'s receipt check swallows the second play.
            # `sig` authenticates the click. Mattermost sends no token on an
            # interactive-action callback, so without a secret embedded here
            # there is nothing for `verify` to check and every button press is
            # refused (req~sec.authn~1). `context` is the right carrier because
            # Mattermost keeps it confidential — it is stripped from what
            # clients see — and echoes it back verbatim.
            "integration": {
                "url": callback_url,
                "context": {
                    "action": verb, "value": value, "id": action_id,
                    # The GAME channel, carried in the signed context rather
                    # than read off the callback envelope. Since D-020 a
                    # private prompt is delivered as a DM, so the post LIVES in
                    # the DM channel and Mattermost's callback reports that —
                    # while the game is keyed by the channel it is played in.
                    # Signing it here makes the game channel authentic and
                    # makes the envelope's channel irrelevant, which is
                    # strictly stronger than trusting the envelope: a context
                    # replayed into any other channel still resolves to the
                    # game it was minted for.
                    ACTION_CHANNEL_FIELD: channel_id,
                    # The GAME VERSION, signed so the action idempotency key
                    # can be built from signed fields only. `_action_to_
                    # command` reads it back via `_derive_action_event_id`
                    # rather than `post_id`, which is unsigned and was the
                    # replay hole: a captured context posted back with a
                    # mutated `post_id` used to mint a fresh key every time.
                    ACTION_VERSION_FIELD: game_version,
                    # The GAME id. `_derive_action_event_id` keys on THIS,
                    # not `ch`: `ch` is one CHANNEL, and a channel hosts a
                    # sequence of games over time, each restarting at
                    # `game_version = 1` -- so `ch` alone let a rematch's
                    # early turns collide with the previous game's receipt.
                    # `game_id` is globally unique per game and closes that.
                    ACTION_GAME_FIELD: game_id,
                    ACTION_SIGNATURE_FIELD: sign_action_context(
                        verb, value, action_id, recipient_id, channel_id,
                        game_version, game_id, secret),
                },
            },
        })
    return [{"text": intent.text, "actions": buttons}]


# --- helpers ---------------------------------------------------------------

def _extract_token(request: InboundRequest) -> str:
    """Pull the shared token from the request envelope, never raising.

    Mattermost places the outgoing-webhook token in the form body (`token`
    field), the interactive-action JSON body (top-level `token`), or an
    ``Authorization`` header. Each is attempted in turn; a malformed body is
    swallowed so verify stays fail-closed rather than raising.
    """
    body = request.body or b""
    stripped = body.lstrip()
    if stripped[:1] == b"{":
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
            data = None
        if isinstance(data, dict):
            tok = data.get("token")
            if isinstance(tok, str) and tok:
                return tok
    else:
        try:
            form = urllib.parse.parse_qs(
                body.decode("utf-8"), keep_blank_values=True
            )
        except (UnicodeDecodeError, ValueError):
            form = {}
        vals = form.get("token")
        if vals and vals[0]:
            return vals[0]
    auth = _lower_headers(request.headers).get("authorization", "")
    if auth:
        parts = auth.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in ("token", "bearer"):
            return parts[1]
        return auth
    return ""


ACTION_CHANNEL_FIELD = "ch"
"""Context key carrying the GAME channel a button was rendered for.

Signed, so it is authentic; authoritative, so the callback envelope's own
`channel_id` — which names wherever the post happens to live — is never
consulted for routing or verification."""

ACTION_VERSION_FIELD = "v"
"""Context key carrying the GAME VERSION a button was rendered from.

Signed, and one of the two fields the action idempotency key needs so it can
be built with no unsigned input. It changes on every committed turn, so
`v` supplies the PER-TURN half of the key's uniqueness -- the same button
re-rendered next turn derives a different key, while the same button clicked
twice derives the same one. See `ACTION_GAME_FIELD` for the other half."""

ACTION_GAME_FIELD = "g"
"""Context key carrying the GAME id a button was rendered for.

Signed, and what the action idempotency key is keyed on INSTEAD OF `ch`
(`_derive_action_event_id`). `ch` alone is not enough: a CHANNEL can host a
SEQUENCE of games over time -- a rematch restarts at `game_version = 1`, and a
bare-verb button's `action_id` (e.g. `"pass"`) is the same string on every
prompt regardless of which game rendered it -- so `(action_id, ch, recipient,
v)` was byte-identical for a rematch's early turns and the previous game's,
and the second game's click hit the first game's receipt. `game_id` is a
fresh `uuid4().hex` minted per game (`commands.route`), globally unique across
every game this deployment will ever create, which `ch` is not. `ch` stays
signed and stays what `_action_to_command` routes on; this field exists only
to make the idempotency key unique."""


def action_signing_base(action: str, value: str, action_id: str,
                        recipient_id: str, channel_id: str,
                        game_version: str, game_id: str) -> bytes:
    """Build the byte string an interactive button's `context` is signed over.

    Positional and NUL-separated rather than re-serialized JSON: Mattermost
    echoes `context` back as an object whose key ORDER is not guaranteed, so a
    signature taken over its JSON encoding would verify only by luck. A NUL
    separator cannot occur in any signed field (enforced below), so no
    combination of field values can be re-split into a different tuple.

    The signed fields are exactly the ones `_parse_context` and
    `_action_to_command` read back out, so a signature that validates covers
    everything the resulting GameCommand is derived from — a scraped context
    cannot have its rank, count or verb edited and still verify.

    `recipient_id` and `channel_id` are signed too, and they are the reason
    this function takes more than the three that name the action alone.
    Mattermost sends NO token on an interactive callback, so the only
    authenticated thing in the request is whatever the signature covers.
    While the base covered the action alone, the envelope around it —
    `user_id`, `channel_id`, `team_id`, `post_id` — was unauthenticated, and
    `_action_to_command` reads `actor_id` straight out of it. Any player could
    therefore take their OWN turn prompt's context, which their client
    necessarily receives in order to echo it back, and POST it with somebody
    else's `user_id`.

    Binding them here is what makes `actor_id` a verified field rather than a
    claimed one (req~sec.authn~1), and binding the channel stops one captured
    button replaying against every other live game in the deployment.

    `game_version` and `game_id` are signed for a different reason than the
    other five: neither is read back into the GameCommand at all — both feed
    the ACTION IDEMPOTENCY KEY (`_derive_action_event_id`) instead. That key
    used to be derived from `post_id`, which is unsigned — the button is
    signed inside the payload that CREATES the post, so `post_id` does not
    exist yet and cannot be part of the signature. `game_version` gives the
    key its per-turn uniqueness; `game_id` gives it uniqueness across a
    SEQUENCE of games in one channel, which `channel_id` alone does not —
    a rematch restarts at `game_version = 1`, so an early turn's key would
    otherwise collide with the previous game's. Both are on the intent
    already, so binding them here is what lets the key be built from signed
    fields only.
    """
    fields = (ACTION_SIGNATURE_VERSION, action, value, action_id,
              recipient_id, channel_id, game_version, game_id)
    # The separator's unambiguity is a PRECONDITION, so it is enforced rather
    # than assumed: with NUL allowed inside a field, `("a\x00b", "c")` and
    # `("a", "b\x00c")` join to identical bytes and one signature would stand
    # for two different field splits. Every real input is a server-generated
    # id, so this raises only on a malformed or hostile one.
    if any("\x00" in field for field in fields):
        raise ValueError("NUL is not permitted in a signed action field")
    return "\x00".join(fields).encode("utf-8")


def sign_action_context(action: str, value: str, action_id: str,
                        recipient_id: str, channel_id: str,
                        game_version: str, game_id: str, secret: str) -> str:
    """HMAC-SHA256 over `action_signing_base`, hex-encoded.

    The same construction `slack.verify` uses, so both adapters authenticate by
    one scheme. The secret never leaves this process: only the digest is
    written into the rendered post, so a Mattermost database or backup
    disclosure does not yield the webhook token.
    """
    return hmac.new(
        secret.encode("utf-8"),
        action_signing_base(action, value, action_id, recipient_id,
                            channel_id, game_version, game_id),
        hashlib.sha256,
    ).hexdigest()


def _verify_action_signature(body: bytes, secret: str) -> bool:
    """Authenticate an interactive-action callback from its `context` signature.

    Never raises, per verify's contract: a malformed body, a non-object
    payload, a missing or non-dict `context`, and a missing signature each fail
    closed rather than propagating.
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    context = data.get("context")
    if not isinstance(context, dict):
        return False
    signature = context.get(ACTION_SIGNATURE_FIELD)
    if not isinstance(signature, str) or not signature:
        return False
    # Recomputed against the envelope this request CLAIMS, which is what turns
    # the claim into a verified fact. Substituting `user_id` or `channel_id`
    # changes the expected digest, so the captured signature no longer matches
    # and the callback is refused — the whole mechanism of the fix. Reading
    # them here rather than trusting them is the difference between "the
    # signature covers the action" and "the signature covers the request".
    #
    # The channel comes from the signed CONTEXT, never from the envelope.
    # Mattermost reports the channel the post lives in, which for a
    # DM-delivered prompt (D-020) is the DM channel, not the game's.
    #
    # REQUIRED, not defaulted: a ch-less context would otherwise be verified
    # against the empty string and then routed against the unsigned envelope
    # channel, which is the one path by which an attacker-controlled channel
    # could still reach `commands.route`. Every button this adapter renders
    # carries a `ch`, so there is no legitimate producer of one without.
    claimed_channel = str(context.get(ACTION_CHANNEL_FIELD) or "")
    if not claimed_channel:
        return False
    # REQUIRED, exactly as `ch` is, and for a related but distinct reason:
    # `v` and `g` are what the action idempotency key is built from instead of
    # the unsigned `post_id` (`_derive_action_event_id`). A `v`-less or
    # `g`-less context would recompute against the empty string, which is a
    # valid (if degenerate) digest a forger could mint just as easily as a
    # real one -- but every button this adapter renders carries both, so
    # there is no legitimate producer of a context missing either, and
    # accepting one anyway would key that click's idempotency entry on a
    # constant instead of a real per-game, per-turn value: every click of a
    # `v`/`g`-less button in the deployment would collapse onto ONE key,
    # which is the exact collapsed-key failure a missing `post_id` used to
    # cause on the slash path.
    claimed_version = str(context.get(ACTION_VERSION_FIELD) or "")
    if not claimed_version.isdecimal():
        # The renderer signs str(intent.game_version), so a nonnumeric `v`
        # can only come from a renderer bug or a hand-built context — fail
        # closed either way: coercing it to None downstream would drop the
        # freshness claim while the press looked authenticated.
        return False
    claimed_game = str(context.get(ACTION_GAME_FIELD) or "")
    if not claimed_game:
        return False
    # ONE recipient form: the presser named in the envelope, which must match
    # the recipient the button was signed for. The empty-recipient ("public")
    # form is gone — a capability signed with no recipient accepted whatever
    # `user_id` the caller claimed, which is an identity-spoofing capability
    # if one ever leaks, and nothing renders a public button:
    # `render_board` and `render_announcement` both pass `actions=()`.
    # `_actions_to_attachments` now refuses to mint one, so this cannot
    # silently start failing at click time instead.
    try:
        expected = sign_action_context(
            str(context.get("action", "")),
            str(context.get("value", "")),
            str(context.get("id", "")),
            str(data.get("user_id") or ""),
            claimed_channel,
            claimed_version,
            claimed_game,
            secret,
        )
        # A JSON string can carry a lone surrogate, whose utf-8 encoding
        # raises; a signature that cannot be encoded can never equal the
        # recomputed digest, so this is refused rather than propagated.
        claimed = signature.encode("utf-8")
    except ValueError:  # UnicodeEncodeError subclasses ValueError
        # A NUL-bearing field is malformed, never legitimate. `verify` promises
        # it never raises, so this is refused rather than propagated.
        return False
    return hmac.compare_digest(expected.encode("ascii"), claimed)


def _is_error_response(response: dict) -> bool:
    """Whether a decoded REST reply reports a failure.

    Mattermost returns the created post object on success (no ``status_code``);
    an error object carries a 4xx/5xx ``status_code``. An explicit ``ok`` False
    or an ``error`` key (the shapes a test fake may use) are also treated as
    failures, so the same delivery path is exercised by either.
    """
    status = response.get("status_code")
    if isinstance(status, int) and status >= 400:
        return True
    if response.get("ok") is False:
        return True
    return "error" in response


def _error_of(response: object) -> str:
    """Extract a human-readable error string from a failing reply."""
    if isinstance(response, dict):
        for key in ("error", "message", "status_code"):
            if key in response and response[key] is not None:
                return str(response[key])
    return "unknown_error"


def _lower_headers(headers: dict[str, str]) -> dict[str, str]:
    """Case-insensitive header lookup: HTTP header names are not case sensitive."""
    return {k.lower(): v for k, v in headers.items()}


def _first(form: dict[str, list[str]], key: str) -> str:
    values = form.get(key)
    return values[0] if values else ""


def _default_http_get(url: str, token: str) -> dict:
    """The real outbound GET: used only to resolve the bot's own user id.

    Pinned against a real local socket server (the deadline shapes), so the
    timeout behavior is exercised against production's wire shape, not a fake
    modeling it.
    """
    raw = _bounded_exchange(url, "GET", None, token)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def split_for_post_limit(message: str,
                         limit: int = MAX_POST_MESSAGE_CHARS) -> list[str]:
    """Split `message` into chunks Mattermost will accept.

    Mattermost REFUSES an over-long post rather than truncating it, so a
    message that exceeds `MaxPostSize` does not arrive degraded — it does not
    arrive at all. That is what a 24 KB rules digest did.

    Postcondition: every chunk is at most `limit` characters, and joining the
    chunks with newlines reproduces the input — nothing is dropped, which is
    the difference between splitting and truncating.
    Postcondition: splits fall on LINE boundaries wherever a line fits, so a
    rules clause is broken across posts only when that single line is itself
    longer than the limit. A digest split mid-word would be worse than one
    split mid-clause.
    """
    if len(message) <= limit:
        return [message]
    chunks: list[str] = []
    current = ""
    for line in message.split("\n"):
        # A single line longer than the whole budget cannot be placed whole;
        # hard-split it rather than emitting a chunk the platform will refuse.
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _default_http_post(url: str, token: str, payload: dict | list,
                       http_method: str = "POST") -> dict:
    """The real outbound transport: a bounded JSON request to the Mattermost
    REST API, using the caller's HTTP method (POST to create, PUT to update
    the in-place board).

    Pinned against a real local socket server (the deadline shapes), so the
    timeout behavior is exercised against production's wire shape, not a fake
    modeling it.
    """
    raw = _bounded_exchange(url, http_method, payload, token)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": raw.strip() == b"ok"}
