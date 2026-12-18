"""`/dalmuti achievements [category]`: read your own badges, anywhere.

The browse verb is the self-heal for a delivery system that deliberately has no
outbox (D-030): an unlock notice is best-effort, and this is where a player who
never saw one can still find the badge. Three properties make it that:

* GAMELESS — it answers in a channel that has never held a game and in a DM,
  which can hold none. Reaching the record load would refuse it with "no active
  game in this channel", so the dispatch happens BEFORE the load and the
  repository doubles here raise on every load to prove it.
* PRIVATE and READ-ONLY — the whole answer rides the ack, which both platforms
  return to the caller alone; nothing commits, no receipt is consumed, no clock
  is touched.
* WITHIN THE BUDGET — fifty-one rows do not fit one message, so the page is a
  summary with per-category counts and a drill-down per category, and the widest
  page either can reach is measured rather than assumed.

# oft: test -> req~dom.dalmuti4.achievements~1
# oft: test -> req~ux.presentation~1
# oft: test -> req~q.usability~1
"""

from __future__ import annotations

import importlib.util
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

from dalmuti4 import achievements, commands as c, http_api, presentation, telemetry
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.contracts import (AchievementRow, AppConfig, GameCommand,
                                InboundRequest)

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import http_support  # noqa: E402

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)

WORKSPACE = "T1"
INSTALLATION = "I1"
GAMELESS_CHANNEL = "C_NO_GAME"
SECRETS = [badge for badge in achievements.CATALOG if badge.secret]


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack", "mattermost"), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300)


class _Repo:
    """The repository surface a browse touches, and nothing else.

    Every GAME load raises, which is how "the verb never loads a game" is proved
    rather than asserted: a dispatch that reached `_load_target_game` fails here
    loudly instead of quietly refusing a player in an empty channel. Every write
    raises for the same reason `status`'s double does — a read-only verb that
    reached one would be a worse defect than the gap it fills.
    """

    def __init__(self, installation: str | None = INSTALLATION,
                 stats: dict[str, int] | None = None,
                 claims: dict[str, int] | None = None) -> None:
        self.config = _config()
        self.audits: list = []
        self.installation = installation
        self.stats = dict(stats or {})
        self.claims = dict(claims or {})
        self.resolved: list[tuple[str, str]] = []
        self.reads: list[tuple[str, str]] = []

    def find_event_receipt(self, platform, event_id):
        return None

    def write_audit(self, event):
        self.audits.append(event)

    def resolve_installation(self, platform, workspace_id):
        self.resolved.append((platform, workspace_id))
        return self.installation

    def load_achievement_state(self, installation_id, player_id):
        self.reads.append((installation_id, player_id))
        return dict(self.stats), dict(self.claims)

    def load_by_channel(self, channel_id):
        raise AssertionError("a browse must load no game")

    def load_live_game(self, token, installation_id=None):
        raise AssertionError("a browse must load no game")

    def commit_turn(self, *args, **kwargs):
        raise AssertionError("a browse must never commit")

    def commit_turn_with_stats(self, *args, **kwargs):
        raise AssertionError("a browse must never commit")

    def record_event_receipt(self, *args, **kwargs):
        raise AssertionError("a browse must never consume an event id")

    def upsert_deadline(self, *args, **kwargs):
        raise AssertionError("a browse must never touch the stall clock")

    def clear_deadline(self, *args, **kwargs):
        raise AssertionError("a browse must never touch the stall clock")


class _RepoWithoutTheRead(_Repo):
    """A double that predates the achievements read.

    The shape every hand-rolled fake in this suite has: the ack path probes for
    the read with `getattr` and answers the zero-state page when it is absent,
    which is what lets a new repository method ship without breaking two dozen
    test doubles.
    """

    load_achievement_state = None  # type: ignore[assignment]


class _RepoWithoutTheResolve(_Repo):
    """A double with no `resolve_installation` at all.

    The other half of the probe, and the one that reads as a datastore outage if
    it is not probed: an absent method raises `AttributeError`, which is
    indistinguishable from a driver fault to an `except Exception` and would be
    counted as one.
    """

    resolve_installation = None  # type: ignore[assignment]


