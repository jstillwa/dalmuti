"""Comprehensive tests verifying that all player-facing outputs resolve user IDs to mentions.

Every surface that displays player names (board, turn prompt, status command,
announcements, recaps, acknowledgements) must convert platform user IDs to
player mentions (@username on Mattermost, <@USERID> on Slack) so players never
see opaque 26-character Mattermost hex hashes or bare Slack IDs.
"""

from __future__ import annotations

import json
import urllib.parse

from dalmuti4 import http_api, presentation
from dalmuti4.adapters.mattermost import (
    MattermostAdapter,
    MattermostCredentials,
    _USER_ID_PATTERN as MM_USER_ID_PATTERN,
)
from dalmuti4.adapters.slack import (
    SlackAdapter,
    SlackCredentials,
    _with_mentions as slack_with_mentions,
)
from dalmuti4.contracts import (
    AppConfig,
    GameCommand,
    GameRecord,
    GameView,
    InboundRequest,
    Surface,
    Variant,
)
from dalmuti4.engine import game as engine_game

MM_ID_1 = "3mgxxc116bddzk55bxy49yw75e"
MM_ID_2 = "k774fu7rwprk8gpfb7ydugacxa"
MM_ID_3 = "fyqu55kiufnp5gr43gyxrgm5iy"
MM_ID_4 = "by1yfdscj3dgup9579yma5sefy"

USER_MAP = {
    MM_ID_1: "alice",
    MM_ID_2: "bob",
    MM_ID_3: "carol",
    MM_ID_4: "dave",
}

SLACK_ID_1 = "U12345678"
SLACK_ID_2 = "U23456789"
SLACK_ID_3 = "U34567890"
SLACK_ID_4 = "U45678901"


def _mm_http_post(url: str, token: str, payload: dict | list,
                 http_method: str = "POST") -> dict | list:
    if url.endswith("/users/ids"):
        ids = payload if isinstance(payload, list) else []
        return [{"id": uid, "username": USER_MAP[uid]}
                for uid in ids if uid in USER_MAP]
    return {"id": "post-123"}


