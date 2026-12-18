#!/usr/bin/env python3
"""Drive a full game on a real Mattermost server — and FAIL LOUDLY if it is wrong.

    python scripts/mm_demo_game.py --channel test --players 5 --rounds 2
    python scripts/mm_demo_game.py --variant president --players 5 --manual-pass

Stdlib only, and deliberately so — this adds nothing to `pyproject.toml`, so
`req~rt.dependencies~1`'s clean-install gate is untouched.

WHY THIS CAN POLL REST AT ALL
-----------------------------
Because of D-020. A private intent is delivered as a DIRECT MESSAGE, which is a
real post: readable over `GET /channels/{id}/posts`, on any device, forever.
If a deployment ever falls back to ephemeral — D-020 keeps it as the fallback
for a server whose policy forbids DMs — this harness will see no prompts and
say so rather than hanging.

WHAT IS REAL HERE
-----------------
All of it. The users, their sessions, the channel, the slash commands (issued
via `/api/v4/commands/execute`) and the button presses (via
`/api/v4/posts/{post_id}/actions/{action_id}`) all go THROUGH Mattermost, which
relays each to the service exactly as it does for a human. Mattermost STRIPS
the `integration` block from every post it serves to a client, so replaying a
signed context is impossible — the action endpoint is the only way a click can
happen at all, which also makes this harness strictly more faithful than a
hand-built callback could be.

WHAT IS ASSERTED (the part that used to be missing)
---------------------------------------------------
The first version of this file pressed buttons, printed a transcript and
exited 0 whether the game was correct or nonsense. Every check below exists
because its absence let a real defect through, or because the two variants
disagree about the rule it pins:

  * every press's ACK is read back — an accepted press rewrites the pressed
    post to a confirmation, a refused one to a denial, and HTTP 200 alone is
    evidence of NOTHING (a fully-refused game returns 200 every time);
  * deck conservation at each deal — the summed dealt hands equal the
    variant's whole deck (80 great-dalmuti / 52 president);
  * no hand ever GROWS mid-round;
  * no error text ever reaches a player (malformed / Traceback / unsupported /
    internal);
  * the game reaches a real "Game over" with a standings table whose row
    count, Rounds column and headline winner all agree with the run;
  * at five seats the neutral middle role (Merchant / Citizen) exchanges
    NOTHING in taxation and is never prompted to choose (GD-021 / PR-009a);
  * the paired seats exchange exactly (2,1,1,2) cards, reciprocally;
  * round one has no taxation at all (D-013);
  * the taxation picker offers the seat's WEAKEST ranks first, where weakest
    is the VARIANT'S — descending in great-dalmuti, ascending in president;
  * president never opens a revolution window and never renders a wild
    affordance; a typed `declare_revolution` is refused;
  * a manual-pass game contains no auto-pass announcement — every pass is a
    real click.

EXIT CODES — each terminal outcome distinguishable by machine:
  0  game over reached, zero violations
  1  one or more invariant violations (the game may still have completed)
  2  environment / usage error
  3  idle stall — no new prompt within the idle window
  4  press cap hit without a game over
  5  lobby failure — create / join / start refused, or the channel was busy
  6  clean game, but no revolution window occurred (--require-revolution)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import NamedTuple, cast

DEFAULT_PASSWORD = "Demo-Dalmuti-2026!"  # nosec B105 - throwaway demo accounts
"""Password for every created demo account. Throwaway accounts; committed on
purpose so a second operator can log in and watch a run in a browser."""

USERNAME_PREFIX = "demo-dalmuti"
"""Default demo-account prefix. CONCURRENT runs must each use their own
--user-prefix: the app keeps one game per CHANNEL, but every private prompt
lands in the per-USER bot DM — so two live games sharing players interleave
their prompts in one DM stream, and two harnesses press each other's buttons
(the second press of a rewritten post 404s with "Invalid action id").
Measured, not theorized: a three-game fan-out sharing five users produced
exactly that, in every run at once."""

POLL_SECONDS = 0.75
"""Sleep between polling sweeps WHEN NOTHING HAPPENED. A sweep that pressed at
least one button loops again immediately — the table is hot and the next
prompt is probably already waiting. This is the difference between a one-hour
matrix and a three-hour one."""

IDLE_LIMIT_SECONDS = 45.0
"""How long with no new prompt before calling the table idle. A stall detector,
not a pacing knob — a real turn lands in well under a second."""

MAX_PRESSES = 3000
"""Backstop so a rules bug that never ends a round cannot spin against a live
server. Generous because a real game is long: this bot always plays the
SMALLEST legal set, and a measured 4-player round-one took 403 presses.
Scaled by round count in `_drive_game`: a measured 5-player manual-pass round
costs ~335 presses, so 700 per round is 2x headroom."""

#: Transient transport faults get this many attempts before the run gives up.
#: An HTTPError is NOT retried: that is the server answering, and the answer
#: is the result.
_TRANSPORT_ATTEMPTS = 4
_TRANSPORT_BACKOFF_SECONDS = 2.0

EXIT_OK = 0
EXIT_VIOLATIONS = 1
EXIT_ENV = 2
EXIT_IDLE = 3
EXIT_PRESS_CAP = 4
EXIT_LOBBY = 5
EXIT_NO_REVOLUTION = 6


def missing_required_revolution(declarations: list[dict],
                                require: str | None) -> bool:
    """Whether a --require-revolution run failed to produce its evidence.

    Not a violation — an unlucky deal is not a defect — but not a pass
    either: the outer repeat-until loop re-rolls on exit 6."""
    if not require:
        return False
    kinds = {d["kind"] for d in declarations}
    if require == "greater":
        return "greater" not in kinds
    return not kinds

VARIANT_INFO: dict[str, dict] = {
    "great-dalmuti": {
        "deck_size": 80,          # GD-001: rank n × n for 1..12, + 2 Jesters
        "min_players": 4, "max_players": 8,   # GD-004 / GD-005a
        "roles5": ("Greater Dalmuti", "Lesser Dalmuti", "Merchant",
                   "Lesser Peon", "Greater Peon"),
        "low_is_strong": True,    # GD-028
        "has_revolution": True,   # GD-023
        "wilds": True,            # two Jesters
    },
    "president": {
        "deck_size": 52,          # PR-001: 13 ranks × 4
        "min_players": 4, "max_players": 7,   # PR-005
        "roles5": ("President", "Vice-President", "Citizen",
                   "Vice-Scum", "Scum"),
        "low_is_strong": False,   # PR-023
        "has_revolution": False,  # round.detect_revolution is hardcoded False
        "wilds": False,           # PR-003 / PR-027: no jokers, no wilds
    },
}

#: Every FIXED ack `http_api._confirmation` can produce for a verb this bot
#: presses. An ack outside this set, outside `PLAY_ACK_MARKER` below, and
#: outside the tolerated-refusal set is a violation BY DESIGN — loud beats
#: silently absorbing a new failure mode.
SUCCESS_ACKS = {
    "You passed.",
    "Choose how many.",
    "Declined. The exchange stands for this deal.",
    "Revolution called — taxation is cancelled for this deal.",
}

#: The accepted-play ack's opening. It is the one ack carrying CONTENT — the
#: set played and the cards left — so it cannot be matched by equality the way
#: every ack above is. Matched as a PREFIX, not merely contained: the marker
#: has to identify the message as our own ack rather than any text that
#: happens to mention playing.
#:
#: Deliberately not `Your hand: ` in any form. `HAND_RE` below parses hand
#: renders out of DMs for the conservation check, and an ack in that shape
#: would enter it as a pre-play snapshot stamped with the ack's own time,
#: failing a game that is correct.
PLAY_ACK_MARKER = "You played `"

#: The accepted-taxation ack's opening. Content-bearing like the play ack —
#: it names the cards sent down, and may add what a second pick refused — so
#: equality cannot match it either.
TAX_ACK_MARKER = "You sent `"

#: What an outcome line leads with (`http_api.ACCEPTED_MARKER` /
#: `REFUSED_MARKER`). A press APPENDS its outcome to the prompt it sat on
#: rather than replacing it, so these are the seam between the two.
ACCEPTED_MARKER = "✅ "
REFUSED_MARKER = "🚫 "

#: `commands.route`'s stale-capability refusal, and its optimistic-lock
#: VersionConflict retry. Both are TOLERATED at a low rate: with five bots
#: pressing back-to-back, a prompt can be superseded between render and
#: press, and two same-sweep presses can race one commit — a human racing an
#: auto-pass cascade hits the same walls. A high rate means the renderer is
#: serving stale controls, which IS a defect.
STALE_ACK_MARKER = "the table has moved on since that prompt"
CONFLICT_ACK_MARKER = "the table has moved; please try again"

#: `commands.ALREADY_REFUSED` — the answer a REDELIVERY of an already-refused
#: event gets. Its own outcome kind rather than "stale": the stale bucket's
#: violation reads "the renderer serving stale controls", and a replay is
#: neither racing nor a renderer fault but the platform delivering one event
#: twice. Folding it in would let a resume-time burst trip a violation naming
#: the wrong cause. Tolerated, counted, and warned on — never a violation.
REPLAY_ACK_MARKER = "that action was already refused; nothing has been applied"

ERROR_TEXT = re.compile(r"malformed|traceback|unsupported|internal error",
                        re.IGNORECASE)

HAND_RE = re.compile(r"Your hand: `([^`]+)`")
HAND_EMPTY_RE = re.compile(r"Your hand(?: is empty\.|: \(empty\))")
TAX_SENT_RE = re.compile(r"you sent `([^`]+)`")
TAX_GOT_RE = re.compile(r"received `([^`]+)`")
TAX_NOTICE_MARKER = "Taxation: you"
TAX_PICKER_MARKER = "Taxation: choose"
REVOLUTION_PROMPT_MARKER = "both Jesters"
AUTO_PASS_MARKER = "was passed for automatically"  # nosec B105 - notice text, not a credential
ROUND_OVER_MARKER = "The round is over."
HIERARCHY_ENTRY_RE = re.compile(r"(\d+)\.\s+@?([\w.\-]+)\s+\(([^)]+)\)")
GAME_OVER_RE = re.compile(r"Game over(?: — @?([\w.\-]+) wins!)?")
STANDINGS_ROW_RE = re.compile(r"^(\d+)\s+(-?\d+)\s+(\d+)\s+@?(\S+)\s*$",
                              re.MULTILINE)
PLAY_BUTTON_RE = re.compile(r"^playx(\d+)x(\d+)(?:x(\d+))?$")
TAX_BUTTON_RE = re.compile(r"^taxx(\d+)$")
DECLARATION_RE = re.compile(r"@?([\w.\-]+) called a (GREATER )?revolution")
GREATER_LEADER_RE = re.compile(r"so @?([\w.\-]+) leads the first trick")

#: DM posts delivered by the SAME commit as a round boundary can land a few
#: hundred ms either side of the boundary announcement. Taxation only happens
#: AT boundaries, so a taxation post this close to one snaps forward to it.
BOUNDARY_SLACK_MS = 15_000


def call(base: str, token: str, method: str, path: str, payload: object = None,
         *, want_headers: bool = False) -> object:
    url = f"{base.rstrip('/')}/api/v4{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    last: Exception | None = None
    for attempt in range(_TRANSPORT_ATTEMPTS):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 # nosec B310 - https base from env
                body = resp.read()
                parsed = json.loads(body) if body else {}
                return (parsed, dict(resp.headers)) if want_headers else parsed
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"{method} {path} -> {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            last = exc
            if attempt < _TRANSPORT_ATTEMPTS - 1:
                time.sleep(_TRANSPORT_BACKOFF_SECONDS * (attempt + 1))
    raise RuntimeError(f"{method} {path} -> transport failed after "
                       f"{_TRANSPORT_ATTEMPTS} attempts: {last}")


def ensure_user(base: str, admin: str, index: int, password: str,
                prefix: str = USERNAME_PREFIX) -> dict:
    username = f"{prefix}-{index}"
    try:
        return call(base, admin, "GET", f"/users/username/{username}")
    except RuntimeError:
        return call(base, admin, "POST", "/users", {
            "email": f"{username}@dalmuti.invalid", "username": username,
            "password": password, "nickname": f"Demo {index}",
        })


def add_to(base: str, admin: str, team_id: str, channel_id: str,
           user_id: str) -> None:
    """Team + channel membership. An 'already a member' error is the no-op."""
    for path, payload in (
        (f"/teams/{team_id}/members", {"team_id": team_id, "user_id": user_id}),
        (f"/channels/{channel_id}/members", {"user_id": user_id}),
    ):
        try:
            call(base, admin, "POST", path, payload)
        except RuntimeError as exc:
            if "already" not in str(exc).lower():
                raise


def text_of(post: dict) -> str:
    """A post's full player-visible text: the message PLUS every attachment's
    text. Since the adapter blanks the message on actionable prompts and
    carries the words in `props.attachments[].text`, reading `message` alone
    misses every prompt body."""
    parts = [str(post.get("message") or "")]
    for att in (post.get("props") or {}).get("attachments") or []:
        parts.append(str(att.get("text") or ""))
    return "\n".join(p for p in parts if p)


def buttons_of(post: dict) -> list[dict]:
    """Every interactive button in a post: `props.attachments[].actions[]`.
    Only `id` and `name` — the signed `integration` block is server-side."""
    out = []
    for att in (post.get("props") or {}).get("attachments") or []:
        for action in att.get("actions") or []:
            if action.get("id") and action.get("type") == "button":
                out.append({"id": action["id"], "name": action.get("name", "")})
    return out


#: President renders its ranks as CARD FACES, and its internal ranks 3..15 encode
#: 3-10/J/Q/K/A/2 (`engine.deck.rank_label`). Every check below counts and
#: compares INTERNAL ranks, so a face has to be mapped back or a Queen simply
#: disappears from a parsed hand — which would silently break deck conservation
#: and the picker-order check for every president run.
PRESIDENT_FACES = {"j": 11, "q": 12, "k": 13, "a": 14, "2": 15}


def parse_cards(span: str, variant: str = "great-dalmuti") -> list[int]:
    """Card tokens from a `hand_inline` span, as INTERNAL ranks.

    One token per card, rank groups separated by `·`, which is dropped.

    Great Dalmuti's ranks are its card names, so its parsing is unchanged and
    the default keeps every caller that has no variant to hand byte-identical.
    """
    if variant != "president":
        return [int(tok) for tok in span.split() if tok.isdigit()]
    cards = []
    for tok in span.split():
        face = PRESIDENT_FACES.get(tok.lower())
        if face is not None:
            cards.append(face)
        elif tok.isdigit():
            cards.append(int(tok))
    return cards


def parse_hand(text: str, variant: str = "great-dalmuti") -> list[int] | None:
    """The card tokens of a rendered "Your hand:" line, or None when the text
    carries no hand. An empty hand parses as []."""
    m = HAND_RE.search(text)
    if m:
        return parse_cards(m.group(1), variant)
    if HAND_EMPTY_RE.search(text):
        return []
    return None


def board_roles(text: str) -> dict[str, str]:
    """username -> role name from a rendered board's seat rows.

    A role-bearing row has three ` — `-joined fields (seat+name+score, badge+role,
    cards); a lobby or pre-role row has two and is skipped. The current
    seat's trailing "to act" marker rides the cards field, so it never
    touches the role. The score annotation ("(N pts)") in the first part
    is stripped before extracting the username."""
    roles: dict[str, str] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(" — ")]
        if len(parts) < 3:
            continue
        # First part is "1. @p1 (4 pts)" — extract just the username
        first = re.sub(r"\s+\(\d+\s+pts?\)$", "", parts[0])
        if not re.match(r"\d+\.\s+@?[\w.\-]+$", first):
            continue
        user = first.split(".", 1)[1].strip().lstrip("@")
        role = re.sub(r"^[^A-Za-z]*", "", parts[1]).strip()
        if role:
            roles[user] = role
    return roles


def classify_ack(text: str) -> str:
    """One press outcome: ok / stale / refused / unknown."""
    stripped = text.strip()
    if (stripped in SUCCESS_ACKS
            or stripped.startswith(PLAY_ACK_MARKER)
            or stripped.startswith(TAX_ACK_MARKER)):
        return "ok"
    if REPLAY_ACK_MARKER in stripped:
        return "replayed"
    if STALE_ACK_MARKER in stripped or CONFLICT_ACK_MARKER in stripped:
        return "stale"
    if (stripped.startswith("denied:")
            or "no longer the live game" in stripped
            or re.search(r"\((?:GD|PR)-\d+[a-z]?\)\s*$", stripped)):
        return "refused"
    return "unknown"


def choose(buttons: list[dict], *, declare: bool = False) -> dict | None:
    """Pick a button the way an impatient player would.

    `tax` FIRST: a taxation window pauses the round with nobody on turn, so a
    bot that never answers it stalls the whole table. `play` before `pass`
    drives the round toward an ending. `declare` outranks `decline` ONLY in
    the targeted revolution runs (--declare-revolution): a smoke game stays
    deterministic by declining, and the declare branch gets proven on
    purpose rather than by coin flip.
    """
    order = (("tax", "play", "pick", "declare", "decline", "pass")
             if declare else
             ("tax", "play", "pick", "decline", "pass"))
    for preferred in order:
        for b in buttons:
            if str(b["id"]).startswith(preferred):
                return b
    return buttons[0] if buttons else None


class Recorder:
    """Everything the run observed, replayable by the verifier.

    `posts` holds each post's LATEST fetched state — boards are updated in
    place and pressed prompts are rewritten to their ack, so the newest state
    is the meaningful one; `first_texts` keeps the text each post had when
    first seen, which for a pressed prompt is the prompt itself.
    """

    def __init__(self) -> None:
        self.posts: dict[str, dict] = {}
        self.first_texts: dict[str, str] = {}
        self.first_buttons: dict[str, list[dict]] = {}
        self.presses: dict[str, dict] = {}
        self.violations: list[dict] = []
        self.warnings: list[dict] = []
        self.board_history: list[tuple[int, str]] = []
        self.declarations: list[dict] = []

    def record(self, post: dict, where: str) -> None:
        pid = post.get("id")
        if not pid:
            return
        if pid not in self.first_texts:
            self.first_texts[pid] = text_of(post)
            self.first_buttons[pid] = buttons_of(post)
        if where == "channel" and "Seats" in text_of(post):
            stamp = max(int(post.get("create_at") or 0),
                        int(post.get("update_at") or 0))
            prior = self.posts.get(pid)
            if prior is None or prior["text"] != text_of(post):
                self.board_history.append((stamp, text_of(post)))
        self.posts[pid] = {
            "where": where,
            "user_id": str(post.get("user_id") or ""),
            "create_at": int(post.get("create_at") or 0),
            "update_at": int(post.get("update_at") or 0),
            "text": text_of(post),
            "buttons": buttons_of(post),
        }

    def violate(self, check: str, detail: str) -> None:
        self.violations.append({"check": check, "detail": detail})
        print(f"  !! VIOLATION [{check}] {detail}")

    def warn(self, check: str, detail: str) -> None:
        self.warnings.append({"check": check, "detail": detail})
        print(f"  ~~ warning [{check}] {detail}")


def press(base: str, player: dict, post: dict, button: dict,
          rec: Recorder) -> str:
    """Click a button FOR REAL, through Mattermost's own action endpoint, and
    REGISTER the press so its ack can be read back later.

    HTTP 200 here is NOT acceptance: a refused move also answers 200, with the
    refusal delivered by rewriting the pressed post. The rewrite is what the
    verifier reads. A run where every press was refused used to look identical
    to a clean game — that is the single seam this class of harness dies on.
    """
    path = f"/posts/{post['id']}/actions/{button['id']}"
    rec.presses[post["id"]] = {
        "player": player["username"], "button_id": button["id"],
        "button_name": button.get("name", ""),
        "at_ms": int(time.time() * 1000), "ack": None, "outcome": None,
    }
    try:
        call(base, player["token"], "POST", path, {})
        return "200"
    except RuntimeError as exc:
        rec.presses[post["id"]]["outcome"] = "http_error"
        rec.presses[post["id"]]["ack"] = str(exc)[-200:]
        return str(exc)[-160:]


def ack_of(text: str, first_text: str | None) -> str:
    """The ack a pressed post now carries.

    A press APPENDS its outcome to the prompt and drops the buttons, so the ack
    is the DELTA — whatever the post gained after the text it first showed —
    with its ✅/🚫 marker stripped. Classifying the WHOLE text instead would
    feed the prompt's own words to `classify_ack` and land every accepted turn
    in "unknown".

    Falls back to the whole text when there is no common prefix to subtract.
    Two real cases, neither hypothetical: a post first seen only AFTER its
    append (the sweep missed the prompt), and a game already in flight under a
    build that REPLACED the prompt rather than appending to it.
    """
    body = text.strip()
    prefix = (first_text or "").strip()
    if prefix and body.startswith(prefix) and body != prefix:
        body = body[len(prefix):].strip()
    for marker in (ACCEPTED_MARKER, REFUSED_MARKER):
        if body.startswith(marker):
            return body[len(marker):].strip()
    return body


def settle_acks(rec: Recorder) -> None:
    """Classify every press whose post has been re-fetched since the click.

    A press appends its outcome to the post and clears its buttons, so a post
    whose text still equals its pre-press prompt has not been settled yet —
    left pending for a later sweep or the final fetch. The ack itself is the
    appended remainder (`ack_of`), never the whole post.
    """
    for pid, entry in rec.presses.items():
        if entry["outcome"] is not None:
            continue
        post = rec.posts.get(pid)
        if post is None:
            continue
        if post["text"] == rec.first_texts.get(pid) and post["buttons"]:
            continue  # not settled yet
        entry["ack"] = ack_of(post["text"], rec.first_texts.get(pid))
        entry["outcome"] = classify_ack(entry["ack"])


# ---------------------------------------------------------------------------
# The verifier: every invariant, run against the recorder after the game.
# ---------------------------------------------------------------------------

def verify_run(rec: Recorder, *, variant: str, players: list[dict],
               rounds: int, taxation_choice: bool, manual_pass: bool,
               bot_id: str, t0: int,
               game_over_text: str | None,
               require_revolution: str | None = None) -> None:
    info = VARIANT_INFO[variant]
    names = [p["username"] for p in players]
    _verify_press_acks(rec)
    _verify_no_error_text(rec, t0)
    boundaries = _channel_timeline(rec, bot_id, t0, manual_pass)
    _verify_completion(rec, game_over_text, names, rounds, boundaries)
    _verify_hierarchies(rec, info, names, boundaries)
    _verify_revolutions(rec, info, names, boundaries, t0, bot_id,
                        require_revolution)
    _verify_taxation(rec, info, variant, names, boundaries, t0,
                     taxation_choice)
    _verify_variant_rendering(rec, info, variant, t0)
    _verify_hands(rec, info, variant, names, boundaries, t0)


def _verify_press_acks(rec: Recorder) -> None:
    """Press acks: no control that cannot succeed."""
    outcomes = {"ok": 0, "stale": 0, "replayed": 0, "refused": 0, "unknown": 0,
                "http_error": 0, "pending": 0}
    for entry in rec.presses.values():
        outcome = entry["outcome"] or "pending"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if outcome == "refused":
            rec.violate("press-refused",
                        f"{entry['player']} pressed {entry['button_id']} "
                        f"({entry['button_name']!r}) and was refused: "
                        f"{entry['ack']!r} — a rendered control the server "
                        f"then denied for a reason the renderer knew")
        elif outcome == "unknown":
            rec.violate("press-ack-unknown",
                        f"{entry['player']} pressed {entry['button_id']}: "
                        f"unrecognized ack {str(entry['ack'])[:160]!r}")
        elif outcome == "http_error":
            rec.violate("press-transport",
                        f"{entry['player']} pressed {entry['button_id']}: "
                        f"HTTP failure {str(entry['ack'])[:160]!r}")
    total = len(rec.presses)
    if total and outcomes["stale"] / total > 0.25:
        rec.violate("press-stale-rate",
                    f"{outcomes['stale']}/{total} presses answered "
                    f"'{STALE_ACK_MARKER}' — that is not racing, that is the "
                    f"renderer serving stale controls")
    if outcomes["replayed"]:
        # Counted and said out loud, never violated. A replay changes nothing
        # by construction, but a bucket nothing ever reports is a bucket that
        # hides a redelivery storm — the reason this is its own kind rather
        # than a silent pass.
        rec.warn("press-ack-replayed",
                 f"{outcomes['replayed']} presses re-delivered an event that "
                 f"was already answered; nothing was applied for them")
    if outcomes["pending"]:
        rec.warn("press-ack-pending",
                 f"{outcomes['pending']} presses were never re-fetched to "
                 f"read their ack")


def _verify_no_error_text(rec: Recorder, t0: int) -> None:
    """No error text ever reaches a player."""
    for post in rec.posts.values():
        stamp = max(post["create_at"], post["update_at"])
        if stamp <= t0:
            continue
        m = ERROR_TEXT.search(post["text"])
        if m:
            rec.violate("error-text",
                        f"post in {post['where']} contains {m.group(0)!r}: "
                        f"{post['text'][:200]!r}")


def _channel_timeline(rec: Recorder, bot_id: str, t0: int,
                      manual_pass: bool) -> list[dict]:
    """The channel timeline's round boundaries, in time order — and, in the
    same pass, the auto-pass announcement a manual-pass game must not
    contain."""
    boundaries: list[dict] = []
    for post in sorted(rec.posts.values(), key=lambda p: p["create_at"]):
        if post["where"] != "channel" or post["user_id"] != bot_id:
            continue
        if post["create_at"] <= t0:
            continue
        if ROUND_OVER_MARKER in post["text"]:
            entries = HIERARCHY_ENTRY_RE.findall(post["text"])
            hierarchy = {int(pos): (user, role.strip())
                         for pos, user, role in entries}
            boundaries.append({"at": post["create_at"],
                               "hierarchy": hierarchy,
                               "text": post["text"]})
        if manual_pass and AUTO_PASS_MARKER in post["text"]:
            rec.violate("manual-pass",
                        f"auto-pass announcement in a manual-pass game: "
                        f"{post['text'][:160]!r}")
    return boundaries


def _verify_completion(rec: Recorder, game_over_text: str | None,
                       names: list[str], rounds: int,
                       boundaries: list[dict]) -> None:
    """A real "Game over", with as many round-over announcements as the game
    had round transitions and a standings table that agrees with the run."""
    if game_over_text is None:
        rec.violate("completion", "no Game over announcement was observed")
    else:
        if len(boundaries) != rounds - 1:
            rec.violate("completion",
                        f"expected {rounds - 1} round-over announcements "
                        f"for a {rounds}-round game, saw {len(boundaries)}")
        _verify_standings(rec, game_over_text, names, rounds)


def _verify_hierarchies(rec: Recorder, info: dict, names: list[str],
                        boundaries: list[dict]) -> None:
    """Hierarchy shape at every boundary: every position named, and at five
    seats the variant's own role names."""
    n = len(names)
    for b in boundaries:
        h = b["hierarchy"]
        if sorted(h) != list(range(1, n + 1)):
            rec.violate("hierarchy",
                        f"round-over announcement did not name all {n} "
                        f"positions: {b['text'][:200]!r}")
            continue
        got_roles = tuple(h[pos][1] for pos in range(1, n + 1))
        if n == 5 and got_roles != info["roles5"]:
            rec.violate("roles",
                        f"5-seat hierarchy roles are {got_roles!r}, "
                        f"expected {info['roles5']!r}")