class _BrokenRepo(_Repo):
    def load_achievement_state(self, installation_id, player_id):
        raise RuntimeError("the datastore is unreachable")


class _BrokenResolveRepo(_Repo):
    def resolve_installation(self, platform, workspace_id):
        raise RuntimeError("the datastore is unreachable")


def _browse(actor: str = "p0", text: str = "",
            channel: str = GAMELESS_CHANNEL,
            event: str = "E-browse") -> GameCommand:
    args = {"workspace_id": WORKSPACE}
    if text:
        args["text"] = text
    return GameCommand(game_id="", channel_id=channel, actor_id=actor,
                       verb="achievements", args=args, event_id=event,
                       platform="mattermost")


def _route(repo, command):
    prior = c._repository
    c.bind_repository(repo)
    try:
        return c.route(command, now="2026-08-19T00:00:00Z")
    finally:
        c.bind_repository(prior)


def _ack(repo, command) -> str:
    """The page as a player actually receives it: routed, then acknowledged."""
    dispatch = _route(repo, command)
    prior = c._repository
    c.bind_repository(repo)
    try:
        return http_api.outcome_line(dispatch.command, dispatch.denial,
                                     dispatch.hand_after_play,
                                     game_code=dispatch.game_code,
                                     taxation=dispatch.taxation,
                                     record=dispatch.record)
    finally:
        c.bind_repository(prior)


def _rows(stats: dict[str, int] | None = None,
          claims: dict[str, int] | None = None) -> list[AchievementRow]:
    return achievements.evaluate(stats or {}, set(claims or {}))


def _page(stats: dict[str, int] | None = None,
          claims: dict[str, int] | None = None,
          category: str = "") -> str:
    return presentation.render_achievements_page(
        _rows(stats, claims), achievements.CATEGORIES, category=category,
        claim_seqs=claims or {})


# --- the verb ---------------------------------------------------------------


def test_achievements_is_a_read_only_verb_anyone_may_type() -> None:
    """ANY_CHANNEL_MEMBER because a player's own record is not a table's
    property: there may be no table, and a spectator asking for their own
    badges is asking about themselves."""
    spec = c.resolve_handler("achievements")

    assert spec is not None
    assert spec.required_role is c.Role.ANY_CHANNEL_MEMBER
    assert "achievements" in c._QUERY_VERBS, (
        "the query set is what keeps a verb out of the commit path and out of "
        "the event-receipt boundary")


def test_every_verb_answered_before_the_load_is_open_to_anyone() -> None:
    """`authorize` reads its roles off a record, so a verb dispatched before one
    is loaded is authorized by nothing but its declaration.

    Three verbs are in that position — `help`, `create` and this one — and all
    three are ANY_CHANNEL_MEMBER, which is the only role that path can honestly
    carry. Writing a stricter one on any of them would read as a restriction and
    enforce nothing, which is the failure this pins.
    """
    for verb in ("help", "create", "achievements"):
        spec = c.resolve_handler(verb)
        assert spec is not None and spec.required_role is c.Role.ANY_CHANNEL_MEMBER, (
            f"{verb} is dispatched before any record exists, so a role other "
            f"than ANY_CHANNEL_MEMBER would never be checked")


def test_help_documents_the_verb_and_its_optional_category() -> None:
    assert c.VERB_ARGUMENTS["achievements"] == "[category]"
    assert "`/dalmuti achievements [category]`" in c.help_text()


def test_the_verb_answers_where_there_is_no_game_to_load() -> None:
    """The whole point of the pre-load branch. Every load on this double
    raises, so a dispatch that consulted the channel's game — or the named-game
    reader — fails here rather than refusing a player in an empty channel."""
    repo = _Repo()

    dispatch = _route(repo, _browse())

    assert dispatch.denial is None, dispatch.denial
    assert dispatch.views == (), "the page rides the ack, not a delivered view"
    assert dispatch.record is None, "there is no game to carry"


