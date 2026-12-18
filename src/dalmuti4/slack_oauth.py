"""Per-workspace Slack OAuth: the two install routes, the state bind, the seam.

# oft: impl -> req~sec.authn~1
# oft: impl -> req~sec.api~1
# oft: impl -> req~dom.dalmuti4.adapter-slack~1

Option D (see `.project/Plans/PLAN-2026-10-23-Dalmuti-Multi-Workspace-Slack-OAuth.md`):
dalmuti keeps its own server, route table, store and adapters, and takes
slack_sdk's OAuth *components* — `AuthorizeUrlGenerator`, `OAuthStateUtils`, the
`InstallationStore` interface, `WebClient` — rather than Bolt's dispatcher. Bolt
dispatches asynchronously, running `commands.route()` after the ack, which is the
inverse of the fault-in-ack invariant `http_api.plan()` holds, and it would
duplicate the HMAC verification the Slack adapter already owns.

Two GET routes live here, and they are the only routes that authenticate nobody:

  /slack/install         mint a state, redirect to Slack's authorize URL
  /slack/oauth_redirect  verify the browser bind, consume the state, exchange

`App.do_GET` dispatches to `handle_get`, whose None means "not handled" — so a
public route that is declared but not handled fails closed with a 404 rather
than being served by accident.

Token resolution is ONE seam, `SlackInstallations.token_for_game`, keyed on the
game's own `installation_id` and consulted at post time by the delivery that is
about to happen — which is what makes the same seam serve both callers, the
request path and the scheduler (which has no request at all). It answers None
rather than another workspace's token, and a delivery with no token FAILS
(`DeliveryResult(delivered=False)`), never silently posting as someone else.

Recorded residual: a row with no token of its own (`bot_token_ref =
'config:slack'`, every v1 self-install) still uses the configured
`SLACK_BOT_TOKEN`, because that is what a single-workspace legacy deployment is.
Once OAuth is live, a verified request from a workspace that has not installed
therefore creates such a row and posts with the configured app's token, which
Slack refuses for a foreign workspace — loudly: the delivery fails, the
`platform_api_failures` counter advances, and `§3.9`'s dead-token handling
tombstones the row so the scheduler stops retrying into it. Rollout step 7
retires `SLACK_BOT_TOKEN`, after which no row can resolve to it at all.
"""

from __future__ import annotations

import html
import logging
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from slack_sdk.errors import SlackApiError
from slack_sdk.oauth.authorize_url_generator import AuthorizeUrlGenerator
from slack_sdk.oauth.installation_store import InstallationStore
from slack_sdk.oauth.installation_store.models.bot import Bot
from slack_sdk.oauth.state_utils import OAuthStateUtils
from slack_sdk.web import WebClient

from . import telemetry
from .contracts import CONFIG_TOKEN_REF, InstallDecision, AppConfig
from .http_api import (
    SLACK_INSTALL_PATH,
    SLACK_OAUTH_REDIRECT_PATH,
    HttpResponse,
    _html_headers,
    _text_headers,
)

if TYPE_CHECKING:
    # Type-only: the SDK's own installation model, named in `save`'s signature.
    # Importing it at runtime would tie this module to the SDK's internal module
    # layout for nothing but an annotation.
    from slack_sdk.oauth.installation_store.models.installation import (
        Installation,
    )

BOT_SCOPES = ("commands", "chat:write", "chat:write.public")
"""The bot scopes the authorize URL asks for. Asserted against
`slack-manifest.json` in the manifest test, so the two cannot drift."""

STATE_TTL_SECONDS = 600
"""How long an issued state stays live — in the cookie and in SQL alike.

Slack's authorization codes expire after ten minutes, so a state that outlives
them can only ever be exchanged for a dead code."""

OAUTH_EXCHANGE_TIMEOUT_SECONDS = 5
"""Deadline for the whole `oauth.v2.access` exchange.

The route holds a handler thread and, on the datastore side, a pool slot while
it runs, so a hung Slack must fail at a bound instead of pinning either."""

PUBLIC_REQUESTS_PER_MINUTE = 10
"""IP-keyed ceiling shared by the two unauthenticated routes.

Deliberately tight: installs are rare and human. The per-workspace limiter runs
only AFTER platform authentication, which these routes bypass, so without this
a spammer costs handler threads and pool slots for free."""