def _verify_wild_affordances(rec: Recorder, info: dict, variant: str,
                             where: str, first_buttons: list[dict]) -> None:
    """A variant without wilds never renders a wild-carrying play button."""
    for b in first_buttons:
        m = PLAY_BUTTON_RE.match(str(b["id"]))
        if m and not info["wilds"] and m.group(3) and int(m.group(3)) > 0:
            rec.violate("wild-affordance",
                        f"{variant} rendered a wild-carrying play button "
                        f"{b['id']} in {where}'s DM")


def _verify_variant_rendering(rec: Recorder, info: dict, variant: str,
                              t0: int) -> None:
    """Variant-specific rendering: wild affordances, and the revolution prompt
    a variant without a revolution must never show."""
    for pid, post in rec.posts.items():
        if post["create_at"] <= t0 or post["where"] == "channel":
            continue
        _verify_wild_affordances(rec, info, variant, post["where"],
                                 rec.first_buttons.get(pid) or [])
        if not info["has_revolution"]:
            if REVOLUTION_PROMPT_MARKER in rec.first_texts.get(pid, ""):
                rec.violate("revolution",
                            f"{variant} rendered a revolution prompt: "
                            f"{rec.first_texts[pid][:160]!r}")


def _verify_standings(rec: Recorder, game_over_text: str,
                      names: list[str], rounds: int) -> None:
    rows = STANDINGS_ROW_RE.findall(game_over_text)
    if len(rows) != len(names):
        rec.violate("standings",
                    f"standings table has {len(rows)} rows for "
                    f"{len(names)} players: {game_over_text[:400]!r}")
        return
    points = [int(r[1]) for r in rows]
    if points != sorted(points, reverse=True):
        rec.violate("standings", f"points are not descending: {points}")
    for r in rows:
        if int(r[2]) != rounds:
            rec.violate("standings",
                        f"player {r[3]} shows {r[2]} rounds played, "
                        f"expected {rounds}")
    m = GAME_OVER_RE.search(game_over_text)
    winner = m.group(1) if m else None
    if winner and rows and rows[0][3] != winner:
        rec.violate("standings",
                    f"headline winner {winner!r} is not standings row 1 "
                    f"({rows[0][3]!r})")


