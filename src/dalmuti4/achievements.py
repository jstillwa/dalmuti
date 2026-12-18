"""The badge catalog, its evaluation, and the per-commit statistics fold.

# oft: impl -> req~dom.dalmuti4.achievements~1

Shape: aggregator-projection. A player's lifetime counters are the projection;
`fold` is the only thing that moves them and `evaluate` is the only thing that
reads them as badges.

Pure by construction, and the purity is load-bearing rather than tidy:
`apply_delta` and `evaluate` run INSIDE the claim transaction, under a row
lock, so a driver, a clock or a platform call reachable from here would sit on
that lock. The module imports its own contracts and the engine's rank
constants and nothing else — never `store`, never `commands`, never an SDK.

Two halves of one vocabulary. `fold` and `apply_delta` WRITE counter names;
every badge's `value_fn` READS them. Nothing but agreement between those two
lists makes a badge earnable, and a badge reading a name nothing writes fails
silently forever — so the gate test derives the writable set from the fold
itself and holds the catalog against it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from .contracts import AchievementRow, PlayerStatsDelta, PlayProposal, Variant
from .engine.deck import JESTER_RANK, build_deck, rank_direction
from .engine.game import TAXATION_CHOSEN_KEY
from .engine.validation import Pile, enumerate_legal_plays

StatsMap = Mapping[str, int]
ValueFn = Callable[[StatsMap], float]
GateFn = Callable[[StatsMap], bool]
ProgressFn = Callable[[float, float, StatsMap], str]

MILESTONES = "Milestones"
SHEDDING_LADDER = "The Shedding Ladder"
CLIMBING_THE_LADDER = "Climbing the Ladder"
COURT_AND_TAXATION = "Court & Taxation"
TABLE_PLAY = "Table Play"
WALL_OF_SHAME = "Wall of Shame"

CATEGORIES: tuple[str, ...] = (MILESTONES, SHEDDING_LADDER,
                               CLIMBING_THE_LADDER, COURT_AND_TAXATION,
                               TABLE_PLAY, WALL_OF_SHAME)
"""Listing order for the browse page. Not derived from the catalog: the order
is an editorial choice — milestones first, shame last — and deriving it from
first appearance would let a badge insertion silently reorder the page."""

STREAK_EVENT_PREFIX = "streak."
"""The one event namespace `apply_delta` understands. An event named anything
else raises rather than merging, because the alternative is a counter that
never moves and never says why."""

HABITUAL_RULER_RATIO = 1 / 3
HABITUAL_RULER_MIN_ROUNDS = 30
"""Habitual Ruler is a RATIO, so a single lucky round clears the bar; the
minimum is what makes it a claim about a career rather than a morning."""

NIGHT_ENDS_AT_HOUR = 4
BASTILLE_DAY = (7, 14)
"""The two wall-clock reads in the whole catalog, both UTC, both on the
accepted commit's own clock — there is no speed component anywhere here, which
is what keeps an async game's badges fair to a player in any timezone."""

BIG_REPLY_PILE = 5
LONG_GAME_ROUNDS = 3
TWO_COPPERS = 2

PRESIDENT_FACE_RANKS = (11, 12, 13)
"""President's J, Q and K, as `engine.deck` encodes them. Great Dalmuti has no
face cards, so nothing reads this in that variant — and rank 13 there is the
Jester, which is why every set-shape rule below branches on the variant first."""

_SWEEP_RANKS = frozenset((5, 6, 7))
"""The ranks whose complete natural sets are their own badges (Take Five,
Deep Six, The Magnificent Seven). Ranks 1-4 are excluded deliberately: their
sweeps are common enough to be ordinary play, and the 4-of-a-kind badge is
President's (a President quad IS a rank sweep, so one badge covers the shape
in the deck that makes it special). Ranks 8-12 are excluded because their
complete sweeps are too unlikely to badge — exact natural SETS of those sizes
(`_NATURAL_SET_SIZES`) badge instead, any rank that can muster one."""

_NATURAL_SET_SIZES = frozenset(range(8, 13))
"""The exact natural-set sizes that earn their own badge (Pieces of Eight
through The Dirty Dozen): a wild-free set of exactly N naturals of one rank,
any rank — `count == N`, never `>=`, so a twelve-card play is a Dirty Dozen
and not also an eight-set. Only ranks 8..12 hold enough copies for one."""

_STRONGEST_RANK = {variant: rank_direction(variant).strongest_rank
                   for variant in Variant}
"""The single strongest rank in each deck: Great Dalmuti's 1, President's 2.
Taxation takes the strongest card a low seat holds, and both "pair of the best
card in the game" badges are the same shape in different vocabularies."""


@dataclass(frozen=True)
class Achievement:
    """One badge: what it is called, what it measures, and where the bar is.

    `value_fn` reads a stats row and returns the current measure; the badge is
    earned at `goal` unless `gate_fn` withholds it. `secret` badges render as a
    lock and their `hint` until earned, so a secret with no hint is a badge with
    no way in. `progress_fn` overrides the default `n/goal` meter for a measure
    that does not read as a count.

    No `reversible` flag, deliberately: every counter here is monotonic, so no
    badge can un-earn itself and none of the sticky-claim reconciliation a
    dippable measure would need has anything to do.
    """

    key: str
    name: str
    emoji: str
    description: str
    category: str
    value_fn: ValueFn
    goal: float
    secret: bool = False
    hint: str = ""
    gate_fn: GateFn | None = None
    progress_fn: ProgressFn | None = None