def test_the_page_is_audited_as_an_accepted_command() -> None:
    """Written directly, like every other query verb's: there is no commit
    transaction to carry it."""
    repo = _Repo()

    dispatch = _route(repo, _browse())

    assert [(e.event, e.actor_id, e.outcome, e.detail) for e in repo.audits] == [
        ("command.accepted", "p0", "accepted", {"verb": "achievements"})]
    assert dispatch.audit == tuple(repo.audits)


def test_the_ack_carries_no_outcome_marker() -> None:
    """Like `help` and `status`: the answer IS the reply, a document rather than
    a one-line turn outcome, so a ✅ on its headline would present a report as
    the result of a move."""
    page = _ack(_Repo(), _browse())

    assert not page.startswith("✅")
    assert page.startswith(presentation.EMOJI_WINNER)


def test_the_page_is_built_for_the_caller_in_their_own_workspace() -> None:
    """The identity key is (installation, player) — D-025's warning about bare
    ids, honoured on the read as well as on the write."""
    repo = _Repo(stats={"games": 1})

    _ack(repo, _browse(actor="p7"))

    assert repo.resolved == [("mattermost", WORKSPACE)]
    assert repo.reads == [(INSTALLATION, "p7")]


# --- the summary and the drill-down ----------------------------------------


def test_a_bare_call_answers_with_the_summary() -> None:
    page = _ack(_Repo(stats={"games": 10, "wins": 1}), _browse())

    assert page.splitlines()[0] == (
        f"{presentation.EMOJI_WINNER} Your achievements — 3 of 59 earned.")
    for name in achievements.CATEGORIES:
        assert f"- {name} — " in page, page


@pytest.mark.parametrize("text", ["", "   ", "nonsense", "the", "!!", "ladder"])
def test_a_blank_or_unknown_category_answers_with_the_summary(text) -> None:
    """Total function, no refusal path: a player who typed something the page
    does not recognize is answered with the index that names what it does."""
    page = _page({"games": 1}, category=text)

    assert page.splitlines()[0].startswith(
        f"{presentation.EMOJI_WINNER} Your achievements —")


def test_a_named_category_lists_its_own_badges_in_catalog_order() -> None:
    page = _page({"games": 1}, category="Milestones")
    milestones = [badge for badge in achievements.CATALOG
                  if badge.category == "Milestones"]

    assert page.splitlines()[0] == (
        f"{presentation.EMOJI_WINNER} Milestones — 1 of {len(milestones)} "
        f"earned.")
    visible = [badge for badge in milestones if not badge.secret]
    positions = [page.index(badge.name) for badge in visible]
    assert positions == sorted(positions), (
        "the page must read in catalog order, which is how the ladders climb")
    assert page.splitlines()[-1] == (
        "`/dalmuti achievements` lists every category.")


def test_only_the_named_categorys_badges_appear_on_its_page() -> None:
    page = _page({"games": 100, "cards_shed": 2000}, category="milestones")

    assert "Red October" not in page, (
        f"a Shedding Ladder badge reached the Milestones page: {page!r}")


@pytest.mark.parametrize("typed,expected", [
    ("Milestones", "Milestones"),
    ("milestones", "Milestones"),
    ("  MILESTONES  ", "Milestones"),
    ("milestone!!", "Milestones"),
    ("the shedding ladder", "The Shedding Ladder"),
    ("shedding", "The Shedding Ladder"),
    ("court & taxation", "Court & Taxation"),
    ("court", "Court & Taxation"),
    ("climbing", "Climbing the Ladder"),
    ("table", "Table Play"),
    ("wall", "Wall of Shame"),
    ("wall of shame", "Wall of Shame"),
])
def test_category_matching_forgives_case_articles_and_punctuation(
        typed, expected) -> None:
    """A category is typed by a person, and two of the six carry an article and
    an ampersand. The command each summary line prints is the first word, so
    that spelling in particular has to reach its page."""
    assert presentation.category_named(typed, achievements.CATEGORIES) == expected
    assert _page({}, category=typed).splitlines()[0] == (
        f"{presentation.EMOJI_WINNER} {expected} — 0 of "
        f"{sum(1 for b in achievements.CATALOG if b.category == expected)} "
        f"earned.")