def _window_of(at: int, boundaries: list[dict]) -> int:
    """Which round window a DM timestamp belongs to, snapping posts within
    BOUNDARY_SLACK_MS *before* a boundary forward — same-commit deliveries can
    land either side of the announcement. Window 1 is round one."""
    window = 1
    for b in boundaries:
        if at >= b["at"] - BOUNDARY_SLACK_MS:
            window += 1
    return window


def _declaration_posts(rec: Recorder, bot_id: str,
                       t0: int) -> list[tuple[dict, re.Match[str]]]:
    """Every in-window channel post announcing a declaration, in time order,
    paired with the match that recognised it."""
    found: list[tuple[dict, re.Match[str]]] = []
    for post in sorted(rec.posts.values(), key=lambda p: p["create_at"]):
        if post["where"] != "channel" or post["user_id"] != bot_id:
            continue
        if post["create_at"] <= t0:
            continue
        m = DECLARATION_RE.search(post["text"])
        if m:
            found.append((post, m))
    return found


def _role_snapshots_after(rec: Recorder, at: int,
                          end: int | None) -> list[tuple[int, str]]:
    """The role-bearing board snapshots between a declaration and the end of
    its window. The board is one post updated in place, so the mid-deal roles
    come from these snapshots, not the post's final state."""
    return [(s, text) for s, text in rec.board_history
            if s > at and (end is None or s < end)
            and board_roles(text)]