class PlayRow(Protocol):
    """The fields of one append-only play row that `fold` reads.

    STRUCTURAL, and declared here rather than imported: the row a caller
    actually passes is `store.Play`, and importing that would point this module
    at a component that calls it. Anything carrying these five attributes works,
    which is also what lets the pure lane exercise the fold with no database
    driver in the import graph.
    """

    seat_index: int
    action: str
    rank: int | None
    count: int
    wilds: int


# ------------------------------------------------------------- the catalog --


def _column(name: str) -> ValueFn:
    return lambda stats: stats.get(name, 0) or 0


_VARIANT_PREFIX = {Variant.GREAT_DALMUTI: "gd", Variant.PRESIDENT: "pr"}
"""The per-rank shed counters' variant namespace. The two decks collide on
rank 13 — Jester in Great Dalmuti, King in President — so a player's shed
record is kept per variant and the ladder's capstone counts each deck on
its own terms: only exhausting ONE deck's rank set earns, never a mix."""


def _distinct_ranks_shed(stats: StatsMap) -> float:
    best = 0
    for variant, prefix in _VARIANT_PREFIX.items():
        best = max(best, sum(1 for rank in build_deck(variant)
                             if stats.get(f"shed_{prefix}_rank_{rank}", 0)))
    return best


def _first_ratio(stats: StatsMap) -> float:
    rounds = stats.get("rounds_played", 0) or 0
    if not rounds:
        return 0.0
    return (stats.get("round_firsts", 0) or 0) / rounds


def _career_gate(stats: StatsMap) -> bool:
    return (stats.get("rounds_played", 0) or 0) >= HABITUAL_RULER_MIN_ROUNDS


def _default_progress(current: float, goal: float, _stats: StatsMap) -> str:
    # The numerator is capped so an earned badge reads as a full meter rather
    # than as an over-100% count.
    return f"{int(min(current, goal))}/{int(goal)}"


def _ratio_progress(_current: float, _goal: float, stats: StatsMap) -> str:
    return (f"{stats.get('round_firsts', 0) or 0} firsts over "
            f"{stats.get('rounds_played', 0) or 0} rounds")


def _margin_progress(current: float, goal: float, _stats: StatsMap) -> str:
    return f"best margin {int(current)}/{int(goal)}"


