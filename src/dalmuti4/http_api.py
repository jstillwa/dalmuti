"""The HTTP surface: platform webhooks plus health, and nothing else.

# oft: impl -> req~sec.api~1
# oft: impl -> req~sec.authn~1
# oft: impl -> req~q.performance~1
# oft: impl -> req~if.api-contract~1
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from . import achievements, commands, presentation
from .commands import MAX_BODY_BYTES
from .contracts import (
    AchievementRow,
    AppConfig,
    Audience,
    GameCommand,
    GameRecord,
    GameView,
    InboundRequest,
    Surface,
    Variant,
    ViewIntent,
)
from .engine import game as engine_game
from .engine import variants
from .engine.validation import Pile, enumerate_legal_plays

if TYPE_CHECKING:
    # BoardMessage is a plain store dataclass; imported only for type hints.
    # http_api otherwise has no module-level dependency on store — _save_board
    # imports it locally when actually recording a delivered board.
    from .store import BoardMessage
    # PlatformAdapter is the protocol both adapters realize; imported only for
    # the type hint on `_ack_reply` — http_api takes its adapter through the
    # `adapters` map (typed `object`), never constructing one itself.
    from .adapters.protocol import PlatformAdapter

HEALTH_PATH = "/healthz"
"""The only route exempt from authentication, and the exemption is explicit."""

SLACK_INSTALL_PATH = "/slack/install"
"""Where a workspace starts the Slack OAuth install (public, no signature)."""

SLACK_OAUTH_REDIRECT_PATH = "/slack/oauth_redirect"
"""Slack's callback. Declared in the app manifest's `redirect_urls`."""

ACK_TARGET_MS = 500
"""Internal p95 ack target (req~q.performance~1), well inside Slack's 3s."""

RATE_LIMIT_PER_WORKSPACE_PER_MINUTE = 120
"""Inbound burst ceiling per workspace before requests are shed."""

_RATE_WINDOW_SECONDS = 60
"""The fixed window the per-workspace counter resets on."""


@dataclass(frozen=True)
class Route:
    """One declared HTTP route.

    `authenticated` has no default: a route added without deciding its
    authentication is a construction error, not an open endpoint
    (req~sec.api~1's deny-by-default clause).

    `public` names the narrower fact `authenticated=False` alone cannot: the
    route serves a caller who presents NO platform credentials at all, so it
    must be reachable with no adapter constructed. Those routes are admitted by
    an IP-keyed rate limit ahead of any DB checkout instead. It is not
    `self_authenticating` — the OAuth callback authenticates nobody; it proves a
    state belongs to the browser that asked for it. No default, for the same
    reason `authenticated` has none.
    """

    method: str
    path: str
    platform: str | None
    authenticated: bool
    public: bool


@dataclass(frozen=True)
class HttpResponse:
    """A response ready to write to the wire."""

    status: int
    body: bytes
    headers: dict[str, str]


@dataclass(frozen=True)
class SpentPrompt:
    """The spent DM prompt a TYPED play/pass/tax leaves behind, for retirement.

    A button press retires the prompt it sat on via the interaction response;
    a typed slash command has no message binding, so `deliver_pending`
    rewrites the stored prompt by ref: the prompt's own text plus the outcome
    line, its controls cleared. `committed_version` is the ACTOR'S OWN
    commit's version — the first version bump the request makes, captured
    before the auto-pass cascade can add more — so `committed_version - 1`
    is the version the command loaded and acted from. The stored prompt is
    rewritten only when it was rendered at exactly that version: a row OLDER
    is a prompt from an earlier era whose successors were never recorded (a
    DM-to-ephemeral transition — rewriting it would re-retire a long-dead
    post on every later typed turn), a taxation picker rendered at the
    window's version while other seats' picks moved the load version past
    it, or a stalled lead's prompt left one version behind by an
    out-of-band commit — all accepted residuals below; a row NEWER is not
    the one the player acted on. None on a button press, a refusal, a
    query, or a replay — none of which commits a turn this request needs
    to retire a prompt for.

    Accepted residuals. In a multi-seat taxation window, a seat typing its
    pick AFTER another seat's intervening pick has its picker row at the
    window's version, one below the load version — the exact guard skips
    its retirement. The old picker's buttons refuse stale with re-prompt
    guidance, and the durable outcome line still records the pick; closing
    it fully needs the window's opening version carried on the state, which
    the window dict does not hold. The first seat to pick in a window (no
    intervening commits) retires correctly. An out-of-band commit that
    moves the table while the actor still holds the turn leaves the same
    one-behind row: the host-escalation commit re-prompts the stalled lead,
    but that re-prompt's row save happens best-effort AFTER the commit, so a
    lead typing from the old prompt in between finds their row one version
    below the load and the exact guard skips the retirement. The answered
    prompt's buttons refuse stale, the durable outcome line still lands,
    and the row heals at the LEAD's next recorded prompt — only a delivery
    addressed to the lead re-records the lead's row; closing it fully needs
    the row repair inside the commit transaction itself.
    """

    game_id: str
    player_id: str
    committed_version: int
    outcome_text: str


@dataclass(frozen=True)
class HandleResult:
    """The ack a request produced, PLUS the outbound views still to be delivered.

    This is the ack-then-deliver seam (FIX A, req~q.performance~1). `plan()`
    decides the whole request — deny/verify/rate-limit/route — and returns the
    `response` to acknowledge with together with the `views` an adapter should
    push afterwards. The real `App.do_POST` writes and FLUSHES `response` to the
    client BEFORE it touches `adapter`/`views`, so a slow or hung outbound
    platform call (now itself bounded by the adapter's exchange deadline) can never
    delay the acknowledgement and blow Slack's 3s deadline. `adapter` is None and
    `views` is empty for every pre-dispatch outcome (404/health/413/401/
    unsupported/rate-limited), which have nothing to deliver.
    """

    response: HttpResponse
    adapter: object | None
    views: tuple[GameView, ...]
    command: GameCommand | None
    spent_prompt: SpentPrompt | None = None


# The route inventory is a module constant, built once, because it is the fixed
# contract the whole boundary defends: declared_routes() returns it and handle()
# matches against it, so the two can never disagree about what is served.
_ROUTES: tuple[Route, ...] = (
    # The only unauthenticated route, and the exemption is explicit.
    Route("GET", HEALTH_PATH, None, authenticated=False, public=False),
    # Slack's multi-workspace install flow: two GETs that authenticate nobody.
    # `/slack/install` mints a state and redirects to Slack's authorize page;
    # `/slack/oauth_redirect` is where Slack sends the code back. Both are
    # `public` — reachable with no adapter and no credentials — and are admitted
    # only through the IP-keyed rate limit in `slack_oauth`. A declared-but-
    # unhandled GET 404s (`App.do_GET`'s trailing else), which is what keeps a
    # fourth public path from arriving by accident.
    Route("GET", SLACK_INSTALL_PATH, None, authenticated=False, public=True),
    Route("GET", SLACK_OAUTH_REDIRECT_PATH, None, authenticated=False,
          public=True),
    # Slack webhooks: the two shapes the SlackAdapter actually parses — a
    # slash command's flat form and a block_actions interaction's
    # `payload=<urlencoded JSON>`.
    #
    # There is deliberately no `/slack/events` here. The Events API was
    # declared alongside these two and never implemented: nothing in `src/`
    # handles `url_verification` or `event_callback`, so every POST fell
    # through to `to_command` and answered "unsupported action" — which also
    # means Slack's own registration handshake could never have succeeded
    # against it. Declaring it advertised a capability the app does not have,
    # and a declared route is exactly what `req~sec.api~1`'s deny-by-default
    # rule stops defending. Removed rather than left as a stub: an undeclared
    # path 404s, which is the honest answer.
    Route("POST", "/slack/commands", "slack", authenticated=True, public=False),
    Route("POST", "/slack/interactions", "slack", authenticated=True,
          public=False),
    # Mattermost webhooks — the PRIMARY deployment target's two routes. A
    # request to one of these in a deployment where MATTERMOST_TOKEN is unset
    # (so no adapter is constructed) is refused 401, never served.
    Route("POST", "/mattermost/commands", "mattermost", authenticated=True,
          public=False),
    Route("POST", "/mattermost/actions", "mattermost", authenticated=True,
          public=False),
)


def declared_routes() -> tuple[Route, ...]:
    """Every route the service serves.

    Postcondition: this is the inventory the route test asserts against — a
    path absent from here must not respond.
    """
    return _ROUTES


def _match(method: str, path: str) -> Route | None:
    """The declared route for this method+path, or None (deny-by-default).

    Query string is stripped before matching, and matching is exact on the
    method and the path so an undeclared path can never fall through to a
    handler.
    """
    bare = path.split("?", 1)[0]
    for route in _ROUTES:
        if route.method == method and route.path == bare:
            return route
    return None


def handle(
    request: InboundRequest,
    config: AppConfig,
    adapters: dict[str, object],
    method: str,
    path: str,
    *,
    client_ip: str = "",
    installations: object | None = None,
) -> HttpResponse:
    """Handle one inbound request end to end, delivering views inline.

    Thin wrapper over `plan()` that ALSO performs the outbound view delivery and
    returns just the ack response, preserving the pre-ack-then-deliver signature
    every unit/gate test drives against (they inject fake transports, so inline
    delivery is free of a network). The real production path is `App.do_POST`,
    which calls `plan()` directly so it can FLUSH the ack to the client before it
    delivers — see `HandleResult`. Keeping delivery here means a test that drives
    `handle` still exercises the same route()->deliver wiring, while production
    gets the ack-before-deliver ordering.
    """
    result = plan(request, config, adapters, method, path,
                  client_ip=client_ip, installations=installations)
    deliver_pending(result)
    return result.response


