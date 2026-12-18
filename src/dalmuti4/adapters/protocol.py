"""The platform boundary: typed intents the engine speaks, adapters realize.

# oft: impl -> req~dom.dalmuti4.adapter-interface~1
# oft: impl -> req~q.compatibility~1

Shape: adapter-boundary. This module defines the protocol and nothing else; it
imports no platform SDK, which is what makes the engine testable without one.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from ..contracts import GameCommand, InboundRequest, ViewIntent


class IntentKind(str, Enum):
    """The complete set of things the engine can ask a platform to do.

    Adding a member is a protocol change both adapters must implement; the
    conformance test fails otherwise, which is how asymmetry stays visible.
    """

    POST_PUBLIC = "post_public"
    UPDATE_PUBLIC = "update_public"
    SEND_PRIVATE = "send_private"
    PROMPT_WITH_ACTIONS = "prompt_with_actions"


@dataclass(frozen=True)
class DeliveryResult:
    """What happened when an adapter tried to realize an intent.

    `fallback_used` records that the platform could not express the intent
    natively and the documented fallback was rendered — an intent is never
    silently dropped, so this field is how asymmetry surfaces at runtime.

    `delivered_order` is the platform SERVER's own timestamp for the delivered
    message, normalised to epoch SECONDS (Mattermost's `create_at` divided
    down from ms, Slack's `ts` as parsed) — the shared delivery-order
    authority the prompt row floors on, so two replicas with skewed local
    clocks cannot mis-order same-version prompts, and so the value compares
    against the caller's local-seconds fallback on one scale. None when the
    platform's reply carries no timestamp (a channel-open call, an ephemeral
    echo); the caller falls back to its captured local clock, which remains
    correct within one process.
    """

    delivered: bool
    message_ref: str | None
    fallback_used: bool
    error: str | None
    delivered_order: float | None = None


@runtime_checkable
class PlatformAdapter(Protocol):
    """What every platform adapter must implement.

    Both adapters are run against the same intent suite; a member missing from
    either is a failing conformance test rather than a runtime surprise.
    """

    def verify(self, request: InboundRequest) -> bool:
        """Authenticate an inbound request as originating from this platform.

        Postcondition: False rejects before any game state is read
        (delegated to req~sec.authn~1).
        """
        ...

    def to_command(self, request: InboundRequest) -> GameCommand:
        """Translate a verified inbound request into an engine command.

        Precondition: `verify` returned True for this request.
        Postcondition: raises ValueError naming the mismatch when the payload
        does not match the adapter's declared schema; the caller answers with
        an "unsupported action" reply.
        """
        ...

    def deliver(self, intent: ViewIntent) -> DeliveryResult:
        """Realize one intent on this platform.

        Postcondition: a private intent that cannot be delivered privately
        returns delivered=False and is never posted publicly instead
        (delegated to req~q.security~1).
        Postcondition: an unsupported intent uses the documented fallback and
        sets fallback_used, never returning delivered=True having done nothing.
        """
        ...

    def acknowledge(self, request: InboundRequest, text: str,
                    *, decided: bool = True) -> bytes:
        """Produce the immediate acknowledgement body for this platform.

        `text` is the confirmation or denial message already decided for the
        acting user (`http_api._confirmation` or a command's denial) — this
        member's job is only to wrap it in the shape this platform's response
        contract requires, not to decide it.

        `decided` names whether `text` is the outcome of a DECIDED event —
        an acceptance or a refusal. Only a decided outcome retires the
        pressed prompt's controls: an undecided ack (a transient datastore
        fault, a parse failure) answers ephemeral text alone and leaves the
        still-live buttons in place, because nothing committed and the
        player's retry is a button press away.

        Postcondition: returns within the platform's response deadline
        regardless of downstream work, which is then delivered as a follow-up
        (delegated to req~q.performance~1).

        Production call site: `http_api._ack_reply`, which builds every fast ack
        through this member so the per-platform ack body is the adapter's to
        decide (req~dom.dalmuti4.adapter-slack~1's "acknowledge immediately").
        """
        ...

    def is_interaction(self, request: InboundRequest) -> bool:
        """Whether this request is a button/interaction press, not a typed
        slash command.

        A button press rewrites the prompt it sat on via the interaction
        response (`acknowledge`), so the DM keeps a durable record of the
        turn. A typed slash command has no message binding, so the caller
        takes a separate path (`rewrite_spent_prompt`) to retire the spent
        prompt.
        Postcondition: never raises; an unparseable body is a typed command,
        not a crash.
        """
        ...

    def rewrite_spent_prompt(self, message_ref: str,
                             text: str) -> DeliveryResult:
        """Rewrite a player's spent DM prompt post with `text`, clearing its
        controls — the in-place retirement a button press gets for free,
        taken for a TYPED play/pass/tax that has no interaction response of
        its own.

        Postcondition: best-effort. A platform whose private prompts are not
        updatable (Slack's are ephemeral) reports `delivered=False` and the
        caller's durable DM outcome line still carries the record. Never
        raises; a delivery fault is reported, not propagated.
        """
        ...


def supported_intents() -> tuple[IntentKind, ...]:
    """Every intent kind an adapter must handle.

    Postcondition: this is the enumeration the per-platform conformance gate is
    parameterized over — one case per (adapter, intent) pair. Derived from the
    IntentKind enum itself so adding a member automatically widens the gate.
    """
    return tuple(IntentKind)


def registered_platforms() -> tuple[str, ...]:
    """Platform identifiers with a registered adapter.

    Postcondition: this is the enumeration req~q.compatibility~1's gate runs
    over; a single-platform test can never satisfy it.
    """
    return ("slack", "mattermost")