CATALOG: tuple[Achievement, ...] = (
    # Milestones — the long-service record.
    Achievement("pull_up_a_chair", "Pull Up a Chair", "🪑",
                "Finish your first game.", MILESTONES, _column("games"), 1),
    Achievement("village_regular", "Village Regular", "🏘️",
                "Finish 10 games.", MILESTONES, _column("games"), 10),
    Achievement("fixture_at_court", "Fixture at Court", "🏰",
                "Finish 25 games.", MILESTONES, _column("games"), 25),
    Achievement("old_money", "Old Money", "💰",
                "Finish 100 games.", MILESTONES, _column("games"), 100),
    Achievement("first_crown", "First Crown", "👑",
                "Win your first game.", MILESTONES, _column("wins"), 1),
    Achievement("dynasty", "Dynasty", "🏛️",
                "Win 10 games.", MILESTONES, _column("wins"), 10),
    Achievement("divine_right", "Divine Right", "⚡",
                "Win 25 games.", MILESTONES, _column("wins"), 25),
    Achievement("hundred_rounds_war", "The Hundred Rounds War", "⚔️",
                "Play 100 rounds all-time — a war of attrition worthy of the "
                "name.", MILESTONES, _column("rounds_played"), 100),
    Achievement("night_watch", "The Night Watch", "🌙",
                "Take a turn between midnight and 4am UTC.",
                MILESTONES, _column("night_turns"), 1, secret=True,
                hint="The court never truly sleeps."),
    Achievement("quatorze_juillet", "Quatorze Juillet", "🎆",
                "Take a turn on July 14 (UTC) — Bastille Day.",
                MILESTONES, _column("bastille_turns"), 1, secret=True,
                hint="One day a year, the ladder itself is fair game."),

    # The Shedding Ladder — one counter, seven rungs: deck math, then the
    # years the social order was fought over. The capstone reads the
    # per-rank record rather than the rungs' shared counter.
    Achievement("one_of_everything", "Baker's Dozen", "🧺",
                "Shed 13 cards all-time — the first rung of the ladder.",
                SHEDDING_LADDER, _column("cards_shed"), 13),
    Achievement("fifty_two_pickup", "Fifty-Two Pickup", "♠️",
                "Shed 52 cards all-time — a full President deck.",
                SHEDDING_LADDER, _column("cards_shed"), 52),
    Achievement("the_full_eighty", "The Full Eighty", "🎴",
                "Shed 80 cards all-time — the complete Great Dalmuti deck.",
                SHEDDING_LADDER, _column("cards_shed"), 80),
    Achievement("magna_carta", "Magna Carta", "📜",
                "Shed 1215 cards — the year the barons made the king sign.",
                SHEDDING_LADDER, _column("cards_shed"), 1215),
    Achievement("peasants_revolt", "The Peasants' Revolt", "🪓",
                "Shed 1381 cards — Wat Tyler marches on London.",
                SHEDDING_LADDER, _column("cards_shed"), 1381),
    Achievement("storming_the_bastille", "Storming the Bastille", "🏴",
                "Shed 1789 cards — the ladder burns.",
                SHEDDING_LADDER, _column("cards_shed"), 1789),
    Achievement("red_october", "Red October", "🚩",
                "Shed 1917 cards — the last rung of the revolution.",
                SHEDDING_LADDER, _column("cards_shed"), 1917),
    Achievement("one_of_every_rank", "One of Everything", "🃏",
                "Shed at least one card of every rank in a single variant's "
                "deck — the capstone of the whole ladder.",
                SHEDDING_LADDER, _distinct_ranks_shed, 13),

    # Climbing the Ladder — going out first, and what a whole game looked like.
    Achievement("first_among_equals", "First Among Equals", "🥇",
                "Go out first in a round.",
                CLIMBING_THE_LADDER, _column("round_firsts"), 1),
    Achievement("born_to_rule", "Born to Rule", "🍼",
                "Go out first in 25 rounds all-time.",
                CLIMBING_THE_LADDER, _column("round_firsts"), 25),
    Achievement("habitual_ruler", "Habitual Ruler", "📏",
                "Go out first in a third of your rounds.",
                CLIMBING_THE_LADDER, _first_ratio, HABITUAL_RULER_RATIO,
                gate_fn=_career_gate, progress_fn=_ratio_progress),
    Achievement("flawless_reign", "Flawless Reign", "💎",
                "Win a game of three or more rounds after going out first in "
                "every single round.",
                CLIMBING_THE_LADDER, _column("perfect_games"), 1, secret=True,
                hint="Rule every act of the play, curtain to curtain."),
    Achievement("rags_to_riches", "Rags to Riches", "🌅",
                "In a single game, finish one round dead last and a later "
                "round first.",
                CLIMBING_THE_LADDER, _column("rags_games"), 1),
    Achievement("back_to_back", "Back-to-Back Reigns", "🔁",
                "Win two games in a row.",
                CLIMBING_THE_LADDER, _column("win_streak_best"), 2),
    Achievement("landslide", "Landslide", "🗳️",
                "Win a game by a margin of four or more points.",
                CLIMBING_THE_LADDER, _column("best_win_margin"), 4,
                progress_fn=_margin_progress),
    Achievement("middle_management", "Middle Management", "📎",
                "Complete a game of three or more rounds finishing every round "
                "strictly in the middle — never first, never last.",
                CLIMBING_THE_LADDER, _column("middle_games"), 1, secret=True,
                hint="Neither the palace nor the gutter ever learns your name."),

    # Court & Taxation — the exchange, and the revolution that cancels it.
    Achievement("tribute_collector", "Tribute Collector", "🪙",
                "Receive your first card of tribute from a lower rank.",
                COURT_AND_TAXATION, _column("tax_received"), 1),
    Achievement("fat_of_the_land", "Fat of the Land", "🍗",
                "Collect 25 tribute cards all-time.",
                COURT_AND_TAXATION, _column("tax_received"), 25),
    Achievement("bled_dry", "Bled Dry", "🩸",
                "Surrender 25 cards to upward taxation all-time.",
                COURT_AND_TAXATION, _column("tax_paid"), 25),
    Achievement("viva_la_revolucion", "¡Viva la Revolución!", "✊",
                "Be dealt both Jesters and declare a revolution, cancelling "
                "taxation for the deal.",
                COURT_AND_TAXATION, _column("revolutions"), 1),
    Achievement("world_turned_upside_down", "The World Turned Upside Down",
                "🙃",
                "As the Greater Peon, declare a greater revolution and reverse "
                "the entire social order.",
                COURT_AND_TAXATION, _column("greater_revolutions"), 1,
                secret=True,
                hint="The bottom of the ladder hides a lever that flips the "
                     "whole thing."),
    Achievement("creative_accounting", "Creative Accounting", "🧾",
                "As a top role, hand-pick the cards you send back in the "
                "exchange instead of defaulting the lot.",
                COURT_AND_TAXATION, _column("tax_choices"), 1),
    Achievement("uncollected_tribute", "The Uncollected Tribute", "📭",
                "Watch a revolution cancel the tribute owed to your seat.",
                COURT_AND_TAXATION, _column("tribute_cancelled"), 1,
                secret=True,
                hint="You held out your hand. History had other plans."),

    # Table Play — the shape of the sets you put down.
    Achievement("gang_of_four", "Gang of Four", "🎸",
                "Play four of a kind in President — all four copies of a "
                "rank, every one in the deck.",
                TABLE_PLAY, _column("president_quads"), 1),
    Achievement("six_of_the_best", "Six of the Best", "🎯",
                "Play a set of six cards at once — six strokes, delivered to "
                "the whole table.",
                TABLE_PLAY, _column("biggest_set"), 6),
    Achievement("peasant_army", "The Peasant Army", "🪖",
                "Play a set of eight or more cards at once — only the low "
                "ranks muster numbers like that.",
                TABLE_PLAY, _column("biggest_set"), 8),
    Achievement("take_five", "Take Five", "🎷",
                "Play all five 5s at once.",
                TABLE_PLAY, _column("swept_rank_5"), 1),
    Achievement("deep_six", "Deep Six", "⚓",
                "Play all six 6s at once.",
                TABLE_PLAY, _column("swept_rank_6"), 1),
    Achievement("magnificent_seven", "The Magnificent Seven", "🤠",
                "Play all seven 7s at once.",
                TABLE_PLAY, _column("swept_rank_7"), 1),
    Achievement("pieces_of_eight", "Pieces of Eight", "🪙",
                "Play eight of a kind — eight naturals of one rank, no "
                "Jesters padding the count.",
                TABLE_PLAY, _column("natural_set_8"), 1),
    Achievement("cloud_nine", "Cloud Nine", "☁️",
                "Play nine of a kind.",
                TABLE_PLAY, _column("natural_set_9"), 1),
    Achievement("perfect_ten", "The Perfect Ten", "🔟",
                "Play ten of a kind.",
                TABLE_PLAY, _column("natural_set_10"), 1),
    Achievement("eleventh_hour", "The Eleventh Hour", "⏰",
                "Play eleven of a kind.",
                TABLE_PLAY, _column("natural_set_11"), 1),
    Achievement("dirty_dozen", "The Dirty Dozen", "🎖️",
                "Play twelve of a kind.",
                TABLE_PLAY, _column("natural_set_12"), 1),
    Achievement("call_the_tune", "Call the Tune", "🎻",
                "Lead 100 tricks all-time.", TABLE_PLAY, _column("leads"), 100),
    Achievement("send_in_the_clowns", "Send In the Clowns", "🤡",
                "Play your first Jester as a wild alongside numbered cards.",
                TABLE_PLAY, _column("wilds_played"), 1),
    Achievement("court_in_session", "Court in Session", "🫅",
                "Play three or more of one face card — J, Q, or K — in a "
                "single set.",
                TABLE_PLAY, _column("face_trios"), 1),
    Achievement("twenty_two", "Twenty-Two", "✌️",
                "Play a pair of 2s in one set — the strongest cards in "
                "President, together.",
                TABLE_PLAY, _column("deuce_pairs"), 1),
    Achievement("mic_drop", "Mic Drop", "🎤",
                "Go out by leading your final cards — no reply required.",
                TABLE_PLAY, _column("led_out"), 1, secret=True,
                hint="Leave the stage on your own terms."),
    Achievement("four_nines_and_a_fool", "Four Nines and a Fool", "🎭",
                "Beat a set of five or more cards with a set that leans on a "
                "wild.",
                TABLE_PLAY, _column("big_reply_wilds"), 1, secret=True,
                hint="It takes a jester to bring down an army."),
    Achievement("royal_we", "The Royal We", "💍",
                "Play a pair of 1s — the singleton 1 escorted by a Jester.",
                TABLE_PLAY, _column("royal_pairs"), 1, secret=True,
                hint="Majesty travels with an entourage."),

    # Wall of Shame — the tallies nobody is collecting on purpose.
    Achievement("asleep_at_the_table", "Asleep at the Table", "😴",
                "Get auto-passed by the idle timer while holding a perfectly "
                "legal reply.",
                WALL_OF_SHAME, _column("stall_passes"), 1),
    Achievement("bottom_of_the_heap", "Bottom of the Heap", "🕳️",
                "Finish a round in last place.",
                WALL_OF_SHAME, _column("last_streak_best"), 1),
    Achievement("serfs_up", "Serf's Up", "🏄",
                "Finish last in three consecutive rounds.",
                WALL_OF_SHAME, _column("last_streak_best"), 3),
    Achievement("two_coppers", "Two Coppers", "🥉",
                "Complete a game of three or more rounds with two points or "
                "fewer to your name.",
                WALL_OF_SHAME, _column("two_copper_games"), 1),
    Achievement("render_unto_caesar", "Render Unto Caesar", "⚱️",
                "Have taxation confiscate the single strongest card in the "
                "deck from your hand.",
                WALL_OF_SHAME, _column("strongest_taxed"), 1, secret=True,
                hint="What the crown wants, the crown takes."),
    Achievement("fools_errand", "A Fool's Errand", "🎪",
                "Lead a bare Jester set.",
                WALL_OF_SHAME, _column("jester_set_max"), 1),
    Achievement("fools_parade", "The Fools' Parade", "🎠",
                "Lead both Jesters together as a bare rank-13 pair — the "
                "weakest pair in the land.",
                WALL_OF_SHAME, _column("jester_set_max"), 2, secret=True,
                hint="Two of a kind, and neither one helps."),
    Achievement("absentee_landlord", "The Absentee Landlord", "🏚️",
                "Have the table take the host controls off you while it "
                "waited.",
                WALL_OF_SHAME, _column("host_losses"), 1, secret=True,
                hint="Hold the keys to the manor, or someone else will."),
)