def plan(
    request: InboundRequest,
    config: AppConfig,
    adapters: dict[str, object],
    method: str,
    path: str,
    *,
    client_ip: str = "",
    installations: object | None = None,
) -> HandleResult:
    """Decide one inbound request end to end, WITHOUT delivering outbound views.

    Seam (Piece 2 decision): `InboundRequest` carries no method/path (they are
    not part of the signed body an adapter verifies), so the HTTP layer passes
    them alongside the request. `adapters` is the composition root's
    platform->adapter map (`App.adapters`); plan looks the matched route's
    adapter up there rather than reaching for a global, keeping the boundary a
    pure function of its arguments.

    Ack-then-deliver seam (FIX A, req~q.performance~1): this returns the ack
    `HandleResult.response` PLUS the views to deliver, but performs no outbound
    call itself. The caller (`App.do_POST`) flushes the ack first, THEN delivers,
    so outbound latency can never delay the acknowledgement. The deny-by-default
    / verify / rate-limit / route ORDERING below is unchanged — only the
    outbound view delivery moved out.

    Postcondition: a request to an undeclared route gets 404 without touching
    game state.
    Postcondition: every non-health route runs platform authentication first;
    a route that is not explicitly wrapped is refused rather than served
    (delegated to req~sec.authn~1).
    Postcondition: acknowledges within ACK_TARGET_MS, delivering slower work as
    a follow-up (req~q.performance~1).
    """
    # 1. Deny by default: a path not in the declared inventory is refused
    #    before any adapter, repository, or game state is consulted.
    route = _match(method, path)
    if route is None:
        return _ack_only(HttpResponse(404, b"not found", _text_headers(b"not found")))

    # 2. Health is the one route exempt from authentication. The composition
    #    root's do_GET serves the authoritative readiness (it holds the
    #    repository); here plan answers the liveness/route-uniformity path,
    #    reporting ready only when every constructed adapter is present.
    if route.path == HEALTH_PATH:
        from . import telemetry
        ready = bool(adapters) and all(a is not None for a in adapters.values())
        counters = {k: v for k, v in vars(telemetry.snapshot()).items()}
        return _ack_only(health(ready, counters))

    # 2b. Public routes serve a caller with NO platform credentials, so they are
    #     handed straight to their own handler and never reach the auth branch
    #     below. Everything they do is decided in `slack_oauth` (the IP rate
    #     limit, the state bind, the bounded exchange); this branch only routes,
    #     and `handle_get` answering None (a declared route with nothing behind
    #     it) falls through to the deny-by-default 404 rather than being served.
    if route.public:
        # Function-local: `slack_oauth` imports THIS module for its response
        # constructors and the two path constants, so a module-top import here
        # would be circular. Every reach into `commands`/`telemetry` from this
        # module is local for the same shape of reason.
        from . import slack_oauth
        answered = slack_oauth.handle_get(
            route.path, slack_oauth.parse_query(path), request.headers,
            client_ip, installations)
        if answered is not None:
            return _ack_only(answered)

    # 3a. Body cap is enforced on the raw bytes BEFORE any parsing.
    if body_too_large(request):
        body = b"payload too large"
        return _ack_only(HttpResponse(413, body, _text_headers(body)))

    # 3b. Authentication middleware on ALL non-health routes (deny-by-default).
    #     A declared route whose adapter is not constructed in this deployment
    #     (e.g. a Mattermost route before Piece 3) cannot be authenticated, so
    #     it is refused rather than served.
    adapter = adapters.get(route.platform)
    if adapter is None or not adapter.verify(request):  # type: ignore[attr-defined]
        from . import telemetry
        telemetry.log_event("auth.failed", {"platform": route.platform,
                                             "path": path})
        telemetry.increment("auth_failures")
        body = b"unauthorized"
        return _ack_only(HttpResponse(401, body, _text_headers(body)))

    # 3c/5. Parse the verified request into a command. The adapter owns all
    #     platform parsing (Slack types stop at the adapter), so this single
    #     call is also where the workspace id the rate limiter keys on comes
    #     from — the off-limits Slack adapter exposes no lighter extractor. A
    #     malformed payload is answered with a friendly 200, never a crash.
    try:
        command = adapter.to_command(request)  # type: ignore[attr-defined]
    except ValueError as exc:
        return _ack_only(_ack_reply(f"unsupported action: {exc}", adapter, request,
                                    decided=False))

    # 3d. Per-workspace rate limit. Shedding here — after cheap parsing but
    #     before the repository is touched — is what makes one noisy workspace
    #     degrade itself rather than every game (req~sec.api~1).
    workspace_id = command.args.get("workspace_id") or command.channel_id
    if rate_limited(workspace_id, request.received_at):
        body = b"rate limit exceeded"
        headers = _text_headers(body)
        headers["Retry-After"] = str(_RATE_WINDOW_SECONDS)
        return _ack_only(HttpResponse(429, body, headers))

    # 3e. Lazy self-install. A valid signature proves this event is from a
    #     workspace this app serves, so ensure an installations row exists for
    #     its (platform, workspace_id) BEFORE route() — a real deployment seeds
    #     none, and create's resolve_installation would otherwise deny the game
    #     with "the app is not installed for this workspace".
    #
    #     For Slack the decision is the adapter's (`decide_install`), because
    #     ONLY it holds the per-workspace seam: the config token may self-install
    #     for ITS OWN workspace and nothing else. A foreign workspace gets no
    #     reference, and the request is answered with a clear "install Dalmuti
    #     here" ack rather than a silent post with a token that workspace never
    #     granted — a config token posting into a foreign workspace fails at
    #     Slack and reaches nobody.
    install_workspace = command.args.get("workspace_id")
    token_ref = _bot_token_ref(config, command.platform)
    decide = getattr(adapter, "installation_decision", None)
    if install_workspace and decide is not None:
        decision = decide(install_workspace)
        if not decision.installed and decision.token_ref is None:
            return _ack_only(_ack_reply(
                _INSTALL_HERE, adapter, request, decided=False))
        if decision.installed:
            token_ref = None
        else:
            token_ref = decision.token_ref
    if install_workspace and token_ref is not None:
        try:
            commands._require_repository().upsert_installation(
                command.platform, install_workspace, token_ref)
        except Exception as exc:
            # An unreachable datastore during the pre-route self-install must
            # answer like every other datastore fault: acknowledge, tell the
            # player it is transient, change nothing — never a raw 500 from
            # do_POST's catch-all (req~rt.backing-services~1's obstacle).
            # Log + counter, deliberately NOT an audit: the audit sink IS the
            # datastore that just failed.
            from . import telemetry
            telemetry.log_event("install.failed", {
                "platform": command.platform,
                "workspace_id": install_workspace,
                "error": f"{type(exc).__name__}: {exc}"})
            telemetry.increment("datastore_failures")
            return _ack_only(_ack_reply(
                "a temporary problem prevented handling this command; "
                "please try again", adapter, request, decided=False))

    # 4. Redelivery: route() looks up the (platform, event_id) receipt and
    #    replays the recorded outcome instead of re-executing, so a retry is
    #    idempotent whether or not the platform flags it. No special branch is
    #    needed here beyond letting route() run.

    # 5. Dispatch synchronously (route() is fast: one aggregate load + commit).
    #    The reply for the acting user is the fast ack; turn prompts are returned
    #    for the caller to deliver AFTER the ack is flushed (ack-then-deliver).
    try:
        dispatch = commands.route(command)
    except Exception as exc:
        # A raise out of route() before the ack is a datastore fault in
        # practice: route() answers every expected domain outcome as a
        # Dispatch, and what remains unguarded inside it are the repository
        # READS (the entry receipt, `load_by_channel`, `load_deadline`) and
        # the refusal/conflict AUDIT writes — the surfaces an outage reaches
        # directly on a workspace-less Mattermost action, which skips the
        # self-install canary above by pinned design, and on any request
        # whose fault begins mid-flight. Letting it propagate answered the
        # player with a raw 500 and the operator with nothing; the
        # backing-service obstacle requires the transient shape instead:
        # acknowledge, say it is temporary, change nothing. Log + counter,
        # deliberately NOT an audit — the audit sink IS the datastore that
        # just failed.
        from . import telemetry
        telemetry.log_event("route.failed", {
            "verb": command.verb, "platform": command.platform,
            "error": f"{type(exc).__name__}: {exc}"})
        telemetry.increment("datastore_failures")
        return _ack_only(_ack_reply(
            "a temporary problem prevented handling this command; "
            "please try again", adapter, request, decided=False))
    # `dispatch.command`, NEVER the pre-route `command` this function parsed.
    # route resolves a typed game TOKEN — a short code or a hex id — and
    # normalizes it to the game's id, and it does so with `dataclasses.replace`,
    # which returns a NEW object. Handing the pre-route reference onward left
    # the CODE in `args["game_id"]` for `_delivery_channel`, whose lookup is by
    # id: it resolved nothing and SUPPRESSED every view of the turn while this
    # ack claimed success. A code-named play committed, its board edit and the
    # next seat's prompt were dropped, and the channel showed the pre-play
    # table for hours. The routed command is also the one carrying the seat
    # route derived, so it is the right object for the ack as well.
    routed = dispatch.command
    reply = outcome_line(routed, dispatch.denial, dispatch.hand_after_play,
                         game_code=dispatch.game_code,
                         taxation=dispatch.taxation,
                         record=dispatch.record)
    views, spent_prompt = _typed_turn_followups(
        adapter, request, routed, dispatch, reply)
    # A TRANSIENT dispatch decided nothing — its denial answered a datastore
    # fault, nothing committed and no receipt was consumed — so the ack must
    # not retire the pressed prompt's controls. Every ordinary dispatch
    # (acceptance or refusal) stays decided.
    return HandleResult(
        response=_ack_reply(reply, adapter, request,
                            decided=not dispatch.transient),
        adapter=adapter, views=views, command=routed, spent_prompt=spent_prompt)


def _typed_turn_followups(
        adapter: object, request: InboundRequest, command: GameCommand,
        dispatch: "commands.Dispatch", reply: str,
        ) -> tuple[tuple[GameView, ...], SpentPrompt | None]:
    """The two follow-ups a TYPED play/pass/tax owes the acting player's DM.

    A button press gets both from the interaction response: the spent prompt
    is rewritten with the outcome appended and its controls cleared, and that
    rewrite IS the durable record. A typed slash command has no message
    binding, so its ack is ephemeral and vanishes on reload — and the spent
    prompt keeps its live buttons. This restores both halves for a typed turn:

    - a durable DM carrying the outcome line (a `Surface.RULES` view, the
      `_unlock_notices` precedent: verbatim private text through the existing
      delivery machinery), appended to the views; and
    - a `SpentPrompt` so `deliver_pending` rewrites the spent prompt in place.

    Neither applies to anything that is not a fresh, accepted, typed turn
    verb: a refusal leaves the prompt live and valid; a replay
    (`dispatch.replayed` — the entry receipt, the CAS loser, or `_refuse`'s
    accepted-receipt re-read, the last of which CARRIES a record) is the
    original commit's receipt, already followed up once; a query commits no
    turn; and a button press has the interaction response doing both halves.
    """
    # The verbs that retire a prompt the actor just answered: the three
    # turn verbs, plus the two revolution answers — their declaration prompt
    # is a TURN_PROMPT like any other, and they are deliberately typeable for
    # exactly the lost-prompt case this feature exists for.
    turn_verbs = ("play", "pass", "tax",
                  "declare_revolution", "decline_revolution")
    if (command.verb not in turn_verbs
            or dispatch.denial is not None
            or dispatch.record is None
            or dispatch.replayed
            or getattr(adapter, "is_interaction", lambda r: False)(request)):
        return dispatch.views, None
    # `dispatch.record.game_id`, never `command.game_id`: an unqualified typed
    # command resolves its game by CHANNEL and carries game_id="", so the view
    # and the spent prompt would name no game and be dropped at delivery
    # (no record loads) and skipped at rewrite (no row loads).
    game_id = dispatch.record.game_id
    durable = GameView(game_id=game_id,
                       game_version=dispatch.record.version,
                       audience_id=command.actor_id,
                       surface=Surface.RULES, text=reply)
    # `actor_committed_version`, never `record.version`: the auto-pass cascade
    # rebinds the record to the post-cascade aggregate, so the final record's
    # version can sit several bumps past the actor's own commit — and the
    # exact guard would then reject the very prompt the player acted on (the
    # DEFAULT-settings shape: a typed play followed by forced passes).
    own_version = dispatch.actor_committed_version
    spent = None if own_version is None else SpentPrompt(
        game_id=game_id, player_id=command.actor_id,
        committed_version=own_version, outcome_text=reply)
    return dispatch.views + (durable,), spent



def _ack_only(response: HttpResponse) -> HandleResult:
    """A HandleResult that acknowledges and has nothing to deliver — every
    pre-dispatch outcome (404/health/413/401/unsupported/rate-limited)."""
    return HandleResult(response=response, adapter=None, views=(), command=None)