def _check_greater_revolution(rec: Recorder, info: dict, post: dict,
                              declarer: str, at: int,
                              snapshots: list[tuple[int, str]],
                              require_revolution: str | None) -> None:
    """GD-024: the whole order reversed, with the declarer leading.

    `require_revolution` raises the bar for the evidence: a missing snapshot
    leaves the reversal UNVERIFIED, which is a warning for an ordinary run but
    a violation for a run whose whole purpose was to prove GD-024."""
    lm = GREATER_LEADER_RE.search(post["text"])
    if not lm or lm.group(1) != declarer:
        rec.violate("revolution-reversal",
                    f"a GREATER revolution must be led by its "
                    f"declarer ({declarer}); announcement says "
                    f"{lm.group(1) if lm else None!r}")
    if not snapshots:
        unverified = (f"no role-bearing board snapshot after the "
                      f"greater declaration at {at}; reversal "
                      f"unverified")
        if require_revolution == "greater":
            rec.violate("revolution-reversal",
                        f"{unverified} — and this run was required to "
                        f"PROVE a greater revolution, so the "
                        f"announcement text alone is not the proof")
        else:
            rec.warn("revolution-reversal", unverified)
    elif board_roles(snapshots[0][1]).get(declarer) != info["roles5"][0]:
        rec.violate("revolution-reversal",
                    f"after a GREATER revolution {declarer} must "
                    f"hold {info['roles5'][0]!r}; board shows "
                    f"{board_roles(snapshots[0][1]).get(declarer)!r}")


def _check_ordinary_revolution(rec: Recorder, names: list[str],
                               boundaries: list[dict], window: int,
                               snapshots: list[tuple[int, str]],
                               at: int) -> None:
    """GD-023 without GD-024: taxation cancelled for the deal, roles
    untouched."""
    expected = None
    if window >= 2 and window - 2 < len(boundaries):
        hier = boundaries[window - 2]["hierarchy"]
        if sorted(hier) == list(range(1, len(names) + 1)):
            expected = {hier[pos][0]: hier[pos][1]
                        for pos in hier}
    if snapshots and expected:
        shown = board_roles(snapshots[0][1])
        changed = {u for u, r in expected.items()
                   if u in shown and shown[u] != r}
        if changed:
            rec.violate("revolution-roles-changed",
                        f"an ordinary revolution changes no roles, "
                        f"but the board moved {sorted(changed)} "
                        f"after the declaration")
    else:
        # Said out loud, like the greater branch above: with no
        # snapshot or no boundary hierarchy to compare against there is
        # nothing to check, and a comparison that never ran reads in
        # the output exactly like one that ran and passed.
        rec.warn("revolution-roles",
                 f"no {'board snapshot' if not snapshots else 'boundary hierarchy'} "
                 f"after the ordinary declaration at {at}; roles "
                 f"left unverified")


def _check_declaration(rec: Recorder, info: dict, names: list[str],
                       boundaries: list[dict], post: dict, m: re.Match[str],
                       require_revolution: str | None) -> None:
    """Record one declaration, then check what it must and must not have
    done."""
    at = post["create_at"]
    declarer = m.group(1)
    kind = "greater" if m.group(2) else "ordinary"
    window = _window_of(at, boundaries)
    rec.declarations.append({"at": at, "declarer": declarer,
                             "kind": kind, "window": window})
    if not info["has_revolution"]:
        rec.violate("revolution",
                    f"a revolution was declared in a variant without "
                    f"one: {post['text'][:160]!r}")
        return
    if window == 1:
        rec.violate("revolution-window",
                    f"a declaration during round one, which never opens "
                    f"a window (D-013): {post['text'][:160]!r}")
    end = (boundaries[window - 1]["at"]
           if window - 1 < len(boundaries) else None)
    snapshots = _role_snapshots_after(rec, at, end)
    if kind == "greater":
        _check_greater_revolution(rec, info, post, declarer, at, snapshots,
                                  require_revolution)
    else:
        _check_ordinary_revolution(rec, names, boundaries, window, snapshots,
                                   at)


def _verify_revolutions(rec: Recorder, info: dict, names: list[str],
                        boundaries: list[dict], t0: int, bot_id: str,
                        require_revolution: str | None = None) -> None:
    """GD-023/GD-024: what a declaration must and must not have done.

    Ordinary: taxation cancelled for the deal, roles untouched. Greater:
    taxation cancelled AND the whole order reversed, declarer leading. The
    board is one post updated in place, so the mid-deal roles come from
    `board_history` snapshots, not the post's final state.

    `require_revolution` is the run's own claim about itself, and it raises the
    bar for the evidence: a missing snapshot leaves the reversal UNVERIFIED,
    which is a warning for an ordinary run but a violation for a run whose
    whole purpose was to prove GD-024. Warnings never reach the exit code, so
    without this a `--require-revolution greater` run could exit 0 having
    checked nothing but the bot's own announcement text."""
    for post, m in _declaration_posts(rec, bot_id, t0):
        _check_declaration(rec, info, names, boundaries, post, m,
                           require_revolution)


def _taxation_pairs(n: int) -> list[tuple[int, int]]:
    """The exchanging depths and their card counts, depths 0-based from the
    top. A table too small to hold a depth simply has no pair there."""
    pairs = []
    for depth, cards in ((0, 2), (1, 1)):
        if depth >= n - 1 - depth:
            break
        pairs.append((depth, cards))
    return pairs