CATALOG_BY_KEY: dict[str, Achievement] = {badge.key: badge for badge in CATALOG}


# ------------------------------------------------------------- evaluation --


def _evaluate_one(badge: Achievement, stats: StatsMap,
                  earned_keys: frozenset[str] | set[str]) -> AchievementRow:
    current = badge.value_fn(stats)
    earned = current >= badge.goal
    if earned and badge.gate_fn is not None:
        earned = bool(badge.gate_fn(stats))
    # A persisted claim is the authority once inserted: the player has already
    # been told they earned it, so a later catalog revision that raises the bar
    # must not take it back.
    earned = earned or badge.key in earned_keys
    progress = (badge.progress_fn or _default_progress)(
        current, badge.goal, stats)
    # A LOCKED SECRET's row carries its hint and no other prose. The withholding
    # lives here rather than in the renderer because the renderer is not the only
    # possible reader: a row handed out with the solution on it can be printed by
    # anything that reaches for a name or a description, and one that never
    # carries it cannot leak at all. Earning the badge is what publishes it.
    hidden = badge.secret and not earned
    return AchievementRow(key=badge.key,
                          name="" if hidden else badge.name,
                          emoji="" if hidden else badge.emoji,
                          description="" if hidden else badge.description,
                          category=badge.category,
                          secret=badge.secret, hint=badge.hint, earned=earned,
                          current=current, goal=badge.goal,
                          progress_label=progress)