def deliver_pending(result: HandleResult) -> None:
    """Deliver a planned result's outbound views.

    Called by `App.do_POST` AFTER the ack has been written and flushed to the
    client (ack-then-deliver, FIX A), so outbound platform latency — bounded by
    the adapter's own exchange deadline — can never delay the acknowledgement. A
    delivery fault is swallowed by `_deliver_views`, so it never fails the turn
    that was already acknowledged.

    `handle()` (the test wrapper) also reaches here, so the spent-prompt
    retirement runs in the one place both the production and test paths share.

    The rewrite runs BEFORE the view delivery, because a committed turn can
    re-prompt its OWN actor in the same delivery batch (a typed partial `tax`
    re-prompts the taxed seat; an auto-pass cascade hands the lead back): the
    re-prompt's `_save_prompt` would overwrite the row with the fresh
    same-version-or-newer post first, and the rewrite's version guard would
    then skip — leaving the post the player acted on unretired. Rewriting
    first reads the row as the turn found it (the spent prompt), retires it,
    and the re-prompt's save then records the fresh post that replaces it.
    """
    _rewrite_spent_prompt(result)
    _deliver_views(result.adapter, result.views, result.command)


def _rewrite_spent_prompt(result: HandleResult) -> None:
    """Retire the DM prompt a typed play/pass/tax acted on, in place.

    A button press rewrites the prompt via the interaction response; a typed
    command carries no message binding, so this does it after the commit: load
    the player's stored prompt, and when it is the one just acted on (rendered
    at exactly the loaded version, `committed_version - 1`), rewrite it as its
    own text plus the outcome line with the controls cleared. Best-effort throughout: a missing store
    method, a delivery fault, or a prompt already superseded all leave the turn
    alone — the durable DM outcome line (a view in `result.views`) still
    carries the record. A post the platform says is GONE is forgotten so the
    next delivered prompt re-establishes the row instead of failing forever.
    """
    from . import telemetry

    spent = result.spent_prompt
    if spent is None or result.adapter is None:
        return
    rewrite = getattr(result.adapter, "rewrite_spent_prompt", None)
    if rewrite is None:
        return
    repo = commands._require_repository()
    load = getattr(repo, "load_prompt_message", None)
    if load is None:
        return
    try:
        prompt = load(spent.game_id, spent.player_id)
    except Exception as exc:
        telemetry.log_event("delivery.prompt_store_error",
                            {"game_id": spent.game_id, "error": str(exc)})
        return
    # Exactly one below the commit: the version the command loaded and
    # acted from. Older rows are stale-era prompts (their successors were
    # ephemeral and recorded nothing) — rewriting one would re-retire a dead
    # post on every later typed turn; newer rows are not the acted-on prompt.
    if (prompt is None
            or prompt.game_version != spent.committed_version - 1):
        return
    text = f"{prompt.text}\n{spent.outcome_text}"
    try:
        delivered = rewrite(prompt.message_ref, text)
    except Exception as exc:
        telemetry.increment("platform_api_failures")
        telemetry.log_event("delivery.prompt_rewrite_error",
                            {"game_id": spent.game_id, "error": str(exc)})
        return
    if getattr(delivered, "delivered", True) is False:
        telemetry.increment("platform_api_failures")
        delete = getattr(repo, "delete_prompt_message", None)
        if (_board_message_is_gone(getattr(delivered, "error", None))
                and delete is not None):
            # Predicated on the loaded ref: a concurrent delivery may have
            # recorded a fresher prompt between this row's load and the failed
            # rewrite, and forgetting THAT row would orphan a live prompt.
            # The delete is itself best-effort — a failure here costs one more
            # failed rewrite later, logged then.
            with suppress(Exception):
                delete(spent.game_id, spent.player_id, prompt.message_ref)


_INSTALL_HERE = (
    "Dalmuti is not installed for this workspace. An admin can install it at "
    f"{SLACK_INSTALL_PATH}.")


def _bot_token_ref(config: AppConfig, platform: str) -> str | None:
    """An opaque installation token reference for a platform, or None when the
    config carries no token for it.

    Returning None means "do not self-install": an unconfigured platform (no
    token in the config) must never create an installations row. The reference
    is intentionally opaque (`config:<platform>`), not the raw secret — v1 is a
    single configured app per platform, so the stored value only needs to mark
    which config a workspace was self-installed under; per-workspace OAuth
    tokens are a follow-up (req~sec.authn~1)."""
    if platform == "slack" and config.slack_bot_token:
        return f"config:{platform}"
    if platform == "mattermost" and config.mattermost_token:
        return f"config:{platform}"
    return None


def health(ready: bool, counters: dict[str, int]) -> HttpResponse:
    """Serve the health endpoint.

    Postcondition: reports ready only when every constructed dependency passed
    its readiness check — the endpoint never
    claims health the process cannot deliver
    (delegated to req~rt.build-release-run~1).
    Postcondition: includes current counter values
    (delegated to req~ops.observability~1).
    """
    payload: dict[str, object] = {"status": "live", "ready": ready}
    payload.update(counters)
    body = json.dumps(payload).encode("utf-8")
    # 503 when not ready, not just a `ready: false` body: the status line is
    # what a platform healthcheck keys on, and this route-uniform branch
    # carries the same contract as the composition root's do_GET.
    return HttpResponse(200 if ready else 503, body, _json_headers(body))


# Fixed-window counter, keyed by workspace: {workspace_id: (window, count)}.
# Process-local by design (YAGNI): the limiter defends one process against a
# noisy workspace; a distributed limiter is a scaling concern this service does
# not yet have (req~sec.api~1). Only the current window per workspace is kept,
# so the map stays bounded by the number of recently-active workspaces.
_RATE_STATE: dict[str, tuple[int, int]] = {}

_RATE_LOCK = threading.Lock()
"""Serializes every read-modify-write of `_RATE_STATE`. The server handles
requests on separate threads (`ThreadingHTTPServer`), so an unlocked
check-then-act lost concurrent increments — undercounting is a limiter
BYPASS, the opposite of shedding — and the cleanup sweep iterating the dict
while another thread inserted raised RuntimeError, turning a rate-limited
burst into 500s."""


def rate_limited(workspace_id: str, now: str) -> bool:
    """Whether this workspace has exceeded its inbound rate.

    Postcondition: True sheds the request with a retry-after response, so one
    noisy workspace degrades itself rather than every game
    (req~sec.api~1).
    Postcondition: thread-safe — concurrent calls for one workspace count
    every request exactly once, so the limit binds under the threaded server
    exactly as it does serially.
    """
    try:
        epoch = float(now)
    except (TypeError, ValueError):
        epoch = time.time()
    window = int(epoch // _RATE_WINDOW_SECONDS)
    with _RATE_LOCK:
        # Drop every entry from a CLOSED window. Counting is per fixed window,
        # so a stale entry can never change a later decision — it only occupied
        # memory, unboundedly, keyed by a value the caller influences.
        if any(stored != window for stored, _count in _RATE_STATE.values()):
            for key in [k for k, (stored, _c) in _RATE_STATE.items()
                        if stored != window]:
                del _RATE_STATE[key]
        prev_window, count = _RATE_STATE.get(workspace_id, (window, 0))
        count = count + 1 if prev_window == window else 1
        _RATE_STATE[workspace_id] = (window, count)
        return count > RATE_LIMIT_PER_WORKSPACE_PER_MINUTE


def body_too_large(request: InboundRequest) -> bool:
    """Whether the body exceeds the configured cap.

    Postcondition: evaluated before parsing
    (delegated to req~sec.input-validation~1).
    """
    return len(request.body) > MAX_BODY_BYTES


# --- reply rendering -------------------------------------------------------

_CONFIRMATIONS: dict[str, str] = {
    "create": "Game opened in this channel. Others can now join.",
    "join": "You've taken a seat.",
    "leave": "You've left the game.",
    "start": "The game has started.",
    "cancel": "The game has been cancelled.",
    # A claim's own ack, not the generic "Done: claim_host." fallback: the
    # claimant needs told the controls are now theirs, not merely that
    # something happened (Finding 1, req~dom.dalmuti4.lobby~1).
    "claim_host": "You now hold the host controls.",
    # `play` is absent on purpose: its ack names the set and the remainder, so
    # it is rendered per play by `_play_confirmation` rather than looked up.
    "pass": "You passed.",
    # Both halves of GD-023's choice get a real ack rather than the generic
    # "Done: {verb}." fallback: each one settles the whole table's exchange for
    # the deal and is irreversible (GD-025a), so the acting player needs to be
    # told which way it went, not merely that something happened.
    "declare_revolution": "Revolution called — taxation is cancelled for this deal.",
    "decline_revolution": "Declined. The exchange stands for this deal.",
    "hand": "Your hand is on the way.",
    # Names WHERE the content lands, like `hand`'s ack: the rules arrive as a
    # separate DM after this ack, and an ack that reads as the whole answer
    # ("Here are the rules.") left players staring at it waiting for rules.
    "rules": "The Rules have been sent via DM.",
    "pick": "Choose how many.",
}


ACCEPTED_MARKER = "✅ "
REFUSED_MARKER = "🚫 "
_UNMARKED_VERBS = frozenset({"help", "status", "achievements", "config"})

def outcome_line(command: GameCommand, denial: str | None,
                 hand_after_play: dict[int, int] | None,
                 game_code: str | None = None,
                 taxation: object | None = None,
                 record: GameRecord | None = None) -> str:
    """The one line a dispatched command adds to the acting player's DM.

    Postcondition: exactly one line, marked as accepted or refused. A refused
    press consumed the player's click as surely as an accepted one, so it owes
    the same record.
    Postcondition: `_UNMARKED_VERBS` carry no marker. Their whole answer IS
    their reply — a multi-line document or report — and stamping an outcome
    marker on the first line of one would present it as the result of a turn.
    A REFUSED one still carries the refused marker, because a refusal is a
    one-line outcome whatever the verb.
    Postcondition: an accepted `create` naming a code appends it, and one
    without a code says nothing about codes rather than printing a placeholder.
    A REFUSED create names none either — a code for a game that was not created
    would be a token naming nothing.
    """
    if denial is not None:
        return f"{REFUSED_MARKER}{denial}"
    if command.verb in _UNMARKED_VERBS:
        return _confirmation(command, hand_after_play, taxation, record)
    line = (f"{ACCEPTED_MARKER}"
            f"{_confirmation(command, hand_after_play, taxation, record)}")
    if command.verb == "create" and game_code:
        # Only `create`, and only the ONE moment a player can act on it. Every
        # other verb is acting on a game they already reached, so repeating the
        # code on each ack would be noise on every turn.
        line += f" Game code: {game_code}."
    return line



def _confirmation(command: GameCommand,
                  hand_after_play: dict[int, int] | None = None,
                  taxation: object | None = None,
                  record: GameRecord | None = None) -> str:
    """The acting user's success message for a command with no denial.

    `help` is the one verb whose whole answer IS the acknowledgement. Every
    other reply here confirms something that happened and leaves the content to
    a delivered view; help has nothing to confirm and no state to read, and
    routing it through the private-delivery path would make the command that
    explains the game depend on the machinery most likely to be misconfigured.

    `play` is the one verb whose ack carries CONTENT rather than a fixed
    sentence: it is the only message the acting player is shown at the moment
    they act, and on Mattermost the press rewrites the prompt that listed their
    cards, so a fixed sentence leaves them unable to see their own last move.
    `hand_after_play` is `commands.Dispatch`'s, so the ack is built from what
    the engine returned rather than from a second state read.
    """
    if command.verb == "help":
        return commands.help_text()
    if command.verb == "config":
        return _config_reply(command, record)
    if command.verb == "status":
        return _status_summary(command, record)
    if command.verb == "achievements":
        return _achievements_page(command)
    if command.verb == "play":
        return _play_confirmation(command, hand_after_play, _variant_of(record))
    if command.verb == "tax" and taxation is not None:
        return presentation.render_taxation_ack(taxation.sent,
                                                taxation.refused,
                                                _variant_of(record))
    return _CONFIRMATIONS.get(command.verb, f"Done: {command.verb}.")


def _config_reply(command: GameCommand,
                  record: GameRecord | None) -> str:
    """`config`'s whole answer in its three shapes: the static help text, the
    current settings, or the confirmation of a change.

    `help` is answered before any game is loaded, so `record` is None there
    and the text needs none. The show and setter shapes read the settings
    from `commands.Dispatch.record` — the aggregate the router already read
    (committed, for a change) — so the answer cannot describe a game that
    moved between the read and the render.
    """
    if command.args.get("text", "").strip() == "help":
        return commands.config_help_text()
    setter_shape = bool(command.args.get("text", "").split())
    if record is None:
        # A receipt replay of an accepted setter answers from the receipt
        # alone (no record is loaded), and naming the new settings without
        # the committed record would be a guess — answer the acceptance in
        # the receipt's own words instead. The show shape cannot reach here
        # through a replay (queries write no receipts), so its honest answer
        # for a record-less read stays the transient-fault sentence.
        if setter_shape:
            return "✅ Settings updated."
        return "The table could not be read just now; please try again."
    if not setter_shape:
        return presentation.settings_line(record.state)
    # The setter is the one config shape that is an OUTCOME rather than a
    # document, so it carries its own accepted marker — `config` sits in
    # `_UNMARKED_VERBS` for the show/help shapes, whose whole answer is the
    # reply.
    return "✅ Settings updated — " + presentation.settings_line(record.state)


def _status_summary(command: GameCommand,
                    record: GameRecord | None) -> str:
    """`status`'s whole answer: the table in the board's words, plus the
    caller's hand, plus whether a prompt is on its way.

    Built from `commands.Dispatch.record` — the aggregate the router already
    read — rather than from a second load, so the summary cannot describe a
    game that moved between the two.
    """
    if record is None:
        return "The table could not be read just now; please try again."
    state = record.state
    seat = _seat_of(state, command.actor_id)
    window = state.get(engine_game.TAXATION_WINDOW_KEY) or {}
    return presentation.render_status(
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id=command.actor_id, surface=Surface.TURN_PROMPT),
        engine_game.public_projection(state), _hand_for_seat(state, seat),
        game_token=record.game_code,
        taxation_owed=sum(1 for owed in window.values() if int(owed) > 0),
        prompt_resent=seat is not None and commands._awaited_from(state, seat))


