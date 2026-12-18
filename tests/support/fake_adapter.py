"""A test double for the platform boundary: captures what a real adapter would
send, so the command layer is drivable end to end without a live SDK.

`FakeMattermost` and `FakeSlack` are narrower doubles, scoped to exactly the
clauses their fidelity contracts (`tests/support/contracts/*.md`) state —
ephemeral persistence, DM persistence, actor identity, and (Slack only)
`response_url` expiry. They do not model rendering or delivery routing at
all; `FakeAdapter` below and the real adapters' own recorded-fixture gates
(`tests/test_gate_dom_adapter_mattermost.py`,
`tests/test_gate_dom_adapter_slack.py`) already cover that ground.

Every `Fake*` class this module exports — `FakeAdapter` included — declares a
fidelity contract via `contract_path`; see `tests/test_contract_fake_mattermost.py`'s
suite-wide enumeration test.
"""

from __future__ import annotations

import itertools
import pathlib
from dataclasses import dataclass

from dalmuti4.contracts import GameView, ViewIntent
from dalmuti4 import presentation

_CONTRACTS = pathlib.Path(__file__).parent / "contracts"
_CONTRACT_FILES = {
    "FakeMattermost": "mattermost-fake.md",
    "FakeSlack": "slack-fake.md",
    "FakeAdapter": "adapter-fake.md",
}


def contract_path(fake_cls: type) -> pathlib.Path:
    """The fidelity contract document `fake_cls` is bound to.

    A fake with no entry here fails its gate outright — every fake this
    module exports is required to declare one (tests/test_contract_fake_*.py).
    """
    return _CONTRACTS / _CONTRACT_FILES[fake_cls.__name__]


class ResponseUrlExpired(Exception):
    """Raised by `FakeSlack.respond` once a `response_url` has taken its 5th
    reply, or once it has been marked expired — mirroring Slack's own
    "Handling user interaction" limits (slack-fake.md, clause 1)."""


@dataclass(frozen=True)
class ButtonPress:
    """What a fake reports back for an interactive-button click: the actor
    both fakes derive from the SESSION, never from the click's payload."""

    actor_id: str
    action: str


class FakeMattermost:
    """Ephemeral-vs-DM persistence and button-actor fidelity, per
    tests/support/contracts/mattermost-fake.md."""

    def __init__(self) -> None:
        self._persisted: dict[str, list[str]] = {}
        self._ephemeral: dict[str, list[str]] = {}

    def send_ephemeral(self, *, channel: str, user: str, text: str) -> None:
        """Mirrors `POST /posts/ephemeral`: DELIVERED (observable through
        `ephemeral_posts`) but never written to the persisted store
        (clause 1) — a reload, device switch, or logout loses it."""
        del user  # the recipient does not affect what is or isn't persisted
        self._ephemeral.setdefault(channel, []).append(text)

    def send_dm(self, *, user: str, text: str) -> None:
        """A DM channel's posts persist and survive reload (clause 2)."""
        self._persisted.setdefault(f"dm:{user}", []).append(text)

    def persisted_posts(self, *, channel: str) -> list[str]:
        """Everything durably stored for `channel` — ephemeral sends never
        appear here, only `send_dm` (or a future durable-post method) does."""
        return list(self._persisted.get(channel, ()))

    def ephemeral_posts(self, *, channel: str) -> list[str]:
        """Everything sent ephemerally to `channel` — proof of DELIVERY, kept
        entirely separate from `persisted_posts` so a test can assert both
        halves of clause 1: delivered, yet never durable."""
        return list(self._ephemeral.get(channel, ()))

    def press_button(self, *, session_user: str, payload_user: str,
                     action: str) -> ButtonPress:
        """`actor_id` is the authenticated session user; `payload_user` is
        discarded entirely, mirroring the real adapter refusing to trust a
        spoofable body field (clause 3, DEF-08)."""
        del payload_user  # accepted only to prove it is never consulted
        return ButtonPress(actor_id=session_user, action=action)


@dataclass(frozen=True)
class Interaction:
    """The one piece of a Slack interaction `FakeSlack` models: the
    `response_url` a slow-path follow-up replies through."""

    response_url: str