_PUBLIC_WINDOW_SECONDS = 60

_OAuthExchange = Callable[[str], dict]
"""`code -> decoded oauth.v2.access body`. Injectable so the route is testable
without a network."""


class SlackInstallations(InstallationStore):
    """Per-workspace Slack tokens, the OAuth state bind, and the token seam.

    Implements slack_sdk's bot-only `InstallationStore` interface (`save_bot`,
    `find_bot`, `delete_bot`) against dalmuti's EXISTING `installations` table,
    deliberately not against a parallel `slack_installations` one: the game-side
    identity is `installation_id = f"{platform}:{workspace_id}"` and every game
    row keys on it, so a second table would be a second identity space that
    drifts. All SQL stays in `store.py`; this class is the seam.

    The name and shape deliberately avoid the `Repository` fingerprint the
    dev/prod-parity gate asserts (`connect`/`close`/`load_by_channel`/
    `commit_turn`), so this class arriving cannot read as an in-memory
    Repository substitute (D-002).
    """

    def __init__(self, repository: object, config: AppConfig, *,
                 exchange: _OAuthExchange | None = None,
                 auth_test: Callable[[], str | None] | None = None) -> None:
        self.repository = repository
        self.client_id = config.slack_client_id
        self.client_secret = config.slack_client_secret
        self._public_base_url = config.public_base_url
        self._config_token = config.slack_bot_token
        self._exchange = exchange
        self._auth_test_fn = auth_test
        self._own_team: str | None = None
        self._own_team_resolved = False
        self._own_team_lock = threading.Lock()

    # -- what the routes need ------------------------------------------

    @property
    def configured(self) -> bool:
        """Whether the OAuth client pair is set on this deployment."""
        return bool(self.client_id and self.client_secret)

    def redirect_uri(self) -> str | None:
        """The callback URL, or None when the deployment declares no host.

        None goes to BOTH the authorize URL and the exchange, so the two always
        agree; Slack then uses the redirect URL registered on the app itself.
        """
        if not self._public_base_url:
            return None
        return (f"{self._public_base_url.rstrip('/')}{SLACK_OAUTH_REDIRECT_PATH}")

    def authorize_url(self, state: str) -> str:
        return AuthorizeUrlGenerator(
            client_id=self.client_id or "",
            redirect_uri=self.redirect_uri(),
            scopes=list(BOT_SCOPES),
        ).generate(state)

    def issue_state(self, state: str) -> None:
        self.repository.issue_slack_oauth_state(state, STATE_TTL_SECONDS)  # type: ignore[attr-defined]

    def consume_state(self, state: str) -> bool:
        return bool(self.repository.consume_slack_oauth_state(  # type: ignore[attr-defined]
            state, STATE_TTL_SECONDS))

    def exchange_code(self, code: str) -> dict:
        """Trade an authorization code for a bot token.

        Postcondition: a Slack REFUSAL comes back as the ordinary
        `{"ok": false, "error": ...}` body, so the caller can answer 400 with
        Slack's reason. Only a transport or protocol fault raises, which the
        caller answers 502. Those two must not be confused: the SDK raises
        `SlackApiError` for `ok: false` as well, since it treats any failed
        response as exceptional — so without this catch every expired code and
        every revoked install would have been reported to the user as "Slack
        could not be reached", which is both wrong and unactionable.
        Postcondition: never logs the code or the client secret.
        """
        if self._exchange is not None:
            return self._exchange(code)
        client = WebClient(token=None, timeout=OAUTH_EXCHANGE_TIMEOUT_SECONDS)
        try:
            response = client.oauth_v2_access(
                client_id=self.client_id or "",
                client_secret=self.client_secret or "",
                code=code,
                redirect_uri=self.redirect_uri(),
            )
        except SlackApiError as exc:
            body = exc.response.data if exc.response is not None else None
            if isinstance(body, dict) and body.get("error"):
                return body
            raise
        # `.data` is the decoded JSON body. NOT `dict(response)`: the SDK's
        # SlackResponse implements `__iter__` for CURSOR PAGINATION, so `dict()`
        # iterates its key strings and raises "dictionary update sequence
        # element #0 has length 1". Every exchange would then fail as a 502 —
        # found in the live install, because the unit tests inject the exchange
        # and never construct a real response.
        return dict(response.data)

    # -- slack_sdk InstallationStore ------------------------------------

    @property
    def logger(self) -> logging.Logger:  # type: ignore[override]
        """The SDK interface wants a logger; this app logs through `telemetry`."""
        return logging.getLogger(__name__)

    def save(self, installation: "Installation") -> None:  # type: ignore[override]
        """Save a full installation. Bot-only here: an installation's bot half
        is the only half dalmuti posts with, so that is the half stored."""
        if getattr(installation, "bot_token", None):
            self.save_bot(installation)

    def save_bot(self, bot: Bot) -> None:  # type: ignore[override]
        """Persist one workspace's bot token, replacing any previous one.

        Postcondition: idempotent per workspace — a reinstall OVERWRITES the
        stored token and clears any tombstone, so no duplicate row accumulates
        (§4 test 5).
        """
        if not bot.team_id or not bot.bot_token:
            raise ValueError("save_bot requires a team_id and a bot_token")
        self.repository.save_slack_installation(  # type: ignore[attr-defined]
            bot.team_id, bot.bot_token, bot.bot_user_id)

    def find_bot(self, *, enterprise_id: str | None, team_id: str | None,
                 is_enterprise_install: bool | None = False) -> Bot | None:
        """The live bot installation for a workspace, or None.

        A tombstoned or tokenless row answers None: an installation the app
        cannot post through is not one it claims to have.
        """
        if is_enterprise_install or not team_id:
            return None
        row = self.repository.find_slack_installation(team_id)  # type: ignore[attr-defined]
        if row is None:
            return None
        return Bot(bot_token=str(row.bot_token),
                   bot_user_id=str(row.bot_user_id or ""), bot_id="",
                   team_id=team_id, enterprise_id=enterprise_id,
                   # Epoch seconds, not the stored ISO string: the SDK's own
                   # parser appends "+00:00" to a trailing "Z" and then fails on
                   # the double offset it just produced.
                   installed_at=_epoch(row.installed_at),
                   is_enterprise_install=False)

    def delete_bot(self, *, enterprise_id: str | None,
                   team_id: str | None) -> None:  # type: ignore[override]
        """Tombstone a workspace's installation without deleting the row.

        The games it owns key on the row, so it stays; `is_active = FALSE` is
        what stops the scheduler retrying into a workspace that is gone.
        """
        if team_id:
            self.repository.deactivate_slack_workspace(team_id)  # type: ignore[attr-defined]

    # -- the one token seam ---------------------------------------------

    def token_for_game(self, game_id: str) -> str | None:
        """The bot token the workspace owning `game_id` posts with, or None.

        The ONE token seam. Both callers reach it per game, at post time — the
        request path's delivery helpers and the scheduler's sinks — so a
        reinstall or a dead token is picked up by the next post, and a missed
        call site FAILS rather than borrowing another workspace's token.

        Resolved through `installation_of_game`, which answers the row the game
        already keys on. The configured `SLACK_BOT_TOKEN` answers only for a row
        that self-installed under it (`bot_token_ref = 'config:slack'`) and holds
        no token of its own; a row installed through OAuth always uses ITS OWN
        token, and a foreign workspace never sees the config token.
        """
        if not game_id:
            return None
        row = self.repository.installation_of_game(game_id)  # type: ignore[attr-defined]
        if row is None or not row.is_active:
            return None
        if row.bot_token:
            return str(row.bot_token)
        # The config-token fallback is SCOPED, not merely conditional: it serves
        # only the workspace the configured token actually belongs to. A foreign
        # workspace would have Slack refuse the call and the lost post would
        # reach nobody, so it gets None and a failed delivery instead.
        if (row.bot_token_ref == CONFIG_TOKEN_REF and self._config_token
                and row.workspace_id == self.config_own_team()):
            return self._config_token
        return None

    def decision(self, workspace_id: str) -> InstallDecision:
        """What a verified request's lazy self-install may do for a workspace.

        Three answers, and the middle one is the safety property:

          - already installed (an OAuth row with a real token, or a live row):
            write nothing. A verified request must not relabel a workspace's
            token as a config-token install, and must not resurrect a tombstone
            by being typed into.
          - no row, and the workspace IS the config token's own team: install
            under the config reference, exactly as v1 did.
          - no row, and the workspace is foreign (or the own team cannot be
            resolved): `token_ref=None`, so the caller answers "install Dalmuti
            here" pointing at /slack/install. A config token must never serve a
            foreign workspace, where Slack refuses it and the lost post reaches
            nobody.
        """
        existing = self.repository.find_slack_installation(workspace_id)  # type: ignore[attr-defined]
        if existing is not None:
            return InstallDecision(installed=True, token_ref=None)
        own = self.config_own_team()
        token_ref = (CONFIG_TOKEN_REF
                     if self._config_token and own and own == workspace_id
                     else None)
        return InstallDecision(installed=False, token_ref=token_ref)

    def deactivate_token(self, bot_token: str) -> None:
        """Tombstone whichever installation holds a token Slack called dead.

        The scheduler then skips that workspace's games, so no further attempt
        is made into a workspace that uninstalled the app.
        """
        self.repository.deactivate_slack_token(bot_token)  # type: ignore[attr-defined]

    def config_own_team(self) -> str | None:
        """The workspace the configured `SLACK_BOT_TOKEN` belongs to, or None.

        Resolved once, through `auth.test`, and cached: a token does not change
        team. The composition root calls this at boot so the request path never
        pays for the lookup; a test injects the answer instead of a network call.
        """
        if not self._config_token:
            return None
        with self._own_team_lock:
            if not self._own_team_resolved:
                self._own_team = self._resolve_own_team()
                self._own_team_resolved = True
            return self._own_team

    def _resolve_own_team(self) -> str | None:
        """The own team — one bounded call, never raising, and None when it
        cannot be resolved (the fail-closed answer `decision` treats as foreign).

        The caller that has a transport to reuse injects it (`build_app` passes
        the Slack adapter's own `auth.test`), so a deployment has one outbound
        path and a test's recording transport sees this call too. The fallback is
        the SDK's client, for a caller that has no transport to hand.
        """
        if self._auth_test_fn is not None:
            return self._auth_test_fn()
        try:
            response = WebClient(token=self._config_token,
                                 timeout=OAUTH_EXCHANGE_TIMEOUT_SECONDS
                                 ).auth_test()
        except Exception as exc:
            telemetry.log_event("slack.auth_test_failed",
                                {"error": f"{type(exc).__name__}: {exc}"})
            return None
        team_id = response.get("team_id") if isinstance(response, dict) else None
        return str(team_id) if team_id else None