def _achievements_page(command: GameCommand) -> str:
    """`achievements`'s whole answer: the caller's badges, read here and now.

    Built on the ack rather than delivered as a view, because the verb is
    gameless: a `GameView` carries a game id and the delivery path loads that
    game to find its channel, so a browse in an empty channel would be dropped
    by design. The ack is private on both platforms and needs no game at all.

    Every absence is the EMPTY page, never an error: a workspace that has never
    created a game has no installations row (they are made lazily), and a
    repository may not carry these reads at all — the `getattr` probe every
    optional repository method in this system uses. Both mean the same true
    thing, which is that this player has no record yet.

    BOTH reads are probed, which is the difference between a missing method and
    a broken datastore. An absent one raises `AttributeError`, and inside the
    fault handler below that is indistinguishable from a driver failure: an
    unprobed read would answer every player "your badges could not be read" and
    would say so in the operator's fault counter, for a defect that is a code
    shape and nothing to do with the datastore.

    A read that EXISTS and fails is the one case that does not degrade to the
    empty page: telling a player with badges that they have none is worse than
    telling them the read did not work, and an operator is owed the counter.
    """
    repo = commands._require_repository()
    stats: dict[str, int] = {}
    claims: dict[str, int] = {}
    resolver = getattr(repo, "resolve_installation", None)
    loader = getattr(repo, "load_achievement_state", None)
    if resolver is not None and loader is not None:
        try:
            installation_id = resolver(command.platform,
                                       command.args.get("workspace_id", ""))
            if installation_id is not None:
                stats, claims = loader(installation_id, command.actor_id)
        except Exception as exc:
            # Log + counter, deliberately not an audit: the audit sink IS the
            # datastore whose read just failed (the same argument `create`'s
            # datastore-fault branch makes).
            from . import telemetry
            telemetry.log_event("achievements.read_failed", {
                "actor_id": command.actor_id, "platform": command.platform,
                "error": f"{type(exc).__name__}: {exc}"})
            telemetry.increment("datastore_failures")
            return "Your badges could not be read just now; please try again."
    rows: list[AchievementRow] = achievements.evaluate(stats, set(claims))
    return presentation.render_achievements_page(
        rows, achievements.CATEGORIES,
        category=command.args.get("text", ""), claim_seqs=claims)


def _variant_of(record: GameRecord | None) -> Variant | None:
    """The variant an ack's ranks belong to, or None.

    An ack names cards, and what a rank is CALLED is variant-specific — President
    numbers its ranks 3..15 as an encoding of 3-10/J/Q/K/A/2. None means render
    the numbers, which is Great Dalmuti's own rendering, so an ack built without
    a record degrades to the pre-existing text rather than to a placeholder.
    """
    if record is None:
        return None
    try:
        return Variant(str(record.state.get("variant")))
    except ValueError:
        return None


def _play_confirmation(command: GameCommand,
                       hand_after_play: dict[int, int] | None,
                       variant: Variant | None = None) -> str:
    """The accepted play's ack, naming the set and what the seat has left.

    The set comes from the command's own arguments, which `route` has already
    put through `engine.game.proposal_from_command` — an accepted play always
    carries an integer rank and count, so the guard below is for a caller that
    has not routed one rather than for a reachable acceptance. Its fixed
    sentence is deliberately NOT one the live harness recognizes
    (`scripts/mm_demo_game.py`'s `SUCCESS_ACKS` / `PLAY_ACK_MARKER`): reaching
    it means the ack lost the play it is acknowledging, which is a defect the
    harness should report rather than absorb.
    """
    try:
        rank = int(command.args["rank"])
        count = int(command.args["count"])
    except (KeyError, TypeError, ValueError):
        return "Your set was played."
    wilds = int(command.args.get("wilds") or 0)
    return presentation.render_play_ack(rank, count, wilds, hand_after_play,
                                       variant)


def _ack_reply(text: str, adapter: "PlatformAdapter",
               request: InboundRequest, *, decided: bool = True) -> HttpResponse:
    """The fast ack shown to the acting user (ephemeral to them).

    Delegates the body to `adapter.acknowledge(request, text)` so the protocol
    member that req~dom.dalmuti4.adapter-slack~1's obstacle names ("the
    adapter shall acknowledge immediately") is the mechanism, not a
    platform-agnostic body built here while the declared member sat
    unreachable. Both call sites in `plan()` already have an adapter and the
    inbound request in scope, so there is no fallback branch here that
    fabricates one.

    `decided=False` marks an ack answering an UNDECIDED event — a parse
    failure or a datastore fault — which must not retire the pressed
    prompt's controls: nothing committed, the buttons are still live, and
    the player's retry is the button they just pressed.
    """
    body = adapter.acknowledge(request, text, decided=decided)  # type: ignore[attr-defined]
    return HttpResponse(200, body, _json_headers(body))


def _as_intent_version(view: GameView) -> ViewIntent:
    """The minimal intent `presentation.is_stale` needs to compare versions.

    `is_stale` reads only `game_version`; building a full intent here would
    mean rendering before deciding whether to discard.
    """
    return ViewIntent(kind="board", audience=Audience.PUBLIC,
                      channel_id="", recipient_id=None, text="",
                      actions=(), game_version=view.game_version)


def _deliver_views(adapter: object, views: tuple[GameView, ...],
                   command: GameCommand | None) -> None:
    """Best-effort deliver each turn prompt / board / announcement view caused
    by an HTTP-dispatched command.

    Thin wrapper over `_deliver_views_for_channel`: this is the only caller
    that HAS a `GameCommand`, so it is the only place `picked_rank` (a `pick`
    command's render-narrowing rank) and the delivery channel
    (`_delivery_channel`, which reads a named game's own channel rather than
    the one the command was typed in) are derived. Every other behavior —
    render, the board stale-discard guard, update-in-place delivery,
    telemetry — lives in the shared helper so the scheduler's tick-caused
    views (`app._build_view_sink`) get IDENTICAL treatment (req~ux.presentation~1).

    Every pre-dispatch outcome (404/health/413/401/unsupported/rate-limited)
    passes `command=None` ALONGSIDE `views=()` (`_ack_only`), never one
    without the other. The guard below checks `command is None` explicitly,
    not just `not views`, so a future construction site that broke that
    pairing would still be refused here rather than crashing on
    `command.verb` — there is no mypy target over this module to catch such
    a mismatch at construction time instead."""
    if not views or command is None:
        return
    # Only a `pick` supplies a render-narrowing rank. `play` also carries a
    # "rank" arg, and it must NOT narrow the next seat's prompt.
    rank_arg = command.args.get("rank") if command.verb == "pick" else None
    picked_rank = int(rank_arg) if rank_arg and rank_arg.isdigit() else None
    channel_id = _delivery_channel(command)
    if channel_id is None:
        return
    _deliver_views_for_channel(adapter, views, channel_id,
                               picked_rank=picked_rank,
                               delivering_platform=command.platform)


def _delivery_channel(command: GameCommand) -> str | None:
    """The channel a command's views belong in.

    Where the command was TYPED, except when it named a game somewhere else.
    `/dalmuti play <rank> <count> [wilds] <game_id>` is typed in a private DM, and the
    public board and announcements that follow the turn belong at the table,
    not in one player's DM. Delivering them to the DM would also record the DM
    as the board's channel (`_save_board`), after which every later board
    update in that game targets it.

    Postcondition: None when a named game's channel cannot be resolved, and
    None SUPPRESSES delivery. Falling back to the command's own channel is
    precisely the write that poisons the board row, and the suppression is
    self-healing — the next committed turn re-delivers from the game's own
    channel.
    """
    from . import telemetry

    named = command.args.get("game_id", "")
    if not named:
        return command.channel_id
    try:
        channel = commands._require_repository().channel_of(named)
    except Exception as exc:
        telemetry.log_event("delivery.channel_unresolved",
                            {"game_id": named, "error": str(exc)})
        return None
    if not channel:
        telemetry.log_event("delivery.channel_unresolved", {"game_id": named})
        return None
    return str(channel)