def _taxation_events(rec: Recorder, boundaries: list[dict],
                     t0: int) -> list[dict]:
    """Every taxation DM event the run delivered: notice or picker, stamped
    with the round window it landed in."""
    events = []
    for pid, post in rec.posts.items():
        if post["where"] == "channel" or post["create_at"] <= t0:
            continue
        first = rec.first_texts.get(pid, "")
        if TAX_NOTICE_MARKER in first or TAX_PICKER_MARKER in first:
            kind = "picker" if TAX_PICKER_MARKER in first else "notice"
            events.append({"player": post["where"], "pid": pid,
                           "window": _window_of(post["create_at"], boundaries),
                           "kind": kind, "text": first,
                           "buttons": rec.first_buttons.get(pid) or []})
    return events


def _check_round_one_taxation(rec: Recorder, events: list[dict]) -> None:
    """Round one is taxation-free (D-013)."""
    for ev in events:
        if ev["window"] == 1:
            rec.violate("round-one-taxation",
                        f"{ev['player']} received a taxation {ev['kind']} "
                        f"during round one: {ev['text'][:160]!r}")


def _check_unrequested_pickers(rec: Recorder, events: list[dict]) -> None:
    """No picker at all in a game that never opted in."""
    for ev in events:
        if ev["kind"] == "picker":
            rec.violate("taxation-choice",
                        f"{ev['player']} was prompted to choose taxation "
                        f"cards in a game without taxation-choice")


def _check_cancelled_exchange(rec: Recorder, window: int,
                              window_events: list[dict],
                              declared: list[dict]) -> None:
    """GD-023: a declaration cancels the WHOLE deal's exchange, so any
    taxation event in this window is a defect."""
    for ev in window_events:
        rec.violate("revolution-cancelled-taxation",
                    f"window {window}: {ev['player']} got a "
                    f"taxation {ev['kind']} after "
                    f"{declared[0]['declarer']}'s declaration: "
                    f"{ev['text'][:160]!r}")


def _check_neutral_seats(rec: Recorder, h: dict, by_pos: dict[int, str],
                         neutral_positions: set[int],
                         window_events: list[dict]) -> None:
    """The neutral middle role exchanges NOTHING and is never prompted to
    choose (GD-021 / PR-009a)."""
    for pos in neutral_positions:
        player = by_pos[pos]
        for ev in window_events:
            if ev["player"] == player:
                rec.violate("neutral-seat",
                            f"neutral seat {player} (position {pos + 1}, "
                            f"{h[pos + 1][1]}) got a taxation "
                            f"{ev['kind']}: {ev['text'][:160]!r}")


def _check_seat_exchange(rec: Recorder, variant: str, window: int, pos: int,
                         cards: int, player: str,
                         window_events: list[dict]) -> None:
    """One paired seat's notice: it exchanged exactly `cards` each way."""
    notices = [ev for ev in window_events
               if ev["player"] == player and ev["kind"] == "notice"]
    if not notices:
        rec.violate("taxation-pairing",
                    f"window {window}: {player} (position "
                    f"{pos + 1}) has no taxation notice; "
                    f"expected an exchange of {cards}")
        return
    sent_m = TAX_SENT_RE.search(notices[0]["text"])
    got_m = TAX_GOT_RE.search(notices[0]["text"])
    sent = parse_cards(sent_m.group(1), variant) if sent_m else []
    got = parse_cards(got_m.group(1), variant) if got_m else []
    if len(sent) != cards or len(got) != cards:
        rec.violate("taxation-pairing",
                    f"window {window}: {player} (position "
                    f"{pos + 1}) sent {len(sent)} and received "
                    f"{len(got)}, expected {cards} each way: "
                    f"{notices[0]['text'][:160]!r}")


def _check_pairing(rec: Recorder, variant: str, window: int, n: int,
                   by_pos: dict[int, str], pairs: list[tuple[int, int]],
                   window_events: list[dict]) -> None:
    """The paired seats exchange exactly (2,1,1,2) cards, reciprocally."""
    for depth, cards in pairs:
        for pos in (depth, n - 1 - depth):
            _check_seat_exchange(rec, variant, window, pos, cards,
                                 by_pos[pos], window_events)


def _check_picker_audience(rec: Recorder, window: int, by_pos: dict[int, str],
                           pairs: list[tuple[int, int]],
                           window_events: list[dict]) -> None:
    """Pickers may only reach the top `len(pairs)` positions."""
    choosers = {by_pos[d] for d, _ in pairs}
    for ev in window_events:
        if ev["kind"] == "picker" and ev["player"] not in choosers:
            rec.violate("taxation-picker-audience",
                        f"window {window}: {ev['player']} received a "
                        f"picker but is not a choosing seat")


def _check_window_exchange(rec: Recorder, variant: str, n: int, window: int,
                           boundary: dict, pairs: list[tuple[int, int]],
                           neutral_positions: set[int],
                           events: list[dict]) -> None:
    """Per boundary: who exchanged what."""
    h = boundary["hierarchy"]
    if sorted(h) != list(range(1, n + 1)):
        return  # already reported by the hierarchy check
    by_pos = {pos - 1: h[pos][0] for pos in h}   # 0-based position -> user
    window_events = [ev for ev in events if ev["window"] == window]
    # A declared window is checked the other way round: GD-023 cancels the
    # whole deal's exchange, so every taxation event in it is a violation
    # and the pairing/neutral checks below have nothing left to pair.
    declared = [d for d in rec.declarations if d["window"] == window]
    if declared:
        _check_cancelled_exchange(rec, window, window_events, declared)
        return
    _check_neutral_seats(rec, h, by_pos, neutral_positions, window_events)
    _check_pairing(rec, variant, window, n, by_pos, pairs, window_events)
    _check_picker_audience(rec, window, by_pos, pairs, window_events)


def _offered_ranks(buttons: list[dict]) -> list[int]:
    """The ranks a taxation picker's buttons offer, in render order."""
    offered = []
    for b in buttons:
        m = TAX_BUTTON_RE.match(str(b["id"]))
        if m:
            offered.append(int(m.group(1)))
    return offered


def _check_picker_order(rec: Recorder, info: dict, variant: str,
                        events: list[dict]) -> None:
    """Picker ordering: weakest ranks first, per the VARIANT's direction."""
    for ev in events:
        if ev["kind"] != "picker":
            continue
        hand = parse_hand(ev["text"], variant)
        if hand is None:
            rec.warn("taxation-picker", f"picker without a parseable hand: "
                                        f"{ev['text'][:160]!r}")
            continue
        offered = _offered_ranks(ev["buttons"])
        distinct = sorted(set(hand), reverse=info["low_is_strong"])
        expected = distinct[:5]
        if offered != expected:
            rec.violate("taxation-picker-order",
                        f"{variant} picker offered ranks {offered}, expected "
                        f"weakest-first {expected} from hand {sorted(hand)}")


def _verify_taxation(rec: Recorder, info: dict, variant: str,
                     names: list[str], boundaries: list[dict], t0: int,
                     taxation_choice: bool) -> None:
    """Taxation: the pairing, the silent middle seat, round-one silence, and
    the picker's audience and ordering."""
    n = len(names)
    pairs = _taxation_pairs(n)
    paired_positions = {d for d, _ in pairs} | {n - 1 - d for d, _ in pairs}
    neutral_positions = set(range(n)) - paired_positions
    events = _taxation_events(rec, boundaries, t0)
    _check_round_one_taxation(rec, events)
    if not taxation_choice:
        _check_unrequested_pickers(rec, events)
    for idx, b in enumerate(boundaries):
        _check_window_exchange(rec, variant, n, idx + 2, b, pairs,
                               neutral_positions, events)
    _check_picker_order(rec, info, variant, events)


def _render_kind(first: str) -> str:
    """What a hand-bearing DM is: a taxation notice, a turn prompt, or a plain
    hand render."""
    if TAX_NOTICE_MARKER in first:
        return "notice"
    if "Your turn" in first:
        return "prompt"
    return "hand"


def _hand_renders(rec: Recorder, variant: str, names: list[str],
                  t0: int) -> dict[str, list[tuple[int, str, list[int]]]]:
    """Per player: time-ordered hand renders, excluding the taxation picker
    (whose "hand" is the hand minus committed picks — reading it as a
    snapshot manufactures phantom shrink-then-grow transitions)."""
    renders: dict[str, list[tuple[int, str, list[int]]]] = {u: [] for u in names}
    for pid, post in rec.posts.items():
        if post["where"] not in renders or post["create_at"] <= t0:
            continue
        first = rec.first_texts.get(pid, "")
        if TAX_PICKER_MARKER in first:
            continue
        hand = parse_hand(first, variant)
        if hand is None:
            continue
        renders[post["where"]].append((post["create_at"],
                                       _render_kind(first), hand))
    for user in renders:
        renders[user].sort()
    return renders


def _in_boundary_blackout(at: int, end: int | None) -> bool:
    """Whether an instant sits in the 20s before a round boundary, where a
    same-commit new-round prompt can bleed into the window being read."""
    return end is not None and at >= end - 20_000