def evaluate(stats: StatsMap | None,
             earned_keys: frozenset[str] | set[str] | None = None,
             ) -> list[AchievementRow]:
    """Every badge's status for one player, in catalog order.

    `stats` is a `player_stats.stats` row, or None for a player who has never
    committed a turn — treated as all-zero, which earns nothing because every
    goal is positive.
    `earned_keys` is that player's persisted claim set; a badge shows earned if
    its live measure clears the bar OR it is in that set. None keeps `evaluate`
    a pure function of `stats`, which is what the claim fold wants: it is
    deciding what to INSERT, and OR-ing the rows it is about to write against
    would make every claim look already made.

    Postcondition: a secret badge that is not earned comes back with its name,
    emoji and description blank, so its hint is the only prose any reader can
    print. Earning it — by measure or by claim — restores all three.
    """
    stats = stats or {}
    keys = earned_keys or frozenset()
    return [_evaluate_one(badge, stats, keys) for badge in CATALOG]


def earned_count(stats: StatsMap | None,
                 earned_keys: frozenset[str] | set[str] | None = None,
                 ) -> tuple[int, int]:
    """(earned, total) — the `7/50` headline on the browse page."""
    rows = evaluate(stats, earned_keys)
    return sum(1 for row in rows if row.earned), len(rows)


def apply_delta(stats: StatsMap | None,
                delta: PlayerStatsDelta) -> dict[str, int]:
    """One commit's movements merged into a stats row, returning a new row.

    Runs under the row lock inside the claim transaction, which is why it is
    here and not in SQL: a streak is a read-modify-write over two counters, and
    the three merge rules (sum, greater-of, streak event) are the semantics the
    catalog is written against — expressing them as an upsert would move the
    definition of a counter into the persistence layer, where the catalog
    cannot see it.

    Postcondition: `stats` is not mutated; the return value is a fresh dict.
    Postcondition: an event outside the `streak.` namespace raises ValueError.
    The alternative — ignoring it — is a counter that silently never moves,
    which is the one failure mode a lifetime tally cannot recover from.
    """
    merged = {str(name): int(value) for name, value in (stats or {}).items()}
    for name, amount in delta.adds.items():
        merged[name] = merged.get(name, 0) + int(amount)
    for name, value in delta.maxes.items():
        merged[name] = max(merged.get(name, 0), int(value))
    for name, value in delta.events.items():
        if not name.startswith(STREAK_EVENT_PREFIX):
            raise ValueError(
                f"unknown stats event {name!r}: only "
                f"{STREAK_EVENT_PREFIX}* events are understood")
        streak = name[len(STREAK_EVENT_PREFIX):]
        current, best = f"{streak}_streak_current", f"{streak}_streak_best"
        if int(value):
            merged[current] = merged.get(current, 0) + 1
            merged[best] = max(merged.get(best, 0), merged[current])
        else:
            merged[current] = 0
            # Stamped even on a break, so a row carries both halves of a streak
            # from its first event of either kind rather than only once a run
            # has actually happened.
            merged[best] = merged.get(best, 0)
    return merged


# ------------------------------------------------------------- state reads --


def _variant_of(state: Mapping[str, object]) -> Variant:
    return Variant(str(state["variant"]))


def _seats(state: Mapping[str, object]) -> Sequence[str]:
    return [str(player) for player in (state.get("seats") or ())]


def _player_of_seat(state: Mapping[str, object], seat: int) -> str | None:
    seats = _seats(state)
    return seats[seat] if 0 <= seat < len(seats) else None


def _roles(state: Mapping[str, object]) -> list[dict[str, object]]:
    return [dict(role) for role in (state.get("roles") or ())]  # type: ignore[arg-type]


def _standings(state: Mapping[str, object]) -> list[dict[str, object]]:
    return [dict(row) for row in (state.get("standings") or ())]  # type: ignore[arg-type]


def _finishes(row: Mapping[str, object]) -> list[int]:
    return [int(place) for place in (row.get("finishes") or ())]  # type: ignore[arg-type]


def _int_hand(state: Mapping[str, object], seat: int) -> dict[int, int]:
    hands = dict(state.get("hands") or {})  # type: ignore[arg-type]
    held = dict(hands.get(str(seat)) or {})
    return {int(rank): int(count) for rank, count in held.items() if int(count)}


def seat_holds_a_legal_reply(state: Mapping[str, object], seat: int) -> bool:
    """Whether this seat had a play it could legally have made.

    The inverse of `commands._seat_must_pass` over the same engine solver, for
    the one counter that has to tell an idle player from a stuck one: the
    forced-skip cascade only ever auto-passes seats with no legal play, so a
    stall auto-pass over a seat that HELD one is the idle timer acting, and
    that — not the skip — is what Asleep at the Table records.

    Restated here rather than imported because `commands` calls this module and
    an edge back would close the loop; the gate test holds the two predicates
    against each other on the cases both can answer. It differs deliberately on
    one the router treats as unreachable: a seat holding nothing has gone out
    and cannot be auto-passed, and answering "held a legal reply" for an empty
    hand would credit the badge to a player with no cards.
    """
    hand = _int_hand(state, seat)
    if not hand:
        return False
    pile = dict(state.get("pile") or {})  # type: ignore[arg-type]
    if pile.get("is_open", True):
        return True
    replies: tuple[PlayProposal, ...] = enumerate_legal_plays(
        _variant_of(state), hand,
        Pile(is_open=False, rank=int(pile.get("rank", 0)),  # type: ignore[arg-type]
             count=int(pile.get("count", 0)),  # type: ignore[arg-type]
             played_by_seat=int(pile.get("played_by_seat", -1))),  # type: ignore[arg-type]
        seat)
    return bool(replies)