def _deliver_views_for_channel(adapter: object, views: tuple[GameView, ...],
                               channel_id: str,
                               picked_rank: int | None = None,
                               delivering_platform: str | None = None) -> None:
    """Best-effort deliver each turn prompt / board / announcement view to one
    channel through one adapter.

    The shared per-view body behind BOTH outbound view-delivery paths: the
    HTTP request/response cycle (`_deliver_views`, which has a `GameCommand`
    to pull `channel_id` and `picked_rank` from) and the scheduler's
    tick-caused views (`app._build_view_sink`, which has no `GameCommand` at
    all — only the game's stored channel, passed directly). Factoring this out
    is what makes a scheduler-caused board update (auto-pass, host escalation)
    share the SAME update-in-place bookkeeping as an HTTP-caused one, instead
    of posting a duplicate board every tick (req~ux.presentation~1).

    Each view is rendered from the game's CURRENT persisted state (the
    non-prompt surfaces prime one batch load per game and then re-read the
    table fresh per view, and each turn prompt reads the table fresh on
    its own — a prompt lands actionable
    controls in a player's DM, so its staleness check reads the table NOW
    rather than a value cached before an earlier view in the same batch was
    delivered) into an audience-correct,
    non-leaking ViewIntent via the real
    presentation renderers, then delivered. Every step is wrapped: a state that
    cannot be loaded or a delivery that fails is skipped — a delivery fault
    must never fail the already-acknowledged turn (req~q.performance~1), and a
    failed private delivery is the adapter's terminal outcome, never
    downgraded to a public post (req~q.security~1).

    Telemetry: a render fault logs `delivery.render_error` with the game id and
    the error; a delivery fault (raised or `delivered=False`) advances the
    `platform_api_failures` counter — but neither failure ever fails the
    already-acknowledged turn (req~q.performance~1)."""
    from . import telemetry
    deliver = getattr(adapter, "deliver", None)
    if deliver is None or not views:
        return
    records: dict[str, GameRecord | None] = {}
    for view in views:
        board = None
        try:
            if view.surface is Surface.TURN_PROMPT:
                # A prompt lands actionable controls in a player's DM, so its
                # staleness check reads the table NOW rather than a value
                # cached before an earlier view in the same batch was
                # delivered: a mixed batch can sit across a commit (the
                # escalation announcement first, then the lead's re-prompt,
                # while the lead types in another thread), and a cached record
                # would still name the pre-commit version — the guard would
                # pass, a dead prompt would be delivered, and its row recorded
                # at a version the durable state has already left. The fresh
                # read is the prompt's ONLY read — priming the batch cache for
                # a prompt would be one load its fresh read immediately
                # replaces — and a SUCCESSFUL one refreshes the cache, so
                # nothing later in the batch renders from older state than
                # this check just saw. A failed load answers None — a
                # deleted game, the gone sentinel — and either skips THIS
                # prompt alone: neither is written into the cache,
                # because later same-game surfaces (the trailing board)
                # keep rendering from whatever the cache holds rather than
                # inherit one prompt's transient read fault.
                record = _load_record(view.game_id)
                if isinstance(record, GameRecord):
                    records[view.game_id] = record
                elif record is _GAME_GONE:
                    continue
            else:
                if view.game_id not in records:
                    loaded = _load_record(view.game_id)
                    # The gone sentinel is never cached: the cache feeds
                    # renderers, and a deleted game has nothing left to
                    # render — it primes None so every later same-game
                    # view of the batch skips.
                    records[view.game_id] = (loaded
                                             if isinstance(loaded, GameRecord)
                                             else None)
                record = records[view.game_id]
            if record is None:
                continue
            # Two classes of non-prompt view, one never-deliver-stale
            # contract with opposite consequences. STATE-DERIVED views —
            # the board's table, a text-less announcement's standings, a
            # hand view's cards — render from the table NOW while carrying
            # the VIEW's version, so a table NEWER than the view must not
            # deliver: a batch can sit across a commit — a prompt's platform
            # call races the lead's typed turn in another thread — and
            # delivering would publish text from the newer state under the
            # older version: for the board, a later board at the same older
            # version then passes the stored-message guard and regresses the
            # platform message; for an announcement or hand, the wrong
            # boundary's or seat's words go out under the old stamp.
            # VERBATIM views — a RULES digest or durable outcome DM, an
            # announcement carrying its own text, a HAND carrying a settle
            # note — print words minted at
            # commit time: nothing the table did afterwards can make them
            # wrong, and the commit that moved the table re-appends ITS OWN
            # views, never the earlier actor's outcome line or badge
            # notice, so a version skip would silently lose committed text
            # nothing re-issues — they deliver on a newer table. Both
            # classes read the table FRESH here, not the batch cache — the
            # cache names the version an earlier view saw, and the whole
            # point is what moved since. One-directional:
            # production mints views from the committed record, so a view can
            # never lead the table, and a hand-minted newer view (a test
            # fixture probing a stored-message guard in isolation) still
            # delivers.
            if view.surface is not Surface.TURN_PROMPT:
                fresh = _load_record(view.game_id)
                if isinstance(fresh, GameRecord):
                    record = fresh
                    records[view.game_id] = fresh
                # A confirmed deletion stops every later view of the batch,
                # verbatim ones included — there is no game left to deliver
                # even immutable text for. A TRANSIENT fault answers None
                # instead and keeps the fail-open shape: the view renders
                # from the batch cache rather than going dark on a blip.
                if fresh is _GAME_GONE:
                    continue
                if (fresh is not None and _renders_from_state(view)
                        and fresh.version > view.game_version):
                    continue
            if view.surface is Surface.BOARD:
                board = _load_board(view.game_id)
                if not _board_delivery_is_ours(view, board, channel_id):
                    continue
            if (view.surface is Surface.TURN_PROMPT
                    and record.version != view.game_version):
                # A queued ACTIONABLE prompt whose game has since moved —
                # checked against the FRESH read above, so "since moved"
                # includes a commit that landed between this batch's own
                # views. Rendering it now derives current controls from the
                # freshly loaded `record.state` while stamping the OLD
                # version into `ViewIntent.game_version` — which Mattermost
                # signs into every button as its `v` claim — so each
                # delivered control would answer `stale_capability` the
                # moment it was pressed: dead buttons, guaranteed at render
                # time. For the typed-turn and escalation shapes the commit
                # that advanced the game also queued the awaited seat's own
                # fresh prompt, so the discard costs nothing. A multi-seat
                # taxation window is the exception: a sibling pick's commit
                # re-prompts ONLY the picking seat, so a discarded sibling
                # picker has nothing queued — its recovery is the stale-press
                # reissue, a typed `tax`, the window reminder, or the stall
                # default. The same never-deliver-stale contract the board's
                # guard applies to the public surface.
                continue
            # The recap DM rides the prompt's own freshness validation: this
            # record just passed the discard above, so the recap describes
            # the same table the prompt renders — and the commit that
            # discarded a stale prompt also re-prompts, carrying its own
            # recap, so no window is delivered twice.
            deliver_recap(adapter, view, record, channel_id)
            intent = render_view(view, channel_id, record,
                                 picked_rank=picked_rank)
            if (view.surface is Surface.BOARD and board is not None
                    and board.message_ref):
                # An EMPTY stored ref is an adopted claim sentinel: there is
                # no message to update, so the intent posts anew exactly as
                # it does when no row exists at all.
                intent = replace(intent, message_ref=board.message_ref)
        except Exception as exc:  # a render fault must never fail the ack
            telemetry.log_event("delivery.render_error",
                                {"game_id": view.game_id, "error": str(exc)})
            continue
        # Whether the platform call itself RETURNED, however it answered.
        # The `except` below spans the bookkeeping after the delivery too, so
        # a fault in `_save_prompt` or a board correction would otherwise be
        # recorded as a lost notification for a prompt the player already has.
        call_returned = False
        try:
            result = deliver(intent)
            # The delivery clock, read the moment the platform call returns:
            # this is the player-visible ordering fact the prompt row floors
            # on, and a stamp taken at save time would order a paused-first
            # delivery's late save above a prompt the player saw later.
            completed_at = time.time()
            call_returned = True
            if getattr(result, "delivered", True) is False:
                telemetry.increment("platform_api_failures")
                _record_prompt_delivery_failure(view, record)
                if view.surface is Surface.BOARD and intent.message_ref:
                    # The platform refused an UPDATE of a message we hold an id
                    # for. Log it either way — the counter alone advances with
                    # nothing to diagnose from — but only FORGET the id when
                    # the platform says the message is gone. Clearing on any
                    # failure would make one transport timeout or one rate
                    # limit orphan the live board and post a second one on the
                    # next turn, which is the in-place board
                    # req~ux.presentation~1 requires broken by a transient.
                    error = getattr(result, "error", None)
                    telemetry.log_event("delivery.board_update_failed", {
                        "game_id": view.game_id, "error": error})
                    if _board_message_is_gone(error):
                        # Forgetting the id makes the next board a fresh post
                        # that re-establishes the row. Without it the row keeps
                        # pointing at a message that no longer exists (it is
                        # only ever rewritten on success), so the game's board
                        # is dead for its whole lifetime with no recovery path.
                        # But the verdict is only proof from the OWNING
                        # platform: `board_messages` is keyed by game_id alone,
                        # one row shared by every platform, and a non-owner's
                        # not-found (it has never heard of the channel) says
                        # nothing about the board on the platform hosting it —
                        # clearing on that verdict is what makes the owner post
                        # a duplicate on the next view.
                        if _clear_is_the_owners_verdict(view.game_id,
                                                        delivering_platform):
                            _clear_board(view.game_id)
            elif view.surface is Surface.BOARD:
                _save_board(view, channel_id, result)
                # EVERY behind-landing board save gets the check — claim
                # resolutions, takeover adoptions, and ordinary updates
                # alike; the re-read is one point read per board save.
                _correct_a_board_that_landed_behind(
                    adapter, view, channel_id, result)
            elif view.surface is Surface.TURN_PROMPT:
                _save_prompt(view, intent, result, completed_at)
        except Exception:  # a delivery fault must never fail the ack
            telemetry.increment("platform_api_failures")
            # A raised transport is a lost notification exactly as a refusal
            # is — req~dom.dalmuti4.notifications~1's obstacle does not
            # distinguish them, and the reminder sink records both. Only the
            # delivery call's own fault counts: past `call_returned` the
            # player has the prompt and the fault is in the bookkeeping.
            if not call_returned:
                _record_prompt_delivery_failure(view, record)
            continue


_MESSAGE_GONE_MARKERS = ("not found", "unable to find", "404")
"""What a platform says when the board post we hold an id for no longer exists.

Read off what each adapter actually puts in `DeliveryResult.error`, not guessed
at. Slack (`adapters/slack.py::SlackAdapter._call`) surfaces the raw Web API
error code — `message_not_found` for a chat.update against a deleted or unknown
`ts`, `channel_not_found` for a channel that is gone; both normalize to "not
found" once underscores are spaces. Mattermost
(`adapters/mattermost.py::_error_of`) surfaces the reply's `error`, else its
`message`, else its `status_code` — so its gone-class 404 arrives either as the
status code itself or as the error object's own not-found wording.

Everything else is treated as TRANSIENT and keeps the row: `transport error:
...` (both adapters' except branch), rate limits, permission errors, 5xx. The
asymmetry is deliberate. Failing to clear costs one more failed in-place update
next turn, logged every time; clearing wrongly orphans the board a game is
already using and posts a duplicate beside it."""