def test_an_ambiguous_prefix_resolves_to_nothing() -> None:
    """No two of the six real categories share a first word, so the guard that
    refuses an ambiguous prefix is pinned against a synthetic pair. Resolving to
    whichever category came first would open a page the player did not ask for
    and give them no way to tell."""
    pair = ("Table Play", "Table Talk")

    assert presentation.category_named("table", pair) is None
    assert presentation.category_named("table talk", pair) == "Table Talk"


def test_every_summary_line_names_a_command_that_reaches_its_page() -> None:
    """The summary is the only navigation there is, so a line whose command
    does not resolve is a page nobody can open."""
    for line in _page({}).splitlines():
        if not line.startswith("- "):
            continue
        name, _, command = line.partition(" · `")
        typed = command.rstrip("`").removeprefix("/dalmuti achievements ")
        assert presentation.category_named(
            typed, achievements.CATEGORIES) == name[2:].split(" — ")[0], line


# --- the three row states --------------------------------------------------


def test_an_earned_badge_reads_as_earned_with_its_description() -> None:
    badge = achievements.CATALOG_BY_KEY["pull_up_a_chair"]

    page = _page({"games": 1}, category="milestones")

    assert f"{badge.emoji} **{badge.name}** — {badge.description} ✅" in page


def test_a_locked_visible_badge_reads_as_a_measured_goal() -> None:
    badge = achievements.CATALOG_BY_KEY["village_regular"]

    page = _page({"games": 3}, category="milestones")

    assert f"{badge.emoji} {badge.name} — {badge.description} (3/10)" in page
    assert f"**{badge.name}**" not in page, (
        "bold is the earned marker; a locked badge must not wear it")


def test_a_locked_secret_reads_as_a_lock_and_its_hint() -> None:
    badge = achievements.CATALOG_BY_KEY["night_watch"]

    page = _page({}, category="milestones")

    assert f'🔒 ??? — "{badge.hint}"' in page


@pytest.mark.parametrize("badge", SECRETS, ids=lambda badge: badge.key)
def test_no_page_prints_a_locked_secrets_name_or_description(badge) -> None:
    """Both layers, from the outside: `evaluate` blanks the prose and the
    renderer never reaches for it, so neither the category page nor the summary
    can name a badge the player has not earned."""
    own_page = _page({}, category=badge.category)

    for page in (_page({}), own_page):
        assert badge.name not in page, page
        assert badge.description not in page, page
    assert badge.hint in own_page, (
        f"the hint is what a locked secret does show; got {own_page!r}")


@pytest.mark.parametrize("badge", SECRETS, ids=lambda badge: badge.key)
def test_an_earned_secret_is_named_on_its_page(badge) -> None:
    page = _page({}, {badge.key: 1}, category=badge.category)

    assert f"{badge.emoji} **{badge.name}** — {badge.description} ✅" in page
    assert badge.hint not in page, (
        "the hint stands in for the badge; once earned, the badge speaks")


# --- the latest unlock -----------------------------------------------------


def test_the_summary_names_the_latest_unlock_by_claim_sequence() -> None:
    """`claim_seq` and not `earned_at`: several claims share one transaction's
    clock, so a timestamp cannot order them and the sequence can."""
    first = achievements.CATALOG_BY_KEY["pull_up_a_chair"]
    latest = achievements.CATALOG_BY_KEY["first_crown"]
    claims = {latest.key: 7, first.key: 4}

    page = _page({}, claims)

    assert (f"Latest unlock: {latest.emoji} **{latest.name}** — "
            f"{latest.description}") in page, page
    assert first.name not in page, (
        "only the latest is named; the rest live on their category pages")


def test_the_latest_unlock_ignores_a_key_the_catalog_no_longer_carries() -> None:
    """A claim outlives a catalog revision. The row it names is gone, so it is
    skipped rather than rendered as a blank badge."""
    kept = achievements.CATALOG_BY_KEY["first_crown"]

    page = _page({}, {"a_badge_that_was_retired": 9, kept.key: 2})

    assert f"Latest unlock: {kept.emoji} **{kept.name}**" in page, page