class FakeSlack:
    """`response_url` expiry, ephemeral persistence, and button-actor
    fidelity, per tests/support/contracts/slack-fake.md."""

    _REPLY_BUDGET = 5

    def __init__(self) -> None:
        self._reply_counts: dict[str, int] = {}
        self._replies: dict[str, list[str]] = {}
        self._expired: set[str] = set()
        self._persisted: dict[str, list[str]] = {}
        self._ephemeral: dict[str, list[str]] = {}
        self._urls = itertools.count(1)

    def interaction(self) -> Interaction:
        """A fresh block-action interaction, carrying its own unused
        `response_url`."""
        url = f"https://hooks.slack.test/response/{next(self._urls)}"
        self._reply_counts[url] = 0
        return Interaction(response_url=url)

    def expire(self, response_url: str) -> None:
        """Simulates the 30-minute window elapsing for `response_url`,
        independent of how many replies it has taken so far."""
        self._expired.add(response_url)

    def respond(self, response_url: str, text: str) -> None:
        """Send one reply through `response_url`.

        Raises `ResponseUrlExpired` once expired or once the 5-reply budget
        is spent (clause 1) — either MUST refuse rather than silently
        succeed, or a test could observe a 6th reply Slack would drop.
        """
        if response_url in self._expired:
            raise ResponseUrlExpired(response_url)
        count = self._reply_counts.get(response_url, 0)
        if count >= self._REPLY_BUDGET:
            raise ResponseUrlExpired(response_url)
        self._reply_counts[response_url] = count + 1
        self._replies.setdefault(response_url, []).append(text)

    def send_public(self, *, channel: str, text: str) -> None:
        """Mirrors `chat.postMessage`: a public post persists in channel
        history — the durable counterpart `send_ephemeral` is checked
        against."""
        self._persisted.setdefault(channel, []).append(text)

    def send_ephemeral(self, *, channel: str, user: str, text: str) -> None:
        """Mirrors `chat.postEphemeral`: DELIVERED (observable through
        `ephemeral_posts`) but never persisted, invisible to other members
        (clause 2)."""
        del user  # the recipient does not affect what is or isn't persisted
        self._ephemeral.setdefault(channel, []).append(text)

    def persisted_posts(self, *, channel: str) -> list[str]:
        return list(self._persisted.get(channel, ()))

    def ephemeral_posts(self, *, channel: str) -> list[str]:
        """Everything sent ephemerally to `channel` — proof of DELIVERY, kept
        entirely separate from `persisted_posts` so a test can assert both
        halves of clause 2: delivered, yet never durable."""
        return list(self._ephemeral.get(channel, ()))

    def press_button(self, *, session_user: str, payload_user: str,
                     action: str) -> ButtonPress:
        """Block Actions carry the pressing user's id in `user.id`; never
        derived from the message body (clause 3)."""
        del payload_user  # accepted only to prove it is never consulted
        return ButtonPress(actor_id=session_user, action=action)


class FakeAdapter:
    def __init__(self) -> None:
        self.sent: list[ViewIntent] = []

    def deliver(self, view: GameView, hand: dict[int, int] | None = None) -> bool:
        """Render a GameView the router emitted and capture the intent.

        An ANNOUNCEMENT (or BOARD, rendered the same way here) carrying its own
        `view.text` — e.g. `pacing.notify_game_cancelled` or
        `notify_lobby_expired` — is rendered VERBATIM, matching
        `http_api.render_view`'s real dispatch (`view.text or
        _announcement_text(record)`); this recorder has no `record` to compute
        that fallback, so a text-less view still renders the placeholder
        "update" it always has. Before this, `view.text` was discarded
        unconditionally, so a caller asserting delivered payload CONTENT
        through this recorder could never actually see it.
        """
        if view.surface.value in ("hand", "turn_prompt"):
            intent = presentation.render_hand(view, hand or {})
        else:
            intent = presentation.render_announcement(view, {}, view.text or "update")
        self.sent.append(intent)
        return True