def _board_message_is_gone(error: object) -> bool:
    """Whether a failed board delivery means the STORED message no longer
    exists — the only condition under which its id may be forgotten.

    Postcondition: total and conservative. A missing or unrecognized error is
    not evidence of anything and answers False, so the stored board survives
    every failure the platform has not positively attributed to the message
    being gone."""
    if not error:
        return False
    text = str(error).lower().replace("_", " ").replace("-", " ")
    return any(marker in text for marker in _MESSAGE_GONE_MARKERS)


class _GameGone:
    """Sentinel type: the store answered KeyError — the game row is gone.

    A deletion is durable fact, unlike the transient fault `_load_record`
    answers with None, and the two demand opposite delivery behaviour: a
    deleted game delivers nothing further from any surface, while a faulty
    read keeps the batch's cached record rendering."""


_GAME_GONE = _GameGone()


def _load_record(game_id: str) -> GameRecord | None | _GameGone:
    """Load the game's current state for rendering.

    Answers `_GAME_GONE` when the store confirms the game no longer exists,
    `None` on a transient load fault, and the record otherwise. Delivery
    runs post-ack; a game that vanished between commit and delivery is
    simply not rendered rather than raising."""
    try:
        return commands._require_repository().load_game(game_id)
    except KeyError:
        return _GAME_GONE
    except Exception:
        return None


def _renders_from_state(view: GameView) -> bool:
    """Whether the view's renderer derives its text from the loaded record.

    BOARD's table, a plain HAND's cards, a text-less ANNOUNCEMENT's
    standings, and a RECAP's missed-play window render from the table
    NOW, so their delivery is
    version-guarded. RULES, a text-carrying ANNOUNCEMENT, and a HAND
    carrying its own note (a taxation settle notice, the only message
    telling a defaulted player which cards the system sent on their
    behalf) print `view.text` verbatim — words minted at commit time —
    and nothing re-issues them, so a version skip would convert a
    sub-second race into silent loss while preventing no staleness: the
    loop rebinds the record FRESH before rendering, so a note-carrying
    hand's cards half renders from the current table either way, and a
    hand records no row and carries no controls an older stamp could
    misplace."""
    return (view.surface is Surface.BOARD
            or view.surface is Surface.RECAP
            or (view.surface in (Surface.HAND, Surface.ANNOUNCEMENT)
                and not view.text))


def _board_delivery_is_ours(view: GameView, board: "BoardMessage | None",
                            channel_id: str) -> bool:
    """Whether this delivery should go ahead with the game's board.

    The three pre-delivery guards, one per case, all answering the same
    question so `_deliver_views_for_channel` asks it once.

    No stored board: there is no version to compare against, and both of two
    overlapping deliveries would POST a new one — two boards in the channel for
    the rest of the game. Claim the slot atomically instead; losing means
    another delivery is posting the first board right now, so this view is
    redundant and a later commit updates in place.

    A claim SENTINEL (empty `message_ref`): the read-absent race one step
    later. A delivery that loaded the sentinel used to pass the stale check —
    claim stamps the sentinel with the view's own version — attach the empty ref, and
    fresh-post a second board while the claimer's own POST was still in
    flight. The sentinel is someone else's live claim, so the answer is no —
    unless the claim is ABANDONED (its owner died between claiming and
    saving), which `take_over_board_claim` decides atomically by the row's
    age, keeping the crashed-claimer self-heal the sentinel's empty ref
    exists for.

    A stored board: discard a render older than it, never overwrite
    (req~ux.presentation~1). The comparison lives in `presentation.is_stale` so
    the documented helper is the mechanism rather than a parallel inline copy.
    """
    if board is None:
        return _claim_board(view.game_id, channel_id, view.game_version)
    if board.message_ref == "":
        return _take_over_board_claim(view.game_id)
    return not presentation.is_stale(_as_intent_version(view),
                                     board.game_version)


_BOARD_STORE_ERROR = "delivery.board_store_error"
"""Log event for a board-store read or write that failed.

All four board-store helpers are best-effort — a failure here must never fail
an already-acknowledged turn — so each is observable rather than silent, and
they share one event name so an operator greps for one string."""


def _load_board(game_id: str) -> "BoardMessage | None":
    """The stored public board for a game, or None if none was delivered."""
    from . import telemetry
    try:
        return commands._require_repository().load_board_message(game_id)
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": game_id, "error": str(exc)})
        return None


def _owes_taxation_return(state: dict, seat: int) -> bool:
    """Whether this seat still owes a freely-chosen taxation return."""
    window = state.get(engine_game.TAXATION_WINDOW_KEY) or {}
    return int(window.get(str(seat), 0)) > 0


def _plays_missed_by(record: GameRecord, seat: int) -> tuple[tuple, bool]:
    """The plays since this seat's last turn, INCLUDING that turn, plus
    whether newer rows were cut — or ((), False) when they cannot be read.

    The recap marks the seat's own last turn, so the window starts one
    sequence earlier than the watermark (plays_from is strict `sequence >`)
    and is ANCHORED there: the marked row is the window's oldest row and the
    cap drops the newest, so the marker survives however much play piles up.
    Best-effort, like every other read on the delivery path: a play log that
    cannot be queried costs the summary line, never the prompt itself. A
    prompt with no summary is worth far more than no prompt.
    """
    from . import telemetry

    state = record.state
    try:
        last = int(state.get("seat_last_sequence", {}).get(str(seat), 0) or 0)
        return commands._require_repository().plays_from(
            record.game_id, int(state.get("round_number", 1) or 1),
            last - 1 if last else last, limit=200)
    except Exception as exc:
        telemetry.log_event("delivery.play_log_error",
                            {"game_id": record.game_id, "error": str(exc)})
        return (), False


def _lead_sequences(record: GameRecord) -> tuple[int, ...] | None:
    """The round's lead sequences — the trick-numbering basis for the header
    and the recap — or None when the play log cannot be read, or when the
    round's rows predate the log recording leads (a count from the partial
    log would number the standing trick confidently and wrong).

    Best-effort on the same terms as `_plays_missed_by`: a fault costs the
    numbers, never the prompt.
    """
    from . import telemetry

    try:
        reader = getattr(commands._require_repository(), "lead_sequences",
                         None)
        if reader is None:
            return None
        return reader(record.game_id,
                      int(record.state.get("round_number", 1) or 1))
    except Exception as exc:
        telemetry.log_event("delivery.play_log_error",
                            {"game_id": record.game_id, "error": str(exc)})
        return None


def _record_prompt_delivery_failure(view: GameView,
                                    record: "GameRecord | None",
                                    repo: object = None) -> None:
    """Persist the audit row for a turn prompt the platform would not take.

    req~dom.dalmuti4.notifications~1's delivery-failure obstacle: a lost
    notification "shall be recorded". Only the TURN PROMPT is a notification —
    a board or a recap that fails is a surface the player can recover by
    looking, and the recap's own failure already logs `delivery.recap_failed`.

    `repo` overrides the process-global repository on the same terms as
    `_save_prompt`, and for the same reason: the scheduler's reminder sink is
    handed the repository it must deliver against because the global may be
    bound to another. A prompt row and the audit row for the same failed
    delivery must not land in two different stores.

    Best-effort in the same shape as every other side-effect on this path: a
    fault while recording a delivery fault must never fail the ack, so the
    audit write is caught exactly as the delivery around it is, and a
    repository double without `write_audit` is a no-op rather than an error.
    """
    from . import pacing, telemetry

    if view.surface is not Surface.TURN_PROMPT or record is None:
        return
    try:
        seat = _seat_of(record.state, view.audience_id)
        if seat is None:
            return
        event = pacing.record_delivery_failure(record, seat, delivered=False)
        if event is None:
            return
        store = repo if repo is not None else commands._require_repository()
        writer = getattr(store, "write_audit", None)
        if writer is not None:
            writer(event)
    except Exception as exc:
        telemetry.log_event("delivery.audit_error",
                            {"game_id": view.game_id, "error": str(exc)})


def _recap_intent(view: GameView, record: GameRecord) -> ViewIntent:
    """The private recap DM for the seat a view addresses.

    Renders the window `_plays_missed_by` anchors at the seat's watermark —
    the same anchors the prompt used to render inline — through
    `presentation.render_recap`. Empty text when nothing was missed or the
    seat cannot be resolved; `deliver_recap` treats empty as "no DM".

    Postcondition: PRIVATE, no actions, and within the message budget
    (`render_recap`'s own contract). `render_view` still injects the real
    channel and the game-code stamp around this.
    """
    state = record.state
    seat = _seat_of(state, view.audience_id)
    if seat is None:
        return presentation.render_recap(view, (), None,
                                         recipient=view.audience_id)
    watermark = int(
        state.get("seat_last_sequence", {}).get(str(seat), 0) or 0)
    recent, cut = _plays_missed_by(record, seat)
    return presentation.render_recap(
        view, recent, engine_game.public_projection(state),
        recipient=view.audience_id, variant=Variant(str(state["variant"])),
        watermark=watermark or None,
        lead_sequences=_lead_sequences(record), cut=cut)


def deliver_recap(adapter: object, view: GameView, record: GameRecord,
                  channel_id: str) -> None:
    """Deliver the recap DM immediately before the prompt view `view` renders.

    The delivery-time expansion point: both prompt-delivery loops —
    `_deliver_views_for_channel` here and the reminder sink in `app` — call
    this with a view whose record their own staleness guards have JUST
    validated as current, so the recap renders from the same fresh table
    as the prompt and cannot duplicate the newer commit's own recap.

    Skip-on-empty: a seat with nothing missed gets no noise DM, which also
    closes the race where the seat acts between mint and render (its window
    is then empty). A recap delivery fault never fails the prompt's own
    delivery: the counter and the surface-named event are the trace, the
    same half-delivery shape as the old elision but diagnosable.
    """
    from . import telemetry

    if view.surface is not Surface.TURN_PROMPT:
        return
    recap_view = GameView(game_id=view.game_id,
                          game_version=view.game_version,
                          audience_id=view.audience_id,
                          surface=Surface.RECAP)
    try:
        intent = render_view(recap_view, channel_id, record)
    except Exception as exc:
        telemetry.log_event("delivery.render_error",
                            {"game_id": view.game_id, "error": str(exc)})
        return
    if not intent.text:
        return
    try:
        result = adapter.deliver(intent)
    except Exception:
        result = None
    if result is None or getattr(result, "delivered", True) is False:
        telemetry.increment("platform_api_failures")
        telemetry.log_event("delivery.recap_failed", {
            "game_id": view.game_id, "surface": recap_view.surface.value})



def _claim_board(game_id: str, channel_id: str, game_version: int) -> bool:
    """Claim the right to post a game's first board, atomically.

    Returns True when this delivery won and should post. False means another
    delivery is posting the first board concurrently, so this one must not.

    Best-effort like its siblings, but its failure direction is the opposite:
    a repository that cannot answer (no `claim_board_slot`, or a raising
    store) returns True, so the board is still posted. A duplicate board is a
    cosmetic fault; a silently missing board is the game's only public
    surface gone."""
    from . import telemetry

    try:
        claim = getattr(commands._require_repository(), "claim_board_slot", None)
        if claim is None:
            return True
        return bool(claim(game_id, channel_id, game_version))
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": game_id, "error": str(exc)})
        return True