# ------------------------------------------------------------------- fold --


@dataclass
class _Accumulator:
    """Per-player movements under construction, one bucket per merge rule."""

    adds: dict[str, dict[str, int]] = field(default_factory=dict)
    maxes: dict[str, dict[str, int]] = field(default_factory=dict)
    events: dict[str, dict[str, int]] = field(default_factory=dict)

    def add(self, player: str, name: str, amount: int) -> None:
        bucket = self.adds.setdefault(player, {})
        bucket[name] = bucket.get(name, 0) + amount

    def peak(self, player: str, name: str, value: int) -> None:
        bucket = self.maxes.setdefault(player, {})
        bucket[name] = max(bucket.get(name, 0), value)

    def event(self, player: str, name: str, value: int) -> None:
        self.events.setdefault(player, {})[name] = value

    def deltas(self) -> tuple[PlayerStatsDelta, ...]:
        players = sorted(set(self.adds) | set(self.maxes) | set(self.events))
        return tuple(PlayerStatsDelta(player,
                                      adds=self.adds.get(player, {}),
                                      maxes=self.maxes.get(player, {}),
                                      events=self.events.get(player, {}))
                     for player in players)


def fold(*, verb: str, actor_id: str,
         pre_state: Mapping[str, object], post_state: Mapping[str, object],
         committed_status: str, round_over: bool, game_complete: bool,
         declared_revolution: bool, greater_revolution: bool,
         auto_passed: bool, exchange_settled: bool, play: PlayRow | None,
         now: datetime) -> tuple[PlayerStatsDelta, ...]:
    """One accepted commit's badge-relevant facts, as one delta per player.

    Keyword-only on every parameter: thirteen positional arguments of which
    six are booleans is a call site nobody can read, and two of the booleans
    are one word apart.

    `pre_state` is the aggregate the command was applied to; `post_state` is
    the state that was COMMITTED. The two are not interchangeable and each
    counter reads the one that holds its fact:

    - Per-turn counters read `pre_state` and `play` only, never `post_state`.
      A round-ending commit deals the next round into the same write, so the
      committed hands are fresh ones — "went out on a lead" has to come from
      the hand the lead emptied, which is the pre-state hand minus the play.
    - Round and game counters read `post_state["standings"]`, where the engine
      folded this round's finish at the boundary and `deal_next_round` carries
      it forward untouched. Each player's LAST finish is this round's place, so
      the same read works whether the commit advanced or ended the game —
      `finish_order`, which the next deal clears, would not.
    - Taxation counters read `post_state`'s `taxation_result` and `roles`,
      which is where a default exchange settled by the boundary lands.

    `now` is the commit's own UTC wall clock, and the ONLY thing that may read
    it is the two time-based counters. It is a parameter rather than a call to
    `datetime.now` so this module stays pure and the two badges stay testable.

    Postcondition: at most one delta per player, sorted by player id — the
    claim fold takes one row lock per delta in that order, so a second delta
    for one player would take its lock twice.
    Postcondition: `()` for a commit no badge counts, and neither state is
    mutated.
    """
    into = _Accumulator()
    if play is not None:
        _fold_turn(into, actor_id, pre_state, play, auto_passed, now)
    if declared_revolution:
        _fold_revolution(into, actor_id, pre_state, greater_revolution)
    if exchange_settled:
        _fold_exchange(into, verb, actor_id, pre_state, post_state)
    if round_over:
        _fold_round(into, post_state)
    if game_complete and committed_status == "complete":
        # Belt and braces on a monotonic, irreversible counter: lifetime games
        # and wins cannot be taken back, so they are folded only when the record
        # that was committed agrees with the caller's claim about it.
        _fold_game(into, post_state)
    if verb == "escalate_host":
        # The scheduler's host-unset commit, the one path a seated host
        # actually loses the controls on: the engine refuses `claim_host`
        # while a host is seated, so a claim can take them from nobody.
        _fold_host_loss(into, pre_state)
    return into.deltas()


def _fold_turn_clocks(into: _Accumulator, actor_id: str, play: PlayRow,
                        auto_passed: bool, now: datetime,
                        pre_state: Mapping[str, object]) -> None:
    """The turn's clock and stall marks: everything decided before the cards.

    Both clock badges say "take a turn", and an auto-pass is the turn the
    player did NOT take: the stall scheduler commits it with the AWAITED
    player in `actor_id`, so an unguarded read would credit The Night Watch
    for being asleep at 2am on the same commit that records them as asleep.
    """
    if not auto_passed:
        if now.hour < NIGHT_ENDS_AT_HOUR:
            into.add(actor_id, "night_turns", 1)
        if (now.month, now.day) == BASTILLE_DAY:
            into.add(actor_id, "bastille_turns", 1)
    if auto_passed and seat_holds_a_legal_reply(pre_state, int(play.seat_index)):
        into.add(actor_id, "stall_passes", 1)


