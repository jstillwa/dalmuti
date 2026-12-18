"""Emitted Slack blocks conform to Block Kit's documented element schema.

`tests/test_gate_q_compatibility.py` pins the dicts `_actions_to_blocks`
currently emits, which catches a regression against today's output. It cannot
catch the class of defect that motivated the fix: an emitted value that is
structurally legal Python and structurally ILLEGAL Block Kit. Slack answers
`invalid_blocks` for those, `_call` returns
`DeliveryResult(delivered=False, ...)`, and the prompt simply never arrives --
silently, because every test in this repository injects a fake transport and so
never reaches Slack's validator.

This file encodes the documented schema instead of the current output, so a
future button shape is checked against the rules rather than against itself.
It remains a PROXY: it is Block Kit's documentation transcribed, not Slack's
validator. End-to-end confirmation still needs one real `chat.postEphemeral`
carrying a revolution prompt, and until that happens no test here can promise
Slack accepts these buttons.
"""

from __future__ import annotations

import pytest

from dalmuti4 import presentation
from dalmuti4.adapters import slack as sl

#: Block Kit caps, from Slack's block-elements reference.
MAX_ACTIONS_ELEMENTS = 25
MAX_BUTTON_TEXT_CHARS = 75
MAX_ACTION_ID_CHARS = 255
MAX_BUTTON_VALUE_CHARS = 2000
MAX_SECTION_TEXT_CHARS = 3000


def assert_valid_button(element: dict) -> None:
    """One button element against Block Kit's documented rules.

    The `value` rule is the one this file exists for: Block Kit documents
    `value` as an OPTIONAL string, so an absent key is valid and an empty
    string is not. That distinction is invisible to a test that pins whatever
    the adapter currently emits.
    """
    assert element.get("type") == "button", (
        f"an actions element must be a button here: {element}")

    text = element.get("text")
    assert isinstance(text, dict), f"button.text must be an object: {element}"
    assert text.get("type") == "plain_text", (
        f"button.text.type must be plain_text, not mrkdwn: {text}")
    assert isinstance(text.get("text"), str) and text["text"], (
        f"button.text.text must be a non-empty string: {text}")
    assert len(text["text"]) <= MAX_BUTTON_TEXT_CHARS, (
        f"button.text.text exceeds {MAX_BUTTON_TEXT_CHARS} chars: {text}")

    action_id = element.get("action_id")
    assert isinstance(action_id, str) and action_id, (
        f"button.action_id must be a non-empty string: {element}")
    assert len(action_id) <= MAX_ACTION_ID_CHARS, (
        f"button.action_id exceeds {MAX_ACTION_ID_CHARS} chars: {action_id}")

    if "value" in element:
        assert isinstance(element["value"], str), (
            f"button.value must be a string when present: {element}")
        assert element["value"] != "", (
            "button.value is present and EMPTY. Block Kit documents it as an "
            "optional string: absent is valid, empty is not, and Slack answers "
            "invalid_blocks where it expects a non-empty one. Omit the key "
            "rather than sending an empty string.")
        assert len(element["value"]) <= MAX_BUTTON_VALUE_CHARS, (
            f"button.value exceeds {MAX_BUTTON_VALUE_CHARS} chars")


def assert_valid_blocks(blocks: list[dict]) -> None:
    """A whole block list against Block Kit's documented rules."""
    assert isinstance(blocks, list) and blocks, "blocks must be a non-empty list"
    for block in blocks:
        assert isinstance(block, dict), f"each block must be an object: {block}"
        kind = block.get("type")
        assert kind in ("section", "actions"), (
            f"unexpected block type {kind!r}; this adapter emits only section "
            f"and actions blocks")
        if kind == "section":
            text = block.get("text")
            assert isinstance(text, dict), f"section.text must be an object: {block}"
            assert text.get("type") in ("mrkdwn", "plain_text"), (
                f"section.text.type must be mrkdwn or plain_text: {text}")
            assert isinstance(text.get("text"), str) and text["text"], (
                f"section.text.text must be a non-empty string: {text}")
            assert len(text["text"]) <= MAX_SECTION_TEXT_CHARS, (
                f"section.text.text exceeds {MAX_SECTION_TEXT_CHARS} chars")
        else:
            elements = block.get("elements")
            assert isinstance(elements, list) and elements, (
                f"actions.elements must be a non-empty list: {block}")
            assert len(elements) <= MAX_ACTIONS_ELEMENTS, (
                f"actions.elements exceeds {MAX_ACTIONS_ELEMENTS}: "
                f"{len(elements)}")
            ids = [e.get("action_id") for e in elements]
            assert len(ids) == len(set(ids)), (
                f"Slack rejects duplicate action_ids within one block: {ids}")
            for element in elements:
                assert_valid_button(element)


@pytest.mark.parametrize("actions", [
    presentation.REVOLUTION_ACTIONS,
    ("pass",),
    ("play 5:2",),
    ("play 5:2:1",),
    ("pick 7",),
    ("play 5:2:1", "pick 7", "pass"),
])
def test_emitted_blocks_satisfy_block_kit(actions) -> None:
    """Every action shape this adapter emits is schema-valid.

    The revolution prompt is first because it is the case that broke: both of
    `presentation.REVOLUTION_ACTIONS` are bare verbs, so both split to an empty
    value, and sending `value: ""` for them is what Slack answered
    `invalid_blocks` to.
    """
    assert_valid_blocks(sl._actions_to_blocks("a prompt", tuple(actions)))


def test_the_validator_rejects_an_empty_value() -> None:
    """The validator actually catches the defect it exists for.

    A schema check that accepted everything would pass the sweep above
    silently, which is the same failure class the sweep exists to catch. This
    is the pre-fix adapter's output, hand-built.
    """
    pre_fix = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "a prompt"}},
        {"type": "actions", "elements": [
            {"type": "button",
             "text": {"type": "plain_text", "text": "Declare"},
             "action_id": "declare_revolution",
             "value": ""},
        ]},
    ]
    with pytest.raises(AssertionError, match="present and EMPTY"):
        assert_valid_blocks(pre_fix)


def test_the_validator_rejects_duplicate_action_ids() -> None:
    """The uniqueness rule is real and checked.

    `_actions_to_blocks` appends the value to the verb specifically to keep
    action_ids unique; nothing proved the validator would notice if that
    stopped working.
    """
    duplicated = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "a prompt"}},
        {"type": "actions", "elements": [
            {"type": "button",
             "text": {"type": "plain_text", "text": "Play"},
             "action_id": "play"},
            {"type": "button",
             "text": {"type": "plain_text", "text": "Play again"},
             "action_id": "play"},
        ]},
    ]
    with pytest.raises(AssertionError, match="duplicate action_ids"):
        assert_valid_blocks(duplicated)