def _take_over_board_claim(game_id: str) -> bool:
    """Adopt an abandoned first-board claim, atomically.

    Returns True when the stored claim is stale and this delivery now owns
    it — the crashed-claimer self-heal. False means the claim is fresh (its
    owner's POST is in flight) and posting would be the duplicate-board race.

    Best-effort like `_claim_board`, but its failure direction is suppression:
    a repository that cannot answer (no `take_over_board_claim`, or a raising
    store) returns False. A sentinel proves some delivery claimed the slot
    moments ago, so the likely truth is a POST in flight — and unlike a
    swallowed absent-board post, a suppressed view here is retried by the
    next commit's board view, which re-asks against a row whose age keeps
    growing toward the takeover window."""
    from . import telemetry

    try:
        adopt = getattr(commands._require_repository(),
                        "take_over_board_claim", None)
        if adopt is None:
            return False
        return bool(adopt(game_id))
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": game_id, "error": str(exc)})
        return False


def _clear_is_the_owners_verdict(game_id: str,
                                 delivering_platform: str | None) -> bool:
    """Whether a platform's not-found verdict may delete the shared board row.

    `board_messages` is keyed by game_id alone — one row shared by every
    platform — so only the OWNING platform's \"this post is gone\" is proof of
    anything: a non-owner's not-found (it has never heard of the channel)
    says nothing about the board on the platform that hosts it. Ownership
    resolution is best-effort and fails SAFE: a repository that cannot name
    the owner (no `platform_of`, a lookup fault, a missing installation row)
    leaves the row intact, and the owning platform's next delivery repairs or
    re-establishes it — the safe direction beside the deliberate fan-out
    fallback `_adapters_owning` keeps for exactly those unresolved shapes.
    The scheduler sink names each target's platform per delivery, and the
    HTTP path names its own, which must BE the owner for its verdict to count
    (a Slack command naming a Mattermost game's code must not be able to
    retire that game's board row). A verdict carrying NO platform name is
    never the owner's — a caller that cannot name its platform cannot prove
    ownership, and the transient-lookup fault that once let a fan-out
    target's verdict stand in for the owner's is exactly the cell this
    closes.
    """
    resolve = getattr(commands._require_repository(), "platform_of", None)
    if resolve is None:
        return False
    try:
        owner = resolve(game_id)
    except Exception:
        return False
    if owner is None:
        return False
    return delivering_platform == owner


def _clear_board(game_id: str) -> None:
    """Forget a game's stored board message so the next one re-posts.

    Called only when the platform says the message we recorded is GONE
    (`_board_message_is_gone`) AND that verdict is the owning platform's
    (`_clear_is_the_owners_verdict` — the row is shared across platforms, so
    a non-owner's not-found must not delete it) — a deleted or expired board
    post — never on a
    transport timeout or a rate limit, which leave the row intact so the next
    turn retries the in-place update. Best-effort like its siblings: a failure
    here must never fail the already-acknowledged turn, and it is observable
    rather than silent."""
    from . import telemetry

    try:
        commands._require_repository().delete_board_message(game_id)
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": game_id, "error": str(exc)})


def _save_prompt(view: GameView, intent: ViewIntent, result: object,
                 delivered_at: float, repo: object = None) -> None:
    """Record a delivered DM turn-prompt so a later typed play/pass/tax can
    rewrite the spent prompt in place. Best-effort: a failure never fails the
    ack. Probed via `getattr` so a repository double without the method is a
    no-op rather than a logged AttributeError on every prompt delivery.

    `repo` overrides the process-global repository for callers that hold
    their own — the scheduler's reminder sink is handed the repository it
    must deliver against precisely because the global may be bound to
    another (a test's), and `_save_prompt` must record against the same one
    the delivery ran through.

    `delivered_at` is the wall clock at the delivery's COMPLETION, captured
    by the caller the moment `deliver` returns — never sampled here at save
    time. Two same-version deliveries can race (a `status` re-send against a
    reminder): the row must name whichever post reached the player last, and
    a save-time stamp would order by whichever save landed last instead — a
    delivery that completed first but saved last would overwrite the newer
    row with a later stamp. When the adapter's reply carries the PLATFORM
    SERVER's own timestamp (`DeliveryResult.delivered_order`), that value is
    preferred: it is one clock for every replica, where the captured local
    clock is per-process and two replicas with skewed clocks could mis-order
    the pair. The local stamp remains the fallback for replies that carry no
    platform timestamp."""
    from . import telemetry
    from .store import PromptMessage

    ref = getattr(result, "message_ref", None)
    if not ref:
        return
    holder = repo if repo is not None else commands._require_repository()
    upsert = getattr(holder, "upsert_prompt_message", None)
    if upsert is None:
        return
    # The platform server's stamp outranks the captured local clock (one
    # authority across replicas); the local clock is the fallback.
    order = getattr(result, "delivered_order", None)
    stamp = order if order is not None else delivered_at
    try:
        upsert(PromptMessage(
            game_id=view.game_id, player_id=view.audience_id,
            message_ref=str(ref), game_version=view.game_version,
            text=intent.text, delivered_at=stamp))
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": view.game_id, "error": str(exc)})
        return


def _correct_a_board_that_landed_behind(adapter: object, view: GameView,
                                        channel_id: str,
                                        result: object) -> None:
    """A just-delivered board whose save landed BEHIND the live game gets one
    immediate correction: the current board, updated in place on the recorded
    ref.

    The cell the claim sentinel makes real: a fresh first-board claim
    suppresses the newer board view (the `start` commit's own board) and then
    resolves with the older claimant's post — the channel keeps showing the
    lobby board after the game started, and nothing re-asks (codex v54). The
    check re-reads the game NOW — the loop's own fresh read predates the
    platform call the commit raced. The winner owns its own post, so the
    in-place update is unambiguous. Bounded: one correction per landing — the
    corrected row holds the live version, so a later correction only fires if
    the game moved AGAIN mid-correction. Best-effort like every delivery-path
    write: a correction fault costs the correction, never the turn.

    Ownership is PROVEN before the remote update: the correction runs only
    when the stored row still names the ref it delivered on. A round reset
    deletes the row so the next board posts fresh (the ended round's post
    frozen in scrollback), and a fresh claim or a newer save replaces it — in
    every one of those shapes the old ref is no longer the live board, and
    updating it would resurrect the ended round's post as new-round content
    or hijack the claim (codex v56)."""
    from . import telemetry

    if (not getattr(result, "delivered", False)
            or not getattr(result, "message_ref", None)):
        return
    live = _load_record(view.game_id)
    if live is None or live is _GAME_GONE or live.version <= view.game_version:
        return
    row = _load_board(view.game_id)
    if row is None or row.message_ref != str(result.message_ref):
        return
    try:
        correction = GameView(game_id=view.game_id,
                              game_version=live.version,
                              audience_id=view.audience_id,
                              surface=Surface.BOARD)
        intent = replace(render_view(correction, channel_id, live),
                         message_ref=str(result.message_ref))
        corrected = adapter.deliver(intent)  # type: ignore[attr-defined]
        if getattr(corrected, "delivered", False):
            _save_board(correction, channel_id, corrected)
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": view.game_id, "error": str(exc)})


def _save_board(view: GameView, channel_id: str, result: object) -> None:
    """Record the message a delivered board landed on, so the next one updates
    it in place. Best-effort: a failure here must never fail the ack."""
    from . import telemetry
    from .store import BoardMessage

    ref = getattr(result, "message_ref", None)
    if not ref:
        return
    try:
        commands._require_repository().upsert_board_message(BoardMessage(
            game_id=view.game_id, channel_id=channel_id,
            message_ref=str(ref), game_version=view.game_version))
    except Exception as exc:
        telemetry.log_event(_BOARD_STORE_ERROR,
                            {"game_id": view.game_id, "error": str(exc)})
        return


def render_view(view: GameView, channel_id: str, record: GameRecord,
                picked_rank: int | None = None) -> ViewIntent:
    """Render one committed GameView into a real ViewIntent for `channel_id`.

    Dispatches on the surface to the matching presentation renderer, sourcing
    the hand / legal plays / public projection from `record.state`. The renderers
    set a placeholder channel (they are channel-agnostic); this injects the real
    channel the adapter posts to. `picked_rank`, set only for a `pick` command's
    own TURN_PROMPT view, narrows the rendered prompt to that rank's plays. An
    ANNOUNCEMENT carrying its own `view.text` (e.g. a host escalation naming
    the stalled seat) is rendered verbatim; only a `text`-less ANNOUNCEMENT
    (round end / game over) falls back to `_announcement_text(record)`.

    Postcondition: every PRIVATE intent leaves here naming its game on its
    first line — `record.game_code`, or the hex id for a game that has no code
    (`presentation.named_for_game`). This is the seam that owes it: a private
    message arrives with no channel around it to say which game it came from,
    and a player in two games gets both games' messages in one place."""
    state = record.state
    intent: ViewIntent
    if view.surface is Surface.BOARD:
        intent = presentation.render_board(
            view, engine_game.public_projection(state),
            game_token=record.game_code)
    elif view.surface is Surface.ANNOUNCEMENT:
        intent = presentation.render_announcement(
            view, engine_game.public_projection(state),
            view.text or _announcement_text(record))
    elif view.surface is Surface.RULES:
        # The PLAYER rules by default. `view.text` is set only by
        # `/dalmuti rules full`, which asks for the clause-by-clause digest —
        # a decision record meant for tracing a ruling, not for learning to
        # play. Serving the digest to everyone who typed `rules` answered a
        # question nobody asked.
        intent = presentation.render_rules(
            view, view.text or variants.player_rules(record.variant))
    elif view.surface is Surface.RECAP:
        # The recap branch of delivery-time expansion: no RECAP view is ever
        # minted at commit — `deliver_recap` synthesizes one at the delivery
        # seam — so the enum sweeps are the routine exerciser, and the branch
        # is total over their states (empty text when nothing was missed).
        intent = _recap_intent(view, record)
    else:  # HAND / TURN_PROMPT — private, owner-addressed
        intent = _private_intent(view, record, picked_rank)
    # `game_id` is stamped HERE for every surface, not left to each renderer:
    # the adapter resolves the per-workspace token from the intent's game at
    # delivery time (`SlackAdapter._call`), and a renderer that omitted it — a
    # plain HAND does — produced an intent no workspace could be resolved for,
    # so the delivery had no token and failed. One stamp at the seam every
    # intent leaves through, rather than a field each renderer must remember.
    intent = replace(intent, channel_id=channel_id, game_id=view.game_id)
    if intent.audience is Audience.PRIVATE and intent.text:
        # ONE stamping point for every private surface, rather than a game line
        # per renderer: this is where a view becomes a message somebody
        # receives, and it is the only place that holds the record the token
        # comes from. A renderer that grows here later inherits the line by
        # arriving, which is what the sweep in `test_game_codes.py` holds.
        # EMPTY text is never stamped: it is the skip-on-empty signal (an
        # empty recap window), not a message — stamping it would manufacture
        # a game-line-only noise DM body out of nothing.
        # PUBLIC intents are left alone — the board names its game in its own
        # headline, and an announcement is a post in the game's channel.
        intent = presentation.named_for_game(
            intent, record.game_code or record.game_id)
    if view.surface is Surface.RULES:
        # The rules digest is exempt from MAX_MESSAGE_CHARS by recorded
        # decision: it carries no actions, is delivered as plain text, and
        # the adapters chunk it to the platform's own limits.
        return intent
    # Every interactive surface leaves render within the message budget, so
    # an oversized render degrades here rather than trusting each platform
    # to truncate sanely (req~ux.presentation~1's budget clause).
    return presentation.compact_if_oversized(intent)