# --- unauthenticated-route admission ---------------------------------------
#
# Fixed-window counter keyed by CLIENT IP: {ip: (window, count)}. Process-local,
# like the per-workspace limiter and for the same reason: it defends ONE process
# against a spammer, and a distributed limiter is a scaling concern this service
# does not have. Only the current window per IP is kept, so the map is bounded by
# the number of clients seen within one minute.

_PUBLIC_RATE_STATE: dict[str, tuple[int, int]] = {}
_PUBLIC_RATE_LOCK = threading.Lock()


def public_rate_limited(client_ip: str, now: float | None = None) -> bool:
    """Whether this client IP has exceeded the public-route rate.

    Postcondition: thread-safe — requests run on separate threads, so an
    unlocked read-modify-write would undercount, and a limiter that undercounts
    is a limiter bypassed.
    """
    epoch = time.time() if now is None else now
    window = int(epoch // _PUBLIC_WINDOW_SECONDS)
    with _PUBLIC_RATE_LOCK:
        if any(stored != window for stored, _c in _PUBLIC_RATE_STATE.values()):
            for key in [k for k, (stored, _c) in _PUBLIC_RATE_STATE.items()
                        if stored != window]:
                del _PUBLIC_RATE_STATE[key]
        previous, count = _PUBLIC_RATE_STATE.get(client_ip, (window, 0))
        _PUBLIC_RATE_STATE[client_ip] = (
            window, count + 1 if previous == window else 1)
        return _PUBLIC_RATE_STATE[client_ip][1] > PUBLIC_REQUESTS_PER_MINUTE


# --- the two routes --------------------------------------------------------


def _page(status: int, title: str, body: str) -> HttpResponse:
    """A minimal self-contained page. Callers escape every interpolated value
    (`html.escape`): the workspace name comes back from Slack, so it would
    otherwise be a reflected-XSS vector."""
    document = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title></head><body>"
        f"<h1>{html.escape(title)}</h1>{body}</body></html>"
    ).encode("utf-8")
    return HttpResponse(status, document, _html_headers(document))