def test_the_zero_state_is_a_real_page() -> None:
    """Deploy-forward counting means every player who predates the feature has
    no rows at all, so this is the FIRST page most people will ever see."""
    page = _page({})

    lines = page.splitlines()
    assert lines[0] == (
        f"{presentation.EMOJI_WINNER} Your achievements — 0 of 59 earned.")
    assert lines[1] == (
        "No badges yet — finish a game and the first ones arrive in a DM.")
    assert "Latest unlock" not in page
    assert "- Milestones — 0 of 10 · `/dalmuti achievements milestones`" in page


def test_an_earned_badge_with_no_claim_row_contradicts_no_count() -> None:
    """Stats without claims is reachable — the fold writes both, but a read that
    lost one, or a page built from the zero-state fallback, must not print "no
    badges yet" over a headline that counts one."""
    page = _page({"games": 1}, {})

    assert "1 of 59 earned." in page
    assert "No badges yet" not in page, page
    assert "Latest unlock" not in page, (
        "there is no claim sequence to name a latest from")


# --- the ack path's fallbacks ----------------------------------------------


def test_a_workspace_with_no_installation_gets_the_zero_state_page() -> None:
    """A workspace that has never created a game has no installations row (they
    are created lazily), and a player there has no record. The truthful answer
    is the empty page, not an error."""
    repo = _Repo(installation=None)

    page = _ack(repo, _browse())

    assert page.splitlines()[0].endswith("0 of 59 earned.")
    assert repo.reads == [], "there is no installation to read against"


@pytest.mark.parametrize("double", [_RepoWithoutTheRead, _RepoWithoutTheResolve],
                         ids=["no-read", "no-resolve"])
def test_a_repository_missing_either_read_gets_the_zero_state_page(double) -> None:
    """The `getattr` probe every optional repository method in this system
    carries: absent means read nothing and answer the empty page, never raise.

    BOTH reads are probed, not just the achievements one. An absent method
    raises `AttributeError`, and inside the same `except Exception` that reports
    a datastore fault that is indistinguishable from an outage — so a
    repository that never had the method, or one that renamed it, would tell
    every player their badges could not be read and would say so in the
    operator's fault counter as well.
    """
    before = telemetry.snapshot().datastore_failures

    page = _ack(double(), _browse())

    assert page.splitlines()[0].endswith("0 of 59 earned.")
    assert telemetry.snapshot().datastore_failures == before, (
        "a method this repository never had is a code shape, not an outage; "
        "counting it as one sends an operator after a datastore that is fine")


@pytest.mark.parametrize("double", [_BrokenRepo, _BrokenResolveRepo],
                         ids=["read-raises", "resolve-raises"])
def test_a_read_that_fails_says_so_instead_of_claiming_no_badges(double) -> None:
    """The one case the zero-state page would LIE about: a player with badges
    whose read failed must not be told they have none.

    The complement of the probe above, and the reason the probe is not simply a
    wider `except`: a method that EXISTS and raises is a real fault, and it is
    owed both the honest sentence and the counter.
    """
    before = telemetry.snapshot().datastore_failures

    page = _ack(double(), _browse())

    assert "0 of 59" not in page, page
    assert page == ("Your badges could not be read just now; "
                    "please try again.")
    assert telemetry.snapshot().datastore_failures == before + 1


# --- the wire --------------------------------------------------------------