def _window_bounds(w: int, boundaries: list[dict],
                   t0: int) -> tuple[int, int | None]:
    """One round window's open and close instants. Window 1 opens at `t0`, and
    the last window has no close."""
    start = t0 if w == 1 else boundaries[w - 2]["at"]
    end = boundaries[w - 1]["at"] if w - 1 < len(boundaries) else None
    return start, end


def _first_round_snapshot(entries: list[tuple[int, str, list[int]]],
                          end: int | None) -> list[int] | None:
    """Round one's dealt hand: the player's FIRST render, in a window strict
    enough that a same-commit new-round prompt cannot bleed in."""
    if not entries:
        return None
    at, _kind, hand = entries[0]
    return None if _in_boundary_blackout(at, end) else hand


def _later_round_snapshot(entries: list[tuple[int, str, list[int]]],
                          start: int, end: int | None) -> list[int] | None:
    """A later round's dealt hand. In a taxation window the notice IS the
    post-exchange hand; for seats that exchanged nothing a turn prompt is
    equally authoritative once safely past the boundary."""
    for at, kind, hand in entries:
        if at < start - BOUNDARY_SLACK_MS:
            continue
        if _in_boundary_blackout(at, end):
            return None
        if kind == "notice" or at > start + 2_000:
            return hand
    return None


def _window_snapshots(renders: dict[str, list[tuple[int, str, list[int]]]],
                      names: list[str], w: int, start: int,
                      end: int | None) -> dict[str, list[int]]:
    """Each player's dealt hand for one window, for every player one was
    found for."""
    snapshots: dict[str, list[int]] = {}
    for user in names:
        hand = (_first_round_snapshot(renders[user], end) if w == 1
                else _later_round_snapshot(renders[user], start, end))
        if hand is not None:
            snapshots[user] = hand
    return snapshots


def _check_conservation(rec: Recorder, w: int, names: list[str],
                        snapshots: dict[str, list[int]], deck: int) -> None:
    """Deck conservation at one deal: the summed dealt hands are the whole
    deck."""
    if len(snapshots) == len(names):
        total = sum(len(hand) for hand in snapshots.values())
        if total != deck:
            detail = {u: len(h) for u, h in snapshots.items()}
            rec.violate("deck-conservation",
                        f"round {w}: dealt hands sum to {total}, deck is "
                        f"{deck}: {detail}")
    else:
        missing = set(names) - set(snapshots)
        rec.warn("deck-conservation",
                 f"round {w}: no dealt-hand snapshot for {sorted(missing)}; "
                 f"conservation unchecked this round")


def _check_no_growth(rec: Recorder, w: int, names: list[str],
                     renders: dict[str, list[tuple[int, str, list[int]]]],
                     start: int, end: int | None, t0: int) -> None:
    """No hand may grow inside the window."""
    lo = start + 2_000 if w > 1 else t0
    for user in names:
        prev: tuple[int, list[int]] | None = None
        for at, _kind, hand in renders[user]:
            if at < lo or _in_boundary_blackout(at, end):
                continue
            if prev is not None and len(hand) > len(prev[1]):
                rec.violate("hand-growth",
                            f"round {w}: {user}'s hand grew from "
                            f"{len(prev[1])} to {len(hand)} cards "
                            f"mid-round ({prev[1]} -> {hand})")
            prev = (at, hand)


def _verify_hands(rec: Recorder, info: dict, variant: str, names: list[str],
                  boundaries: list[dict], t0: int) -> None:
    """Deck conservation at each deal, and no hand ever grows mid-round.

    Round one: every player's FIRST rendered hand is their dealt hand — a
    player only sheds cards by playing, and their first prompt precedes their
    first play by construction. Later rounds: the four exchanging seats'
    post-exchange hands ride their taxation notices; the rest are read from
    their first turn prompt safely inside the window.
    """
    renders = _hand_renders(rec, variant, names, t0)
    windows = len(boundaries) + 1
    for w in range(1, windows + 1):
        start, end = _window_bounds(w, boundaries, t0)
        snapshots = _window_snapshots(renders, names, w, start, end)
        _check_conservation(rec, w, names, snapshots, info["deck_size"])
        _check_no_growth(rec, w, names, renders, start, end, t0)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

#: The create ack carries a per-run minted game code as an optional suffix
#: (absent when minting fell back to NULL), so it is the one ack checked by
#: prefix + shape rather than as a literal.
CREATE_ACK_PREFIX = "Game opened in this channel. Others can now join."
GAME_CODE_SUFFIX_RE = re.compile(r"^ Game code: ([a-z]{2,3}\d{3})\.$")


class Table(NamedTuple):
    """Where a run's requests go: the server, the admin token that signs the
    read-only polling, and the team / channel / bot the game lives in.

    A NamedTuple and not a dataclass, deliberately. The pure-lane tests load
    this file by PATH (`spec_from_file_location` + `exec_module`) without
    registering it in `sys.modules`, and `@dataclass` under
    `from __future__ import annotations` resolves its field annotations
    through `sys.modules[cls.__module__]` — which is absent on that path, so
    a dataclass here fails every one of those tests at import.
    """

    base: str
    admin: str
    team: dict
    channel: dict
    bot: dict


def _build_parser() -> argparse.ArgumentParser:
    """Every flag the harness takes."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--players", type=int, default=4)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--variant", default="great-dalmuti",
                    choices=tuple(VARIANT_INFO))
    ap.add_argument("--team", default="nota404")
    ap.add_argument("--channel", default="test")
    ap.add_argument("--password", default=DEFAULT_PASSWORD)
    ap.add_argument("--user-prefix", default=USERNAME_PREFIX,
                    help="demo-account username prefix. CONCURRENT runs must "
                         "each use their own: shared players share one bot-DM "
                         "stream, and parallel harnesses press each other's "
                         "buttons")
    ap.add_argument("--await-player", default=None, metavar="USERNAME",
                    help="after the bots join, WAIT until this Mattermost "
                         "username has joined the lobby too, then start.")
    ap.add_argument("--idle", type=float, default=IDLE_LIMIT_SECONDS,
                    help="seconds with no new prompt before calling the table "
                         "idle. Raise well above thinking time with "
                         "--await-player.")
    ap.add_argument("--poll", type=float, default=POLL_SECONDS,
                    help="sleep between quiet polling sweeps; an active sweep "
                         "never sleeps")
    ap.add_argument("--taxation-choice", action="store_true",
                    help="open the game with the high roles choosing which "
                         "cards they send down (GD-018)")
    ap.add_argument("--declare-revolution", action="store_true",
                    help="press DECLARE on a revolution prompt instead of "
                         "the smoke default of declining (GD-023/GD-024)")
    ap.add_argument("--require-revolution", choices=("any", "greater"),
                    default=None,
                    help="exit 6 when the game completes without the "
                         "required declaration, so an outer loop re-rolls "
                         "the deal")
    ap.add_argument("--manual-pass", action="store_true",
                    help="disable the auto-pass cascade: every pass must be "
                         "a real click (D-022)")
    ap.add_argument("--resume", action="store_true",
                    help="drive the game already live in the channel: skip "
                         "the lobby, do NOT mark the pending prompt seen")
    ap.add_argument("--json-out", default=None, metavar="PATH",
                    help="write a machine-readable run summary here")
    return ap


def _usage_error(args: argparse.Namespace) -> int | None:
    """The flag and environment combinations that cannot play a real game.
    Each is said out loud on stderr and answered with EXIT_ENV."""
    info = VARIANT_INFO[args.variant]
    if not (info["min_players"] <= args.players <= info["max_players"]):
        print(f"{args.variant} seats {info['min_players']}–"
              f"{info['max_players']} players; --players {args.players} "
              f"would silently play a different table", file=sys.stderr)
        return EXIT_ENV
    if ((args.declare_revolution or args.require_revolution)
            and not VARIANT_INFO[args.variant]["has_revolution"]):
        print(f"{args.variant} has no revolution (D-008); a revolution flag "
              f"here would silently test nothing", file=sys.stderr)
        return EXIT_ENV
    for var in ("MATTERMOST_URL", "MATTERMOST_BOT_TOKEN"):
        if not os.environ.get(var):
            print(f"{var} is unset. Try:\n"
                  '  eval "$(railway variables --kv | sed \'s/^/export /\')"',
                  file=sys.stderr)
            return EXIT_ENV
    return None


def _resolve_table(base: str, admin: str,
                   args: argparse.Namespace) -> Table:
    """The team, channel and bot this run plays in, with the bot seated in the
    channel and the run's banner printed."""
    team = cast(dict, call(base, admin, "GET", f"/teams/name/{args.team}"))
    channel = cast(dict, call(
        base, admin, "GET",
        f"/teams/{team['id']}/channels/name/{args.channel}"))
    bot = cast(dict, call(base, admin, "GET", "/users/me"))
    add_to(base, admin, team["id"], channel["id"], bot["id"])
    print(f"team={team['name']}  channel=#{channel['name']} "
          f"({channel['id']})")
    print(f"config: variant={args.variant} players={args.players} "
          f"rounds={args.rounds}"
          + (" taxation-choice" if args.taxation_choice else "")
          + (" manual-pass" if args.manual_pass else ""))
    print(f"watch: {base}/{team['name']}/channels/{channel['name']}\n")
    return Table(base=base, admin=admin, team=team, channel=channel, bot=bot)


