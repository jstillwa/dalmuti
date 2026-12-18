"""Binds `FakeSlack` to its fidelity contract.

tests/support/contracts/slack-fake.md states what the fake is allowed to
claim about the real platform; these tests fail if the fake ever drifts from
it — a `response_url` that never expires, an ephemeral message satisfying a
broadcast assertion, or a block action trusting the message body over the
session, are exactly the shapes the contract forbids.
"""

from __future__ import annotations

import pytest

from support import fake_adapter


def test_fake_slack_declares_contract() -> None:
    assert fake_adapter.contract_path(fake_adapter.FakeSlack).is_file()


def test_response_url_expires_after_five_replies() -> None:
    """Contract clause 1: at most 5 replies within the window; a 6th, or one
    sent after expiry, must raise rather than silently succeed."""
    fake = fake_adapter.FakeSlack()
    url = fake.interaction().response_url
    for _ in range(5):
        fake.respond(url, "ok")
    with pytest.raises(fake_adapter.ResponseUrlExpired):
        fake.respond(url, "sixth")


def test_response_url_expires_after_the_window_even_under_the_reply_budget() -> None:
    """The 30-minute window is a SEPARATE limit from the 5-reply budget: a
    reply sent after expiry is refused even on its first attempt."""
    fake = fake_adapter.FakeSlack()
    interaction = fake.interaction()
    fake.expire(interaction.response_url)
    with pytest.raises(fake_adapter.ResponseUrlExpired):
        fake.respond(interaction.response_url, "too late")


def test_ephemeral_posts_do_not_persist() -> None:
    """Contract clause 2: `chat.postEphemeral` IS delivered (observable
    through `ephemeral_posts`) but never persisted, and must never satisfy a
    broadcast assertion. `send_public` (`chat.postMessage`) is the fake's
    persisting counterpart, so the "never persisted" half is a real check
    against a `_persisted` store something DOES write to — not a
    structurally-true `[] == []` no mutation could ever fail."""
    fake = fake_adapter.FakeSlack()
    fake.send_public(channel="C1", text="a public post")
    fake.send_ephemeral(channel="C1", user="U1", text="turn prompt")
    assert fake.ephemeral_posts(channel="C1") == ["turn prompt"]
    assert fake.persisted_posts(channel="C1") == ["a public post"]


def test_actor_id_is_session_user_not_payload() -> None:
    """Contract clause 3: Block Actions carry the pressing user's id in
    `user.id`; the fake never derives it from the message body."""
    fake = fake_adapter.FakeSlack()
    press = fake.press_button(
        session_user="U1", payload_user="attacker", action="pass")
    assert press.actor_id == "U1"