def _restart_page(status: int, title: str, sentence: str) -> HttpResponse:
    return _page(status, title,
                 f"<p>{sentence} Start again at "
                 f"<a href=\"{SLACK_INSTALL_PATH}\">{SLACK_INSTALL_PATH}</a>.</p>")


def _unconfigured() -> HttpResponse:
    """503: the route exists, the feature is not configured on this deployment.

    Deliberately not 501 — nothing is unimplemented — and not 404, which would
    claim the path is undeclared.
    """
    body = b"slack install is not configured on this deployment"
    return HttpResponse(503, body, _text_headers(body))


def _rate_limited() -> HttpResponse:
    body = b"rate limit exceeded"
    headers = _text_headers(body)
    headers["Retry-After"] = str(_PUBLIC_WINDOW_SECONDS)
    return HttpResponse(429, body, headers)


def install_response(installations: SlackInstallations,
                     client_ip: str) -> HttpResponse:
    """GET /slack/install: mint a state and redirect to Slack's authorize page.

    Ordering is load-bearing: the IP rate limit runs BEFORE any datastore work,
    and an unconfigured client pair answers 503 before a state is minted.
    """
    if public_rate_limited(client_ip):
        return _rate_limited()
    if not installations.configured:
        return _unconfigured()
    state = secrets.token_urlsafe(32)
    installations.issue_state(state)
    return HttpResponse(
        302, b"",
        {"Location": installations.authorize_url(state),
         "Set-Cookie": OAuthStateUtils(expiration_seconds=STATE_TTL_SECONDS)
         .build_set_cookie_for_new_state(state),
         "Content-Length": "0"})