def _provision_players(table: Table,
                       args: argparse.Namespace) -> list[dict]:
    """One logged-in session and one bot DM per demo seat."""
    players = []
    for i in range(1, args.players + 1):
        user = ensure_user(table.base, table.admin, i, args.password,
                           args.user_prefix)
        add_to(table.base, table.admin, table.team["id"],
               table.channel["id"], user["id"])
        body, headers = cast(tuple[dict, dict], call(
            table.base, "", "POST", "/users/login",
            {"login_id": user["username"], "password": args.password},
            want_headers=True))
        token = headers.get("Token") or headers.get("token")
        dm = cast(dict, call(table.base, table.admin, "POST",
                             "/channels/direct",
                             [table.bot["id"], body["id"]]))
        players.append({"username": user["username"], "user_id": body["id"],
                        "token": token, "team_id": table.team["id"],
                        "dm": dm["id"], "seen": set()})
        print(f"  player {i}: {user['username']}  dm={dm['id']}")
    return players


def _slash(table: Table, player: dict, text: str) -> str:
    """Issue a slash command as this player, and echo its ack."""
    out = call(table.base, player["token"], "POST", "/commands/execute",
               {"channel_id": table.channel["id"], "command": text})
    reply = str(out.get("text", ""))
    print(f"  {player['username']}: {text}  -> {reply[:80]!r}")
    return reply


def _expect(reply: str, expected: str, what: str) -> bool:
    """Whether a slash ack said exactly what the lobby step requires."""
    # Slash acks may carry the accepted/refused marker; the words after it
    # are the contract this checks.
    stripped = reply.strip().removeprefix(ACCEPTED_MARKER)
    if stripped != expected:
        print(f"\nLOBBY FAILURE: {what} answered {reply[:200]!r}, "
              f"expected {expected!r}", file=sys.stderr)
        return False
    return True


def _expect_create(reply: str, what: str) -> bool:
    """Whether the create ack is this run's own: the fixed prefix, plus at most
    a well-shaped game-code suffix."""
    stripped = reply.strip().removeprefix(ACCEPTED_MARKER)
    if not stripped.startswith(CREATE_ACK_PREFIX):
        print(f"\nLOBBY FAILURE: {what} answered {reply[:200]!r}, "
              f"expected prefix {CREATE_ACK_PREFIX!r}", file=sys.stderr)
        return False
    suffix = stripped[len(CREATE_ACK_PREFIX):]
    if suffix:
        code = GAME_CODE_SUFFIX_RE.match(suffix)
        if not code:
            print(f"\nLOBBY FAILURE: {what} carried an unrecognized "
                  f"suffix {suffix[:100]!r} after the create ack",
                  file=sys.stderr)
            return False
        print(f"  game code: {code.group(1)}")
    return True


def _seat_human(table: Table, players: list[dict], username: str) -> None:
    """Register the awaited human as a SEAT the verifier counts: without
    this entry a standings table with their row reads as a violation
    against the demo players alone, and their taxation notice is
    invisible. Their bot-DM is polled read-only (the admin token can read
    any channel the bot is in); `human` keeps the press loop off their
    prompts — the human presses their own buttons."""
    human = cast(dict, call(table.base, table.admin, "GET",
                            f"/users/username/{username}"))
    human_dm = cast(dict, call(table.base, table.admin, "POST",
                               "/channels/direct",
                               [table.bot["id"], human["id"]]))
    players.append({"username": human["username"],
                    "user_id": human["id"], "token": None,
                    "dm": human_dm["id"], "seen": set(),
                    "human": True})


def _mark_existing_seen(table: Table, players: list[dict]) -> None:
    """Prompts already sitting in a DM from an earlier run must not be
    replayed; mark everything currently there as seen before the start."""
    for p in players:
        existing = call(table.base, table.admin, "GET",
                        f"/channels/{p['dm']}/posts?per_page=200")
        p["seen"].update(existing.get("order", []))


def _human_joined(recent: dict, username: str, since_ms: int) -> bool:
    """Whether a channel post fresher than `since_ms` names the awaited
    player — their own join ack. Bounded, so the lobby's own history cannot
    answer for them."""
    return any(
        username in str(
            recent["posts"][pid].get("message", ""))
        and max(int(recent["posts"][pid].get("create_at", 0)),
                int(recent["posts"][pid].get("update_at", 0)))
        > since_ms
        for pid in recent.get("order", []))


def _await_human(table: Table, args: argparse.Namespace) -> bool:
    """Hold the lobby open until the named human joins. False when they never
    did: the lobby is left OPEN rather than started without them."""
    print(f"\n  waiting for @{args.await_player} to run "
          f"`/dalmuti join` in #{table.channel['name']} ...")
    lobby_opened_ms = int(time.time() * 1000)
    deadline = time.time() + 4 * 3600
    while time.time() < deadline:
        recent = cast(dict, call(
            table.base, table.admin, "GET",
            f"/channels/{table.channel['id']}/posts?per_page=5"))
        if _human_joined(recent, args.await_player, lobby_opened_ms):
            print(f"  @{args.await_player} is seated.")
            return True
        time.sleep(3)
    print(f"  @{args.await_player} never joined. Leaving the "
          f"lobby OPEN and exiting rather than starting without "
          f"them.")
    return False


def _open_lobby(table: Table, args: argparse.Namespace,
                players: list[dict]) -> bool:
    """Cancel whatever holds the channel, create this run's game, seat every
    bot, wait for any awaited human, and start. False when the lobby
    refused."""
    print("\n--- lobby ---")
    # A stale game left by an aborted run holds the channel's one game
    # slot FOREVER, and worse: a stale LOBBY silently absorbs the join
    # commands below and `start` starts the OLD game with the OLD seats.
    # Cancel unconditionally; any answer is fine (there may be no game),
    # what matters is that `create` below is verified to have succeeded.
    _slash(table, players[0], "/dalmuti cancel")
    create_cmd = f"/dalmuti create {args.variant} {args.rounds}"
    if args.taxation_choice:
        create_cmd += " taxation-choice"
    if args.manual_pass:
        create_cmd += " manual-pass"
    reply = _slash(table, players[0], create_cmd)
    if not _expect_create(reply, "create"):
        # One more cancel-and-retry: the first cancel may have raced a
        # scheduler commit. After that, fail — driving a stale lobby is
        # the worst outcome because it looks like a fresh game.
        _slash(table, players[0], "/dalmuti cancel")
        reply = _slash(table, players[0], create_cmd)
        if not _expect_create(reply, "create (after re-cancel)"):
            return False
    for p in players[1:]:
        if not _expect(_slash(table, p, "/dalmuti join"),
                       "You've taken a seat.", f"join by {p['username']}"):
            return False
    if args.await_player:
        if not _await_human(table, args):
            return False
        _seat_human(table, players, args.await_player)
    return _expect(_slash(table, players[0], "/dalmuti start"),
                   "The game has started.", "start")


def _probe_declare_revolution(table: Table, player: dict, variant: str,
                              rec: Recorder) -> None:
    """PR: the declaration verb must be refused in a variant whose rules have
    no revolution. Typed, because no button for it may ever render here (also
    asserted)."""
    probe = _slash(table, player, "/dalmuti declare_revolution")
    if probe.strip().removeprefix(ACCEPTED_MARKER) == (
            "Revolution called — taxation is cancelled "
            "for this deal."):
        rec.violate("revolution", f"{variant} accepted declare_revolution")


def _seat_and_start(table: Table, args: argparse.Namespace,
                    players: list[dict], info: dict, rec: Recorder,
                    run_t0: int) -> int | None:
    """Seat the table and get a deal running. The returned instant is where
    the verification window opens; None means the lobby refused."""
    if args.resume:
        print("\n--- resuming the live game ---")
        if args.await_player:
            # Already seated in the game being resumed — no waiting, but the
            # seat must still be registered for the verifier and the DM poll.
            _seat_human(table, players, args.await_player)
        # A resume presses only prompts DELIVERED after it starts. The DM
        # stream is shared across every game these accounts ever played, so
        # a pre-existing button post may be a dead game's leftover; pressing
        # one gets a correct refusal that the verifier would then read as a
        # rendered-control defect. The cost accepted here: a bot holding a
        # LIVE undelivered-to-us prompt at resume time is treated as history
        # too, and that table waits until a fresh prompt or the stall
        # auto-pass moves it — loud (idle exit) rather than verdict-corrupting.
        _mark_existing_seen(table, players)
        # Nothing was cancelled and nothing started, so there is no later
        # instant to key on: the run's own timestamp is the only bound there
        # is, and a resumed game's earlier posts are legitimately its own.
        return run_t0

    _mark_existing_seen(table, players)
    if not _open_lobby(table, args, players):
        return None
    # THE verification window opens here, not at `run_t0`. `run_t0` is
    # stamped before the cancel/create/join above, and the game this run
    # cancels can still deliver in those seconds: live run R3 had an
    # orphaned game's scheduler tick land a 4-card endgame hand in a
    # player's DM moments before the cancel, which the verifier then read
    # as that player's round-1 dealt hand — 68 cards against an 80-card
    # deck, plus a 4-to-16 "hand growth", both against a clean game.
    #
    # After the ACK specifically, and safe there: the server flushes the
    # ack to this client BEFORE delivering any view (app.py's
    # ack-then-deliver, req~q.performance~1), so this deal's own DMs are
    # created strictly after this instant and stay inside the window.
    play_t0 = int(time.time() * 1000)
    if not info["has_revolution"]:
        _probe_declare_revolution(table, players[0], args.variant, rec)
    return play_t0