def test_both_adapters_carry_the_category_and_the_workspace_untouched() -> None:
    """No adapter change was needed for this verb, and this is the pin on that
    claim: the generic trailing-text fallback and the workspace stamp both
    already existed, so the parse is exercised rather than modified."""
    slack = SlackAdapter(SlackCredentials(signing_secret="s", bot_token="xoxb"),
                         _config(), http_post=lambda *a: {"ok": True})
    mm = MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=lambda *a, **k: {"id": "p"},
        http_get=lambda u, t: {"id": "bot"})

    def _slack(text: str) -> GameCommand:
        return slack.to_command(InboundRequest(
            platform="slack", headers={},
            body=urllib.parse.urlencode({
                "command": "/dalmuti", "text": text, "user_id": "U",
                "channel_id": GAMELESS_CHANNEL, "team_id": WORKSPACE,
                "trigger_id": "g"}).encode(), received_at=""))

    def _mm(text: str) -> GameCommand:
        return mm.to_command(InboundRequest(
            platform="mattermost", headers={},
            body=urllib.parse.urlencode({
                "token": "t", "command": "/dalmuti", "text": text,
                "user_id": "u", "channel_id": GAMELESS_CHANNEL,
                "team_id": WORKSPACE, "trigger_id": "g",
                "post_id": "p"}).encode(), received_at=""))

    for name, bare, named in (("slack", _slack("achievements"),
                               _slack("achievements court & taxation")),
                              ("mattermost", _mm("achievements"),
                               _mm("achievements court & taxation"))):
        assert bare.verb == "achievements", f"{name}: {bare.verb!r}"
        assert bare.args.get("workspace_id") == WORKSPACE, f"{name}: {bare.args!r}"
        assert "text" not in bare.args, f"{name}: {bare.args!r}"
        assert named.args.get("text") == "court & taxation", f"{name}: {named.args!r}"


def test_the_typed_category_reaches_the_rendered_page() -> None:
    """End to end over the one argument: adapter text, router pass-through, ack
    rendering."""
    page = _ack(_Repo(), _browse(text="wall of shame"))

    assert page.splitlines()[0] == (
        f"{presentation.EMOJI_WINNER} Wall of Shame — 0 of 8 earned.")


class _HttpRepo(http_support.FakeRepo):
    """The HTTP boundary's own double, plus the achievements read.

    `FakeRepo` covers `handle`'s self-install and the router's reads; the browse
    verb adds one more, and nothing else — no game is created, none is loaded.
    """

    def __init__(self, config, stats: dict[str, int],
                 claims: dict[str, int]) -> None:
        super().__init__(config)
        self.stats = stats
        self.claims = claims

    def load_achievement_state(self, installation_id, player_id):
        return dict(self.stats), dict(self.claims)


def test_a_signed_slash_command_answers_with_the_page_over_http() -> None:
    """The whole path a player actually walks: a signed Slack slash command into
    `handle`, and the page back in the synchronous HTTP response body.

    Everything above this test stops at `outcome_line`. This is the pin that the
    ack a browse produces is the ack `handle` returns — and that it needs no
    game: `FakeRepo` holds none, and nothing here creates one.

    Its own workspace, deliberately. `handle`'s rate limiter counts per
    workspace over a FIXED wall-clock minute and that state is module-level, so
    every test sharing `slash_body`'s default team draws on one budget for as
    long as the suite's own minute lasts. Borrowing from it is how a test in this
    file makes a test in another file shed a request it expected to be served.
    """
    config = http_support.build_config()
    repo = _HttpRepo(config, {"games": 1}, {"pull_up_a_chair": 1})
    prior = c._repository
    c.bind_repository(repo)
    try:
        response = http_api.handle(
            http_support.slack_request(
                http_support.slash_body(text="achievements milestones",
                                        team_id="T_ACHIEVEMENTS",
                                        channel_id="C_ACHIEVEMENTS",
                                        user_id="U_BROWSER",
                                        trigger_id="trig-achievements")),
            config, {"slack": http_support.slack_adapter()},
            "POST", "/slack/commands")
    finally:
        c.bind_repository(prior)

    assert response.status == 200
    body = json.loads(response.body)
    assert body["response_type"] == "ephemeral", (
        "the page names one player's record and is theirs alone to read")
    assert body["text"].splitlines()[0] == (
        f"{presentation.EMOJI_WINNER} Milestones — 1 of 10 earned.")
    assert "🪑 **Pull Up a Chair**" in body["text"], body["text"]
    assert repo.created == [], "a browse creates no game"


# --- the budget ------------------------------------------------------------


def _every_page(stats: dict[str, int], claims: dict[str, int]) -> list[str]:
    return [_page(stats, claims)] + [_page(stats, claims, category=name)
                                     for name in achievements.CATEGORIES]