def redirect_response(installations: SlackInstallations,
                      query: dict[str, list[str]], headers: dict[str, str],
                      client_ip: str) -> HttpResponse:
    """GET /slack/oauth_redirect: verify the browser bind, then install.

    The state is a DOUBLE BIND — a server-side one-shot row and a cookie
    double-submit — which is what Bolt proves: the cookie is what makes it
    CSRF-safe (a state minted in an attacker's browser cannot be completed in
    the victim's), and the row is what makes it single-use.
    """
    if public_rate_limited(client_ip):
        return _rate_limited()
    if not installations.configured:
        return _unconfigured()
    state = _first(query, "state")
    if _first(query, "error"):
        # The user cancelled in Slack. The state is consumed anyway: a cancelled
        # install must not leave a replayable one behind.
        if state:
            installations.consume_state(state)
        return _page(200, "Install cancelled",
                     "<p>Dalmuti was not installed. You can start again at "
                     f"<a href=\"{SLACK_INSTALL_PATH}\">{SLACK_INSTALL_PATH}"
                     "</a>.</p>")
    if not state or not OAuthStateUtils().is_valid_browser(state, headers):
        # The failure NAME rides the page so an operator reading a screenshot
        # knows which half of the double bind refused, and so the behaviour is
        # greppable in a report.
        return _restart_page(400, "Install could not be verified (invalid_browser)",
                             "<p>Complete the install in the browser that "
                             "started it.</p>")
    # Consumed BEFORE the exchange. Slack's codes are single-use and expire in
    # ten minutes, so a state kept alive for a retry buys nothing.
    if not installations.consume_state(state):
        return _restart_page(400, "Install could not be verified "
                                 "(unknown_or_expired_state)",
                             "<p>This install link has expired.</p>")
    code = _first(query, "code")
    if not code:
        return _page(400, "Install could not be completed",
                     "<p>Slack returned no authorization code.</p>")
    try:
        response = installations.exchange_code(code)
    except Exception as exc:
        # A transport or protocol fault, never a raw 500 out of the handler.
        telemetry.log_event("slack.oauth_exchange_failed",
                            {"error": f"{type(exc).__name__}: {exc}"})
        return _restart_page(502, "Slack could not be reached",
                             "<p>The token exchange failed.</p>")
    if not isinstance(response, dict) or not response.get("ok", False):
        error = "unknown_error"
        if isinstance(response, dict):
            error = str(response.get("error", "unknown_error"))
        # Slack's error string only — never the code, never the secret.
        telemetry.log_event("slack.oauth_failed", {"error": error})
        return _page(400, "Slack refused the install",
                     f"<p>Slack answered <code>{html.escape(error)}</code>.</p>")
    if response.get("refresh_token") or response.get("expires_in"):
        # A rotating response means `token_rotation_enabled` was switched on in
        # the app's settings. Nothing here can refresh such a token, so storing
        # one would store a credential that dies in hours.
        telemetry.log_event("slack.oauth_failed",
                            {"error": "token_rotation_enabled"})
        return _page(400, "Slack refused the install",
                     "<p>This app returns rotating tokens, which Dalmuti cannot "
                     "store. Turn token rotation off in the app's settings.</p>")
    team = response.get("team") if isinstance(response.get("team"), dict) else {}
    team_id = (team or {}).get("id")
    if not team_id or response.get("is_enterprise_install"):
        # `oauth.v2.access` nests the workspace under `team`; there is no
        # top-level `team_id` on the response. An org-wide install has no single
        # workspace to post into, and Grid support is out of scope.
        telemetry.log_event("slack.oauth_failed",
                            {"error": "no_single_workspace"})
        return _page(400, "Slack refused the install",
                     "<p>Dalmuti must be installed into a single workspace, not "
                     "an Enterprise organisation.</p>")
    access_token = str(response.get("access_token") or "")
    if not access_token:
        telemetry.log_event("slack.oauth_failed", {"error": "no_access_token"})
        return _page(400, "Slack refused the install",
                     "<p>Slack returned no bot token.</p>")
    bot_id = str(response.get("bot_id") or "")
    installations.save_bot(Bot(
        bot_token=access_token,
        bot_id=bot_id,
        bot_user_id=str(response.get("bot_user_id") or ""),
        team_id=str(team_id),
        team_name=(team or {}).get("name"),
        enterprise_id=response.get("enterprise_id"),
        is_enterprise_install=False,
        installed_at=time.time(),
    ))
    telemetry.log_event("slack.oauth_installed", {"team_id": str(team_id)})
    name = html.escape(str((team or {}).get("name") or team_id))
    return _page(200, "Dalmuti is installed",
                 f"<p>Dalmuti is now installed in <strong>{name}</strong>. Type "
                 "<code>/dalmuti create</code> in a channel to open a game.</p>")