def _fold_turn(into: _Accumulator, actor_id: str,
               pre_state: Mapping[str, object], play: PlayRow,
               auto_passed: bool, now: datetime) -> None:
    _fold_turn_clocks(into, actor_id, play, auto_passed, now, pre_state)
    if play.action not in ("lead", "play"):
        return
    seat = int(play.seat_index)
    variant = _variant_of(pre_state)
    rank = int(play.rank) if play.rank is not None else 0
    count = int(play.count)
    wilds = int(play.wilds)
    size = count + wilds
    into.add(actor_id, "cards_shed", size)
    into.peak(actor_id, "biggest_set", size)
    # The per-rank shed record feeds the ladder's capstone: a set marks its
    # OWN rank only, so a Jester spent as a wild beside numbered cards marks
    # nothing (the same rank-unit rule `jester_set_max` follows), and a typed
    # Jester-plus-wild spelling of a rank-13 set marks 13 exactly once.
    if variant is not None and rank in build_deck(variant):
        into.add(actor_id,
                 f"shed_{_VARIANT_PREFIX[variant]}_rank_{rank}", 1)
    if play.action == "lead":
        into.add(actor_id, "leads", 1)
        if sum(_int_hand(pre_state, seat).values()) == size:
            into.add(actor_id, "led_out", 1)
    if variant is Variant.GREAT_DALMUTI:
        _fold_dalmuti_set(into, actor_id, pre_state, play, rank, count, wilds)
    elif variant is Variant.PRESIDENT:
        _fold_president_set(into, actor_id, rank, count)


def _fold_dalmuti_set(into: _Accumulator, actor_id: str,
                      pre_state: Mapping[str, object], play: PlayRow,
                      rank: int, count: int, wilds: int) -> None:
    """The set shapes only Great Dalmuti's deck can make.

    A Jester is both this deck's wild and its own weakest rank, so a bare
    rank-13 set is a Fool's Errand and never a wild play (GD-035a); and rank 1
    is a singleton, so a pair of it is necessarily the 1 plus a Jester.
    The deck deals exactly `rank` copies of every rank, so a wild-free set
    whose count equals its rank IS the rank's every copy — the sweeps — and a
    wild-free set of 8..12 naturals is an exact natural set of that size
    (only ranks 8..12 hold enough copies to make one; the rank itself is
    free, so eight 9s counts as eight of a kind without being all the 9s).
    Wilds disqualify both: a padded set never claims the rank's completeness
    nor the natural size — the wild-tolerant size ladder (`biggest_set`'s
    rungs) is where padded sets land instead.
    """
    if wilds and rank != JESTER_RANK:
        into.add(actor_id, "wilds_played", wilds)
    if wilds == 0:
        if rank in _SWEEP_RANKS and count == rank:
            into.add(actor_id, f"swept_rank_{rank}", 1)
        if count in _NATURAL_SET_SIZES:
            into.add(actor_id, f"natural_set_{count}", 1)
    if rank == JESTER_RANK:
        # `count + wilds`, because `hand.holds` accepts that many Jesters for
        # a rank-13 set: the typed spelling `play 13 1 1` (one Jester plus one
        # wild) is a legal bare two-Jester lead and records `count=1, wilds=1`.
        into.peak(actor_id, "jester_set_max", count + wilds)
    if rank == _STRONGEST_RANK[Variant.GREAT_DALMUTI] and count + wilds >= 2:
        into.add(actor_id, "royal_pairs", 1)
    pile_size = int(dict(pre_state.get("pile") or {}).get("count", 0))  # type: ignore[arg-type]
    if play.action == "play" and wilds and pile_size >= BIG_REPLY_PILE:
        into.add(actor_id, "big_reply_wilds", 1)


def _fold_president_set(into: _Accumulator, actor_id: str, rank: int,
                        count: int) -> None:
    """The set shapes only President's deck can make: it has four of its
    strongest rank where Great Dalmuti has one, and it has face cards at
    all."""
    if rank == _STRONGEST_RANK[Variant.PRESIDENT] and count >= 2:
        into.add(actor_id, "deuce_pairs", 1)
    if rank in PRESIDENT_FACE_RANKS and count >= 3:
        into.add(actor_id, "face_trios", 1)
    # A four-count IS four of a kind here: the deck holds exactly four copies
    # of every rank and no wilds, so `count >= 4` means all four of something.
    # This is `gang_of_four`'s counter — President-fed by construction, which
    # is what makes that badge President-only (a Great-Dalmuti set of four
    # never reaches this fold).
    if count >= 4:
        into.add(actor_id, "president_quads", 1)


def _fold_revolution(into: _Accumulator, actor_id: str,
                     pre_state: Mapping[str, object], greater: bool) -> None:
    into.add(actor_id, "revolutions", 1)
    if greater:
        # A greater revolution IS a revolution (GD-024 extends GD-023), so it
        # counts on both.
        into.add(actor_id, "greater_revolutions", 1)
    for role in _roles(pre_state):
        if int(role.get("tax_cards", 0) or 0) <= 0:  # type: ignore[arg-type]
            continue
        owed = _player_of_seat(pre_state, int(role.get("seat_index", -1)))  # type: ignore[arg-type]
        if owed is not None and owed != actor_id:
            into.add(owed, "tribute_cancelled", 1)