def _private_intent(view: GameView, record: GameRecord,
                    picked_rank: int | None) -> ViewIntent:
    """The private surfaces — HAND and TURN_PROMPT — for the seat they address.

    Four things can be the private view a seat is owed, and they are ordered by
    what BLOCKS the table: an owed taxation return and an open declaration window
    each pause the round with nobody on turn, so neither can be answered with a
    play prompt; a seat that does not hold the turn is owed its cards and no
    controls; and only the seat actually on turn is offered plays.

    The hand answers the first case and the second-to-last one for different
    reasons — an addressed hand view, and a prompt request from a seat with
    nothing to press — which is why they read as two returns of the same call
    rather than as one merged condition. Ordering them as early returns instead
    of one chain is what keeps that legible.

    The variant is read per branch rather than once at the top because the
    declaration prompt does not take one: hoisting the read would make a state
    carrying no variant fail on the one private view that never needed it.

    Postcondition: exactly one intent, always PRIVATE and addressed to
    `view.audience_id` — every renderer below hardcodes that.
    """
    state = record.state
    seat = _seat_of(state, view.audience_id)
    hand = _hand_for_seat(state, seat)
    if view.surface is Surface.HAND or seat is None:
        return presentation.render_hand(view, hand,
                                        Variant(str(state["variant"])))
    if _owes_taxation_return(state, seat):
        # GD-018: this seat owes a freely-chosen return and nobody holds
        # the turn until the exchange settles, so the private view it is
        # owed is the taxation picker, not a play prompt. Same shape as the
        # revolution branch below, and for the same reason.
        #
        # Offered from the hand MINUS what this seat has already committed.
        # Picks accumulate in `taxation_chosen` and deliberately do not
        # leave the hand until the exchange settles -- that is what keeps a
        # half-made choice from being a half-applied exchange -- so a
        # prompt built from the raw hand re-offers a card the player has
        # already sent, and pressing it is refused. Observed in production:
        # the Greater Dalmuti spent its only Jester, was re-prompted with
        # the Jester still on offer, pressed it, and was refused. A control
        # that cannot succeed must not be rendered.
        picked = {int(r): int(n) for r, n
                  in (state.get(engine_game.TAXATION_CHOSEN_KEY) or {})
                  .get(str(seat), {}).items()}
        available = {rank: count - picked.get(rank, 0)
                     for rank, count in hand.items()
                     if count - picked.get(rank, 0) > 0}
        return presentation.render_taxation_prompt(
            view, available,
            int((state.get(engine_game.TAXATION_WINDOW_KEY) or {})
                .get(str(seat), 0)),
            Variant(str(state["variant"])),
            game_token=record.game_code)
    if _awaits_revolution_answer(state, seat):
        # GD-025a: while this seat's declaration window is open there are no
        # legal plays to offer — nobody holds the turn until the exchange is
        # settled — so the private prompt this seat is owed is the
        # declaration, not a play prompt. Reusing TURN_PROMPT keeps the five
        # rendered surfaces of req~ux.presentation~1 as they are and keeps
        # the PRIVATE guarantee `presentation.audience_of` already gives it.
        return presentation.render_revolution_prompt(view, hand)
    if state.get("current_seat") != seat:
        # This seat does not hold the turn, so it has no legal plays to be
        # offered. Rendering the prompt anyway produced something
        # indistinguishable from a live one — "Your turn:" with genuinely
        # clickable play buttons — every one of which `authorize`'s
        # CURRENT_SEAT check refuses on click. Reachable by an off-turn
        # `pick`, which is a query and so is never denied at the router.
        # Answer with the hand: the same information, offering nothing that
        # exists only to be refused.
        return presentation.render_hand(view, hand,
                                        Variant(str(state["variant"])))
    variant = Variant(str(state["variant"]))
    legal = enumerate_legal_plays(variant, hand, _pile_of(state), seat)
    # One query is the numbering basis for the header: the standing trick's
    # number is the lead count. The since-your-last-turn window this seat
    # missed is its own surface now (`_recap_intent`, delivered by
    # `deliver_recap` just before this prompt) and no longer rides inline.
    lead_seqs = _lead_sequences(record)
    return presentation.render_turn_prompt(
        view, hand, legal, pile=dict(state.get("pile") or {}),
        picked_rank=picked_rank,
        # The same PUBLIC projection the board is built from. It makes
        # the prompt self-sufficient — pile, table and hand in one
        # message — which is what stops a player bouncing between their
        # DM and the channel mid-turn. Public data only; the projection
        # is what `render_board` posts to the channel.
        table=engine_game.public_projection(state),
        trick_number=len(lead_seqs) if lead_seqs else None,
        game_token=record.game_code)


def _awaits_revolution_answer(state: dict[str, object], seat: int) -> bool:
    """Whether `seat` is the one this deal's OPEN declaration window names.

    False for every other seat and for every state with no open window, so an
    ordinary turn prompt is never displaced — including for the holder once
    they have answered.
    """
    window = engine_game.revolution_window(state)
    return (window.get("window") == "open"
            and window.get("seat") == str(seat))


def _seat_of(state: dict[str, object], player_id: str | None) -> int | None:
    seats = list(state.get("seats", []))
    return seats.index(player_id) if player_id in seats else None


def _hand_for_seat(state: dict[str, object], seat: int | None) -> dict[int, int]:
    if seat is None:
        return {}
    raw = dict(state.get("hands") or {}).get(str(seat), {})
    return {int(rank): int(count) for rank, count in dict(raw).items()}


def _pile_of(state: dict[str, object]) -> Pile:
    pile = dict(state.get("pile") or {})
    return Pile(is_open=bool(pile.get("is_open", True)),
                rank=int(pile.get("rank", 0)), count=int(pile.get("count", 0)),
                played_by_seat=int(pile.get("played_by_seat", -1)))


def _announcement_text(record: GameRecord) -> str:
    """A real public announcement from committed state — the round summary or,
    at game over, the overall winner (req~ux.presentation~1, feat.rounds)."""
    if record.status == "complete":
        winner = commands.overall_winner(record.state)
        headline = (f"{presentation.EMOJI_WINNER} Game over — {winner} wins!"
                    if winner else f"{presentation.EMOJI_WINNER} Game over.")
        # The standings table is the POINT of reaching `complete` — D-019 rests
        # the finite round limit on "a game must reach complete for standings
        # to render", and until now reaching it rendered one sentence naming
        # the winner and threw the scoreboard away.
        table = presentation.render_standings_block(record.state.get("standings"))
        text = f"{headline}\n\n{table}" if table else headline
        # The final round has no next-round announcement — its climbs are
        # named beside the standings that just absorbed their points.
        climbs = "\n".join(_climb_lines(record.state))
        return f"{text}\n{climbs}" if climbs else text
    return _round_summary(record.state)


def _climb_lines(state: dict[str, object]) -> list[str]:
    """One line per peon who climbed into a Dalmuti seat in the round the
    state just recorded, naming the points the standings absorbed.

    Postcondition: total — an absent or malformed `climbs` entry yields no
    line rather than a half-named one, and a game minted before the rule
    (no `climbs` key) yields nothing at all. Silent arithmetic is how a
    scoring rule gets disputed instead of celebrated; this is the line that
    keeps the bonus explainable.
    """
    lines = []
    for climb in (state.get("climbs") or ()):
        if not isinstance(climb, dict):
            continue
        player = str(climb.get("player") or "")
        from_role = str(climb.get("from_role") or "")
        to_role = str(climb.get("to_role") or "")
        points = climb.get("points")
        if not (player and from_role and to_role
                and isinstance(points, int) and points > 0):
            continue
        lines.append(f"{player} climbed from {from_role} to {to_role}: "
                     f"+{points}.")
    return lines


def _round_summary(state: dict[str, object]) -> str:
    """Name the hierarchy the finished round produced.

    Read from the COMMITTED state, which already carries the NEXT round: by
    then `engine_game.advance_to_next_round` has stamped `roles`, one entry per
    seat carrying that seat's `role_name` and its `rank_in_hierarchy`. Ordering
    by `rank_in_hierarchy` is the hierarchy, and naming it is what discharges
    req~ux.presentation~1's "round end with the new hierarchy".

    `seats` is NOT the hierarchy and must never be used as one: it is the
    join-order seat map, and `advance_to_next_round` carries it forward
    UNCHANGED (engine/game.py — only `current_seat` and `roles` reflect the new
    order). An announcement enumerating `seats` publishes a false hierarchy and
    names the wrong leader at every round boundary.

    Degradation: a game whose committed state predates `roles` (in flight when
    this shipped) has no hierarchy recorded, so there is nothing true to name.
    It falls back to the leader it CAN still derive — `current_seat` — and,
    failing even that, to the neutral sentence. Saying less is correct; saying
    an invented order is not.
    """
    seats = [str(player) for player in (state.get("seats") or ())]
    ranked = _hierarchy(state, seats)
    climbs = "\n".join(_climb_lines(state))
    climb_suffix = f"\n{climbs}" if climbs else ""
    if not ranked:
        leader = _leader_name(state, seats)
        if leader is not None:
            return (f"The round is over. {leader} leads the next round."
                    f"{climb_suffix}")
        return (f"The round is over. The next round is starting."
                f"{climb_suffix}")
    order = ", ".join(
        f"{position + 1}. {player}" + (f" ({role})" if role else "")
        for position, (player, role) in enumerate(ranked))
    return (f"{presentation.EMOJI_ROUND} The round is over. "
            f"New hierarchy — {order}. {ranked[0][0]} leads the next round."
            f"{climb_suffix}")


def _hierarchy(state: dict[str, object],
               seats: list[str]) -> list[tuple[str, str]]:
    """The committed hierarchy as (player, role_name) pairs, highest first.

    Postcondition: total — an absent, empty, or structurally unexpected `roles`
    yields an empty list rather than raising, and an entry naming a seat index
    outside `seats` is dropped rather than guessed at."""
    entries: list[tuple[int, str, str]] = []
    for role in (state.get("roles") or ()):
        if not isinstance(role, dict):
            continue
        try:
            seat = int(role["seat_index"])          # type: ignore[arg-type]
            rank = int(role["rank_in_hierarchy"])   # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= seat < len(seats):
            entries.append((rank, seats[seat], str(role.get("role_name") or "")))
    entries.sort(key=lambda entry: entry[0])
    return [(player, role) for _rank, player, role in entries]


def _leader_name(state: dict[str, object], seats: list[str]) -> str | None:
    """The player the committed state seats to act next, or None."""
    current = state.get("current_seat")
    if isinstance(current, int) and 0 <= current < len(seats):
        return seats[current]
    return None


# --- response headers ------------------------------------------------------

def _json_headers(body: bytes) -> dict[str, str]:
    return {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
    }


def _text_headers(body: bytes) -> dict[str, str]:
    return {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": str(len(body)),
    }


def _html_headers(body: bytes) -> dict[str, str]:
    return {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": str(len(body)),
    }