def _record_posts(rec: Recorder, posts: dict, where: str) -> None:
    """Every post on a fetched page, into the recorder."""
    for pid in posts.get("order", []):
        rec.record(posts["posts"][pid], where)


def _sweep_dm(table: Table, player: dict, rec: Recorder) -> dict:
    """One seat's bot DM: fetch the recent page, record it, and settle every
    press whose post has been rewritten since the click."""
    posts = cast(dict, call(
        table.base, table.admin, "GET",
        f"/channels/{player['dm']}/posts?per_page=30"))
    _record_posts(rec, posts, player["username"])
    settle_acks(rec)
    return posts


def _actionable_post(posts: dict, seen: set) -> dict | None:
    """Only the NEWEST unseen prompt is actionable — superseded prompts are
    marked seen without pressing, so a denial in the logs means a real defect
    rather than this harness talking to itself."""
    actionable = None
    for pid in reversed(posts.get("order", [])):
        if pid in seen:
            continue
        seen.add(pid)
        post = posts["posts"][pid]
        if buttons_of(post):
            actionable = post
    return actionable


def _play_sweep(table: Table, args: argparse.Namespace, players: list[dict],
                rec: Recorder, presses: int) -> int:
    """One polling pass over every seat: record, settle, press. Returns the
    running press total, so an unchanged total means the sweep was quiet."""
    for p in players:
        posts = _sweep_dm(table, p, rec)
        if p.get("human"):
            continue  # recorded for the verifier; never pressed for
        actionable = _actionable_post(posts, p["seen"])
        if actionable is None:
            continue
        button = choose(buttons_of(actionable),
                        declare=args.declare_revolution)
        if button is None:
            continue
        presses += 1
        status = press(table.base, p, actionable, button, rec)
        print(f"  [{presses:4d}] {p['username']:16s} "
              f"{str(button['name'])[:30]:30s} -> {status}")
    return presses


def _find_game_over(recent: dict, bot_id: str, since_ms: int) -> str | None:
    """This run's own "Game over", or None.

    The detector reads the same window as the verifier: a "Game over" left in
    the channel by the game this run cancelled is not this run's, and bounding
    it at `run_t0` could have accepted one.
    """
    for pid in recent.get("order", []):
        post = recent["posts"][pid]
        if str(post.get("user_id")) != str(bot_id):
            continue
        if max(int(post.get("create_at", 0)),
               int(post.get("update_at", 0))) <= since_ms:
            continue
        text = str(post.get("message", ""))
        if "Game over" in text or "Final standings" in text:
            return text
    return None


def _drive_game(table: Table, args: argparse.Namespace, players: list[dict],
                rec: Recorder, play_t0: int) -> tuple[int, int, str | None]:
    """Press until the game ends, the table goes idle, or the press cap trips.
    Returns the exit outcome, the presses spent, and the game-over text."""
    print("\n--- play ---")
    press_cap = max(MAX_PRESSES, 700 * args.rounds)
    presses = 0
    idle_since = time.monotonic()
    game_over_text: str | None = None
    while presses < press_cap:
        swept = _play_sweep(table, args, players, rec, presses)
        acted = swept > presses
        presses = swept
        if acted:
            idle_since = time.monotonic()
        elif time.monotonic() - idle_since > args.idle:
            print(f"\nno new prompt for {args.idle:.0f}s — stopping")
            return EXIT_IDLE, presses, game_over_text
        recent = cast(dict, call(
            table.base, table.admin, "GET",
            f"/channels/{table.channel['id']}/posts?per_page=10"))
        _record_posts(rec, recent, "channel")
        game_over_text = _find_game_over(recent, table.bot["id"], play_t0)
        if game_over_text is not None:
            print(f"\nGAME OVER:\n{game_over_text[:600]}")
            return EXIT_OK, presses, game_over_text
        if not acted:
            time.sleep(args.poll)
    print(f"\nhit the {press_cap}-press cap without a game over")
    return EXIT_PRESS_CAP, presses, game_over_text


def _paginate(table: Table, path: str, pages: int, rec: Recorder, where: str,
              run_t0: int) -> None:
    """Page back through one channel's history until it reaches before the run
    began, recording everything on the way."""
    for page in range(pages):
        posts = cast(dict, call(table.base, table.admin, "GET",
                                f"{path}?per_page=200&page={page}"))
        order = posts.get("order", [])
        _record_posts(rec, posts, where)
        if not order or min(int(posts["posts"][pid].get("create_at", 0))
                            for pid in order) < run_t0:
            break


def _final_fetch(table: Table, players: list[dict], rec: Recorder,
                 run_t0: int) -> None:
    """Final full fetch: catch posts that arrived after the last sweep and
    resolve every pending ack from each post's terminal state.

    Paginates back to `run_t0`, not `play_t0`: fetching a little extra history
    costs one page and nothing else, because `verify_run`'s `t0` is what
    actually decides which posts belong to this run.
    """
    print("\n--- verify ---")
    for p in players:
        _paginate(table, f"/channels/{p['dm']}/posts", 5, rec,
                  p["username"], run_t0)
    _paginate(table, f"/channels/{table.channel['id']}/posts", 3, rec,
              "channel", run_t0)
    settle_acks(rec)


def _write_summary(args: argparse.Namespace, rec: Recorder, presses: int,
                   ok_presses: int, stale: int,
                   game_over_text: str | None) -> None:
    """The machine-readable run summary behind --json-out."""
    summary = {
        "config": {"variant": args.variant, "players": args.players,
                   "rounds": args.rounds,
                   "taxation_choice": args.taxation_choice,
                   "manual_pass": args.manual_pass,
                   "declare_revolution": args.declare_revolution,
                   "require_revolution": args.require_revolution,
                   "channel": args.channel},
        "outcome": {"game_over": game_over_text is not None,
                    "presses": presses, "accepted": ok_presses,
                    "stale": stale},
        "violations": rec.violations,
        "warnings": rec.warnings,
        "declarations": rec.declarations,
        "game_over_text": game_over_text,
    }
    with open(args.json_out, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    print(f"summary written to {args.json_out}")


def _report_outcome(table: Table, args: argparse.Namespace, rec: Recorder,
                    presses: int, outcome: int,
                    game_over_text: str | None) -> int:
    """The run's last word: the tallies, the optional JSON, every violation,
    and the exit code that stands behind them."""
    ok_presses = sum(1 for e in rec.presses.values() if e["outcome"] == "ok")
    stale = sum(1 for e in rec.presses.values() if e["outcome"] == "stale")
    print(f"\npresses={presses} accepted={ok_presses} stale={stale} "
          f"violations={len(rec.violations)} warnings={len(rec.warnings)}")
    if args.json_out:
        _write_summary(args, rec, presses, ok_presses, stale, game_over_text)
    print(f"watch: {table.base}/{table.team['name']}"
          f"/channels/{table.channel['name']}")
    if rec.violations:
        print(f"\n{len(rec.violations)} VIOLATION(S) in "
              f"{args.variant}/{args.players}p"
              + ("/taxation-choice" if args.taxation_choice else "")
              + ("/manual-pass" if args.manual_pass else ""))
        for v in rec.violations:
            print(f"  [{v['check']}] {v['detail'][:300]}")
        return EXIT_VIOLATIONS
    if outcome == EXIT_OK and missing_required_revolution(
            rec.declarations, args.require_revolution):
        print(f"\nclean game, but no "
              f"{args.require_revolution or ''} revolution occurred — "
              f"re-roll the deal (exit {EXIT_NO_REVOLUTION})")
        return EXIT_NO_REVOLUTION
    return outcome


def main() -> int:
    args = _build_parser().parse_args()
    usage_error = _usage_error(args)
    if usage_error is not None:
        return usage_error
    info = VARIANT_INFO[args.variant]
    base = os.environ["MATTERMOST_URL"].rstrip("/")
    admin = os.environ["MATTERMOST_BOT_TOKEN"]

    table = _resolve_table(base, admin, args)
    players = _provision_players(table, args)

    rec = Recorder()
    run_t0 = int(time.time() * 1000)
    play_t0 = _seat_and_start(table, args, players, info, rec, run_t0)
    if play_t0 is None:
        return EXIT_LOBBY

    outcome, presses, game_over_text = _drive_game(table, args, players, rec,
                                                   play_t0)
    _final_fetch(table, players, rec, run_t0)
    verify_run(rec, variant=args.variant, players=players, rounds=args.rounds,
               taxation_choice=args.taxation_choice,
               manual_pass=args.manual_pass, bot_id=str(table.bot["id"]),
               t0=play_t0, game_over_text=game_over_text,
               require_revolution=args.require_revolution)
    return _report_outcome(table, args, rec, presses, outcome, game_over_text)


if __name__ == "__main__":
    raise SystemExit(main())