def _fold_exchange(into: _Accumulator, verb: str, actor_id: str,
                   pre_state: Mapping[str, object],
                   post_state: Mapping[str, object]) -> None:
    strongest = str(_STRONGEST_RANK[_variant_of(post_state)])
    owed = {int(role.get("seat_index", -1)): int(role.get("tax_cards", 0) or 0)  # type: ignore[arg-type]
            for role in _roles(post_state)}
    result = dict(post_state.get("taxation_result") or {})  # type: ignore[arg-type]
    for seat_key, moved in sorted(result.items(), key=lambda kv: int(kv[0])):
        player = _player_of_seat(post_state, int(seat_key))
        if player is None:
            continue
        _fold_seat_exchange(into, player, owed.get(int(seat_key), 0),
                            dict(moved.get("gave") or {}),
                            dict(moved.get("got") or {}), strongest)
    # The badge is for CHOOSING, and every hand-picker earns it at
    # settlement — not only the seat whose commit settled the window: earlier
    # picks accumulate in `taxation_chosen` (the settle clears it), and a
    # scheduler-settled window credits its pickers the same way. A seat that
    # never picked is simply absent from the map — a defaulted seat is nobody
    # chose FOR. The settling actor joins the set when the settle itself is a
    # typed `tax` commit (their final pick is not in the pre-state map).
    credited = {actor_id} if verb == "tax" else set()
    for seat_key in (pre_state.get(TAXATION_CHOSEN_KEY) or {}):
        player = _player_of_seat(pre_state, int(seat_key))
        if player is not None:
            credited.add(player)
    for player in credited:
        into.add(player, "tax_choices", 1)


def _fold_seat_exchange(into: _Accumulator, player: str, direction: int,
                        gave: Mapping[str, object], got: Mapping[str, object],
                        strongest: str) -> None:
    """One seat's side of a settled exchange.

    Both sides gave AND got — the high roles choose which cards to send back
    down — so the sign of the seat's own tax obligation is the only thing that
    says which way the tribute ran. A seat that owed nothing traded nothing.
    """
    if direction > 0:
        received = sum(int(count) for count in got.values())
        if received:
            into.add(player, "tax_received", received)
    elif direction < 0:
        paid = sum(int(count) for count in gave.values())
        if paid:
            into.add(player, "tax_paid", paid)
        into.add(player, "strongest_taxed",
                 1 if int(gave.get(strongest, 0)) else 0)  # type: ignore[arg-type]


def _fold_round(into: _Accumulator, post_state: Mapping[str, object]) -> None:
    places = {str(row["player_id"]): _finishes(row)[-1]
              for row in _standings(post_state) if _finishes(row)}
    if not places:
        return
    last = max(places.values())
    for player, place in sorted(places.items()):
        into.add(player, "rounds_played", 1)
        into.add(player, "round_firsts", 1 if place == 1 else 0)
        into.event(player, "streak.last", 1 if place == last else 0)


def _fold_game(into: _Accumulator, post_state: Mapping[str, object]) -> None:
    standings = _standings(post_state)
    if not standings:
        return
    # The same order `commands._overall_winner` reads: most points, ties broken
    # on player id ascending. A fold that named a different winner would credit
    # the badge to a seat the channel was never told had won.
    ranked = sorted(standings,
                    key=lambda row: (-int(row["points"]), str(row["player_id"])))  # type: ignore[arg-type]
    winner = str(ranked[0]["player_id"])
    runner_up = int(ranked[1]["points"]) if len(ranked) > 1 else 0  # type: ignore[arg-type]
    margin = int(ranked[0]["points"]) - runner_up  # type: ignore[arg-type]
    last = max((place for row in standings for place in _finishes(row)),
               default=0)
    for row in standings:
        _fold_player_game(into, row, winner=winner, margin=margin, last=last)


def _fold_player_game(into: _Accumulator, row: Mapping[str, object], *,
                      winner: str, margin: int, last: int) -> None:
    """One player's whole game, read off their standings row.

    Every flag is stamped whether or not it fired, so a stats row carries the
    complete shape of a finished game from the first one and a browse meter can
    honestly read `0/1` instead of going missing.

    Three of them ask for a game of at least `LONG_GAME_ROUNDS`: a reign, a
    career of mediocrity and a scoreless showing all mean nothing over two
    rounds, where one deal's luck decides them.
    """
    player = str(row["player_id"])
    finishes = _finishes(row)
    long_game = len(finishes) >= LONG_GAME_ROUNDS
    won = player == winner
    into.add(player, "games", 1)
    into.add(player, "wins", 1 if won else 0)
    into.add(player, "perfect_games",
             1 if won and long_game and all(place == 1
                                            for place in finishes) else 0)
    into.add(player, "rags_games", 1 if _climbed(finishes, last) else 0)
    into.add(player, "middle_games",
             1 if long_game and all(1 < place < last
                                    for place in finishes) else 0)
    into.add(player, "two_copper_games",
             1 if long_game and int(row["points"]) <= TWO_COPPERS else 0)  # type: ignore[arg-type]
    into.event(player, "streak.win", 1 if won else 0)
    if won:
        # A margin is a property of a win; a loser has none to better.
        into.peak(player, "best_win_margin", margin)


def _climbed(finishes: Sequence[int], last: int) -> bool:
    """Whether a last place was followed, later in the same game, by a first.

    `finishes` is chronological (`engine.roles.update_standings` appends one
    place per round), so the ORDER is the whole claim: finishing first and then
    last is not a climb.
    """
    for index, place in enumerate(finishes):
        if place == last and 1 in finishes[index + 1:]:
            return True
    return False


def _fold_host_loss(into: _Accumulator,
                    pre_state: Mapping[str, object]) -> None:
    """The seated host the table took the controls off while it waited.

    Read from the PRE-state, where `host_seat` still names them — the commit
    this fold rides on is the one unsetting it. `actor_id` is "system" (the
    scheduler), so there is no self-claim case to exclude: an escalation
    always takes the controls off whoever holds them."""
    seat = pre_state.get("host_seat")
    if seat is None:
        return
    losing_host = _player_of_seat(pre_state, int(seat))  # type: ignore[arg-type]
    if losing_host is not None:
        into.add(losing_host, "host_losses", 1)