def _mm_adapter() -> MattermostAdapter:
    creds = MattermostCredentials(
        webhook_token="mm-token",
        bot_token="mm-bot-token",
        base_url="https://mattermost.example.com",
        public_base_url="https://mattermost.example.com",
    )
    config = AppConfig(
        database_url="postgresql://none",
        port=8000,
        enabled_platforms=("mattermost",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
        mattermost_token="mm-token",
        mattermost_bot_token="mm-bot-token",
        mattermost_url="https://mattermost.example.com",
        public_base_url="https://mattermost.example.com",
    )
    return MattermostAdapter(
        creds, config, http_post=_mm_http_post,
        http_get=lambda url, token: {"id": "bot-id", "username": "dalmuti-bot"},
    )


def _slack_adapter() -> SlackAdapter:
    creds = SlackCredentials(
        signing_secret="slack-secret",
        bot_token="xoxb-test",
    )
    config = AppConfig(
        database_url="postgresql://none",
        port=8000,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
        slack_signing_secret="slack-secret",
        slack_bot_token="xoxb-test",
    )
    return SlackAdapter(creds, config)


def _active_game_state(seats: list[str]) -> dict[str, object]:
    return {
        "variant": "great-dalmuti",
        "seats": list(seats),
        "current_seat": 0,
        "round_number": 2,
        "round_limit": 5,
        "manual_pass": False,
        "taxation_choice": True,
        "pile": {"is_open": False, "rank": 4, "count": 1, "played_by_seat": 2},
        "hands": {
            "0": {12: 10},
            "1": {11: 8},
            "2": {10: 5},
            "3": {9: 14},
        },
        "roles": [
            {"seat_index": 0, "role_name": "Lesser Dalmuti", "rank_in_hierarchy": 1, "tax_cards": 1},
            {"seat_index": 1, "role_name": "Greater Dalmuti", "rank_in_hierarchy": 0, "tax_cards": 2},
            {"seat_index": 2, "role_name": "Merchant", "rank_in_hierarchy": 2, "tax_cards": 0},
            {"seat_index": 3, "role_name": "Lesser Peon", "rank_in_hierarchy": 3, "tax_cards": -1},
        ],
        "standings": [
            {"player_id": seats[0], "rounds_played": 1, "finishes": (2,), "points": 3},
            {"player_id": seats[1], "rounds_played": 1, "finishes": (1,), "points": 4},
            {"player_id": seats[2], "rounds_played": 1, "finishes": (3,), "points": 2},
            {"player_id": seats[3], "rounds_played": 1, "finishes": (4,), "points": 1},
        ],
    }


# ===========================================================================
# 1. Mattermost mention resolution tests across all surfaces
# ===========================================================================


def test_mattermost_board_resolves_all_player_ids() -> None:
    """The public board must resolve every seat, turn indicator, and pile attribution."""
    state = _active_game_state([MM_ID_1, MM_ID_2, MM_ID_3, MM_ID_4])
    proj = engine_game.public_projection(state)
    view = GameView("G1", 1, "channel", Surface.BOARD)
    intent = presentation.render_board(view, proj, game_token="tar413")

    adapter = _mm_adapter()
    delivered = adapter.deliver(intent)
    assert delivered.delivered is True

    resolved_text = adapter._with_mentions(intent.text)
    assert "@alice" in resolved_text
    assert "@bob" in resolved_text
    assert "@carol" in resolved_text
    assert "@dave" in resolved_text
    assert not MM_USER_ID_PATTERN.search(resolved_text), (
        f"no raw Mattermost user IDs may remain in the board; got {resolved_text!r}"
    )


def test_mattermost_turn_prompt_resolves_all_player_ids() -> None:
    """The private turn prompt must resolve the other seats and pile attribution."""
    state = _active_game_state([MM_ID_1, MM_ID_2, MM_ID_3, MM_ID_4])
    view = GameView("G1", 1, MM_ID_4, Surface.TURN_PROMPT)
    intent = presentation.render_turn_prompt(
        view, hand={9: 14}, legal_plays=(), pile=dict(state["pile"]),
        table=engine_game.public_projection(state), game_token="tar413"
    )

    adapter = _mm_adapter()
    resolved_text = adapter._with_mentions(intent.text)
    # The recipient reads as "you", other seats as @mentions
    assert "you (1 pt)" in resolved_text
    assert "@alice" in resolved_text
    assert "@bob" in resolved_text
    assert "@carol" in resolved_text
    assert not MM_USER_ID_PATTERN.search(resolved_text), (
        f"no raw Mattermost user IDs may remain in turn prompt; got {resolved_text!r}"
    )


def test_mattermost_status_slash_command_resolves_all_player_ids_cold_cache() -> None:
    """The /dalmuti status slash command must resolve all player IDs on a COLD cache."""
    state = _active_game_state([MM_ID_1, MM_ID_2, MM_ID_3, MM_ID_4])
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", state, game_code="tar413")
    command = GameCommand(
        game_id="G1", channel_id="c1", actor_id=MM_ID_4, verb="status",
        args={"game_id": "tar413"}, event_id="E1", platform="mattermost",
    )

    raw_summary = http_api._status_summary(command, record)
    assert MM_ID_1 in raw_summary  # Raw summary from presentation carries raw IDs

    adapter = _mm_adapter()
    # Ensure cache is completely empty (cold cache after deploy)
    assert not adapter._usernames

    req = InboundRequest("mattermost", {}, urllib.parse.urlencode({
        "command": "/dalmuti", "text": "status", "user_id": MM_ID_4,
        "channel_id": "c1", "team_id": "t1", "trigger_id": "trig1",
        "token": "mm-token",
    }).encode(), "")

    ack_bytes = adapter.acknowledge(req, raw_summary)
    ack_data = json.loads(ack_bytes)
    ack_text = ack_data["text"]

    assert "@alice" in ack_text, f"alice must be resolved in status ack: {ack_text!r}"
    assert "@bob" in ack_text, f"bob must be resolved in status ack: {ack_text!r}"
    assert "@carol" in ack_text, f"carol must be resolved in status ack: {ack_text!r}"
    assert "@dave" in ack_text, f"dave must be resolved in status ack: {ack_text!r}"
    assert not MM_USER_ID_PATTERN.search(ack_text), (
        f"no raw Mattermost user IDs may remain in status ack; got {ack_text!r}"
    )


def test_mattermost_status_with_network_latency_resolves_on_first_try() -> None:
    """A realistic 300ms network round-trip on cold cache must still resolve within budget."""
    import time

    def _delayed_post(url: str, token: str, payload: dict | list,
                      http_method: str = "POST") -> dict | list:
        if url.endswith("/users/ids"):
            time.sleep(0.3)  # Realistic network latency over cloud link
            ids = payload if isinstance(payload, list) else []
            return [{"id": uid, "username": USER_MAP[uid]}
                    for uid in ids if uid in USER_MAP]
        return {"id": "post-123"}

    creds = MattermostCredentials(
        webhook_token="mm-token", bot_token="mm-bot-token",
        base_url="https://mattermost.example.com",
        public_base_url="https://mattermost.example.com",
    )
    config = AppConfig(
        database_url="postgresql://none", port=8000,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7, scheduler_tick_seconds=300,
        mattermost_token="mm-token", mattermost_bot_token="mm-bot-token",
        mattermost_url="https://mattermost.example.com",
        public_base_url="https://mattermost.example.com",
    )
    adapter = MattermostAdapter(
        creds, config, http_post=_delayed_post,
        http_get=lambda url, token: {"id": "bot-id", "username": "dalmuti-bot"},
    )

    state = _active_game_state([MM_ID_1, MM_ID_2, MM_ID_3, MM_ID_4])
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", state, game_code="tar413")
    command = GameCommand(
        game_id="G1", channel_id="c1", actor_id=MM_ID_4, verb="status",
        args={"game_id": "tar413"}, event_id="E2", platform="mattermost",
    )
    raw_summary = http_api._status_summary(command, record)

    req = InboundRequest("mattermost", {}, urllib.parse.urlencode({
        "command": "/dalmuti", "text": "status", "user_id": MM_ID_4,
        "channel_id": "c1", "team_id": "t1", "trigger_id": "trig1",
        "token": "mm-token",
    }).encode(), "")

    ack_bytes = adapter.acknowledge(req, raw_summary)
    ack_data = json.loads(ack_bytes)
    ack_text = ack_data["text"]

    assert "@alice" in ack_text
    assert "@bob" in ack_text
    assert "@carol" in ack_text
    assert "@dave" in ack_text
    assert not MM_USER_ID_PATTERN.search(ack_text)


def test_mattermost_announcements_resolve_all_player_ids() -> None:
    """Round-over, revolution, and game-over announcements must resolve all player IDs."""
    adapter = _mm_adapter()

    # Round over announcement
    hier = f"1. {MM_ID_2} (Greater Dalmuti), 2. {MM_ID_1} (Lesser Dalmuti), 3. {MM_ID_3} (Merchant), 4. {MM_ID_4} (Lesser Peon)"
    text = f"🔄 The round is over. New hierarchy — {hier}. {MM_ID_2} leads the next round."
    resolved = adapter._with_mentions(text)
    assert "@bob" in resolved and "@alice" in resolved and "@carol" in resolved and "@dave" in resolved
    assert not MM_USER_ID_PATTERN.search(resolved)

    # Revolution announcement
    text = f"⚡ {MM_ID_4} declared a revolution! Seating and roles are inverted."
    resolved = adapter._with_mentions(text)
    assert "@dave" in resolved
    assert not MM_USER_ID_PATTERN.search(resolved)

    # Standings block
    standings = [
        {"player_id": MM_ID_2, "points": 10, "rounds_played": 3},
        {"player_id": MM_ID_1, "points": 8, "rounds_played": 3},
    ]
    table = presentation.render_standings_block(standings)
    resolved = adapter._with_mentions(table)
    assert "@bob" in resolved and "@alice" in resolved
    assert not MM_USER_ID_PATTERN.search(resolved)


# ===========================================================================
# 2. Slack mention resolution tests across all surfaces
# ===========================================================================


def test_slack_board_resolves_all_player_ids() -> None:
    """Slack board wraps all user IDs in <@USERID> format."""
    state = _active_game_state([SLACK_ID_1, SLACK_ID_2, SLACK_ID_3, SLACK_ID_4])
    proj = engine_game.public_projection(state)
    view = GameView("G1", 1, "channel", Surface.BOARD)
    intent = presentation.render_board(view, proj, game_token="tar413")

    resolved = slack_with_mentions(intent.text)
    assert f"<@{SLACK_ID_1}>" in resolved
    assert f"<@{SLACK_ID_2}>" in resolved
    assert f"<@{SLACK_ID_3}>" in resolved
    assert f"<@{SLACK_ID_4}>" in resolved


def test_slack_status_summary_resolves_all_player_ids() -> None:
    """Slack status summary wraps all user IDs in <@USERID> format."""
    state = _active_game_state([SLACK_ID_1, SLACK_ID_2, SLACK_ID_3, SLACK_ID_4])
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", state, game_code="tar413")
    command = GameCommand(
        game_id="G1", channel_id="c1", actor_id=SLACK_ID_4, verb="status",
        args={"game_id": "tar413"}, event_id="E3", platform="slack",
    )

    summary = http_api._status_summary(command, record)
    adapter = _slack_adapter()
    req = InboundRequest("slack", {}, urllib.parse.urlencode({
        "command": "/dalmuti", "text": "status", "user_id": SLACK_ID_4,
        "channel_id": "c1", "team_id": "t1", "trigger_id": "trig1",
    }).encode(), "")
    body = adapter.acknowledge(req, summary)
    body_data = json.loads(body)
    ack_text = body_data["text"]

    assert f"<@{SLACK_ID_1}>" in ack_text
    assert f"<@{SLACK_ID_2}>" in ack_text
    assert f"<@{SLACK_ID_3}>" in ack_text
    assert f"<@{SLACK_ID_4}>" in ack_text