def handle_get(path: str, query: dict[str, list[str]],
               headers: dict[str, str], client_ip: str,
               installations: SlackInstallations | None) -> HttpResponse | None:
    """Dispatch the two public GET routes; None means "not handled" (→ 404).

    None is what keeps a declared-but-unhandled public route failing CLOSED
    instead of being served by accident.
    """
    # The query is already parsed into `query`, so the bare path is what routes
    # — matching `http_api._match`'s own rule, and keeping a caller free to pass
    # either the URL or the path (a test drives both).
    bare = path.split("?", 1)[0]
    if bare not in (SLACK_INSTALL_PATH, SLACK_OAUTH_REDIRECT_PATH):
        return None
    if installations is None:
        return _unconfigured()
    if bare == SLACK_INSTALL_PATH:
        return install_response(installations, client_ip)
    return redirect_response(installations, query, headers, client_ip)


def parse_query(path: str) -> dict[str, list[str]]:
    """The request path's query string, parsed like a form body
    (`keep_blank_values`, so `?error=` still reads as present)."""
    return urllib.parse.parse_qs(path.split("?", 1)[1] if "?" in path else "",
                                 keep_blank_values=True)


def _epoch(stamp: str) -> float:
    """An ISO-8601 instant as epoch seconds, or 0.0 when it will not parse.

    Only feeds the SDK's `Bot.installed_at`, which nothing in this app reads;
    a malformed stamp must not fail a lookup.
    """
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _first(query: dict[str, list[str]], key: str) -> str:
    return (query.get(key) or [""])[0]