_EVERYTHING = {badge.key: index + 1
               for index, badge in enumerate(achievements.CATALOG)}


def test_every_real_page_fits_one_message() -> None:
    """Measured, not assumed: the ack is a slash RESPONSE and never passes
    through `compact_if_oversized`, so nothing downstream would truncate it
    sanely."""
    for stats, claims in (({}, {}), ({"games": 5, "cards_shed": 60}, {}),
                          ({}, _EVERYTHING)):
        for page in _every_page(stats, claims):
            assert len(page) <= presentation.MAX_MESSAGE_CHARS, (
                f"{len(page)} chars against "
                f"{presentation.MAX_MESSAGE_CHARS}:\n{page}")


def test_the_whole_catalog_on_one_page_would_not_fit_which_is_why_it_is_paged(
) -> None:
    """The premise of the design, asserted so it cannot silently stop being
    true: if fifty-one rows ever did fit, the paging would be ceremony."""
    rows = _rows({}, _EVERYTHING)
    every_row = "\n".join(
        f"{row.emoji} **{row.name}** — {row.description} ✅"
        for row in rows)

    assert len(every_row) > presentation.MAX_MESSAGE_CHARS


def test_a_category_too_wide_for_one_message_is_trimmed_not_overflowed() -> None:
    """The budget guard, driven by a synthetic category no real catalog has.

    The largest real category is ten badges, so this path is unreachable today —
    which is exactly why it is tested here rather than left to be discovered by
    a twentieth badge landing in one category.
    """
    wide = [AchievementRow(key=f"k{i}", name=f"Badge Number {i}", emoji="🎖️",
                           description="A description long enough to matter. " * 6,
                           category="Milestones", secret=False, hint="",
                           earned=False, current=0, goal=1,
                           progress_label="0/1") for i in range(20)]

    page = presentation.render_achievements_page(
        wide, achievements.CATEGORIES, category="milestones")

    assert len(page) <= presentation.MAX_MESSAGE_CHARS, len(page)
    trimmed = [line for line in page.splitlines() if "more" in line]
    assert len(trimmed) == 1 and trimmed[0].startswith("…and "), page
    assert page.splitlines()[-1] == (
        "`/dalmuti achievements` lists every category.")


# --- the text the live harness reads --------------------------------------


_HARNESS_PATTERNS = {
    "ERROR_TEXT": harness.ERROR_TEXT,
    "HAND_RE": harness.HAND_RE,
    "HAND_EMPTY_RE": harness.HAND_EMPTY_RE,
    "STANDINGS_ROW_RE": harness.STANDINGS_ROW_RE,
    "GAME_OVER_RE": harness.GAME_OVER_RE,
    "HIERARCHY_ENTRY_RE": harness.HIERARCHY_ENTRY_RE,
}
_HARNESS_LITERALS = {"ROUND_OVER_MARKER": harness.ROUND_OVER_MARKER,
                     "Seats": "Seats", "Final standings": "Final standings",
                     "Game over": "Game over"}


def _harness_offences(page: str) -> list[str]:
    """Which of the live harness's own checks this page would trip."""
    return ([name for name, pattern in _HARNESS_PATTERNS.items()
             if pattern.search(page)]
            + [name for name, literal in _HARNESS_LITERALS.items()
               if literal in page])


@pytest.mark.parametrize("stats,claims", [
    ({}, {}),
    ({"games": 100, "cards_shed": 2000}, {}),
    ({}, _EVERYTHING),
], ids=["nothing-earned", "measures-cleared", "everything-claimed"])
def test_no_browse_page_trips_a_check_the_live_harness_runs(stats,
                                                            claims) -> None:
    """The same pins the unlock notice carries, over the OTHER surface.

    A browse page prints text no notice does — category names, progress meters
    and every secret's hint — so the harness's patterns are re-run over all
    seven pages in all three states rather than assumed to be covered.
    """
    offences = {page.splitlines()[0]: _harness_offences(page)
                for page in _every_page(stats, claims)}

    assert {header: hits for header, hits in offences.items() if hits} == {}, (
        "these pages would break the live harness's own checks")
