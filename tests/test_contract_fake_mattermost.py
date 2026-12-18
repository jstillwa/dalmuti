"""Binds `FakeMattermost` to its fidelity contract.

tests/support/contracts/mattermost-fake.md states what the fake is allowed to
claim about the real platform; these tests fail if the fake ever drifts from
it — an ephemeral post satisfying a persistence assertion, or a button press
trusting the payload over the session, are exactly the shapes DEF-06 and
DEF-08 exploited.
"""

from __future__ import annotations

from support import fake_adapter


def test_fake_mattermost_declares_contract() -> None:
    path = fake_adapter.contract_path(fake_adapter.FakeMattermost)
    assert path.is_file(), "fake without a fidelity contract fails the gate"


def test_ephemeral_posts_do_not_persist() -> None:
    """Contract clause 1: an ephemeral post IS delivered (observable through
    `ephemeral_posts`) but never stored, so it must never satisfy a
    persistence assertion (DEF-06). Both halves are asserted: a fake that
    silently dropped the send instead of delivering it would pass a
    persistence-only check for the wrong reason."""
    fake = fake_adapter.FakeMattermost()
    fake.send_ephemeral(channel="c1", user="u1", text="turn prompt")
    assert fake.ephemeral_posts(channel="c1") == ["turn prompt"]
    assert fake.persisted_posts(channel="c1") == []


def test_dm_posts_persist() -> None:
    """Contract clause 2: a DM channel's posts DO persist and survive
    reload — the fake must not collapse this into the same "gone" bucket as
    an ephemeral post, or nothing would distinguish the two delivery modes."""
    fake = fake_adapter.FakeMattermost()
    fake.send_dm(user="u1", text="your hand")
    assert fake.persisted_posts(channel="dm:u1") == ["your hand"]


def test_actor_id_is_session_user_not_payload() -> None:
    """Contract clause 3: `actor_id` on an interactive-button POST is the
    authenticated session user, never a value from the payload body
    (DEF-08)."""
    fake = fake_adapter.FakeMattermost()
    press = fake.press_button(
        session_user="u1", payload_user="attacker", action="pass")
    assert press.actor_id == "u1"


def test_every_fake_class_declares_a_contract() -> None:
    """Suite-wide, not Mattermost-specific: every `Fake*` class
    `tests/support/fake_adapter.py` exports must resolve, via `contract_path`,
    to a real fidelity-contract file. A fake with no matching entry in
    `fake_adapter._CONTRACT_FILES` raises `KeyError` here — the red signal a
    new (or previously untested) fake shipping with no fidelity contract at
    all, which the two class-specific tests above cannot catch on their own
    since each names its own fake explicitly."""
    fake_classes = [obj for name, obj in vars(fake_adapter).items()
                    if isinstance(obj, type) and name.startswith("Fake")]
    assert fake_classes, "no Fake* class found in fake_adapter — sweep is broken"
    for cls in fake_classes:
        path = fake_adapter.contract_path(cls)
        assert path.is_file(), f"{cls.__name__} has no fidelity contract at {path}"
