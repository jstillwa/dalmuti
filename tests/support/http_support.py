"""Shared helpers for driving http_api.handle from tests.

Builds validly-signed Slack requests (reusing the adapter's own signing base
string so the test signs exactly what the adapter verifies) and a fake
Repository that satisfies the command router's `create` path without a database,
so the HTTP boundary is drivable end to end in the pure lane.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import urllib.parse

from dalmuti4.adapters.slack import (
    SIGNATURE_VERSION,
    SlackAdapter,
    SlackCredentials,
    signing_base_string,
)
from dalmuti4.contracts import AppConfig, GameRecord, InboundRequest

SECRET = "http-boundary-signing-secret"


def build_config(secret: str = SECRET) -> AppConfig:
    """A minimal AppConfig for the adapter; the pure lane touches no database."""
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
        slack_signing_secret=secret,
        slack_bot_token="xoxb-test",
    )


def _recording_http_post(sent: list[dict]) -> object:
    def post(url: str, token: str, payload: dict) -> dict:
        sent.append({"url": url, "payload": payload})
        return {"ok": True, "ts": "1234.5678"}
    return post


def slack_adapter(secret: str = SECRET,
                  sent: list[dict] | None = None) -> SlackAdapter:
    """A Slack adapter whose outbound transport is a recording fake (no network)."""
    return SlackAdapter(
        SlackCredentials(signing_secret=secret, bot_token="xoxb-test"),
        build_config(secret),
        http_post=_recording_http_post(sent if sent is not None else []),
    )


def sign(body: bytes, secret: str, timestamp: int) -> str:
    base = signing_base_string(str(timestamp), body)
    return (
        f"{SIGNATURE_VERSION}="
        + hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    )


def slack_request(
    body: bytes,
    *,
    secret: str = SECRET,
    timestamp: int | None = None,
    signature: str | None = None,
    received_at: str | None = None,
) -> InboundRequest:
    ts = int(time.time()) if timestamp is None else timestamp
    sig = signature if signature is not None else sign(body, secret, ts)
    return InboundRequest(
        platform="slack",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": str(ts),
            "X-Slack-Signature": sig,
        },
        body=body,
        received_at=received_at if received_at is not None else f"{time.time()}",
    )


def slash_body(**overrides: str) -> bytes:
    fields = {
        "command": "/dalmuti",
        "text": "create great-dalmuti",
        "user_id": "U_ACTOR",
        "channel_id": "C_CHANNEL",
        "team_id": "T_WORKSPACE",
        "trigger_id": "trig-1",
    }
    fields.update(overrides)
    return urllib.parse.urlencode(fields).encode("utf-8")


class FakeRepo:
    """A repository double covering the router's `create` path.

    route() loads no prior receipt, finds no existing game, resolves a known
    installation, and inserts the fresh lobby game — which is exactly enough to
    prove a signed command flowed through http_api.handle into a real dispatch.
    """

    def __init__(self, config: AppConfig, installation_id: str = "inst-1") -> None:
        self.config = config
        self._installation_id = installation_id
        self.created: list[GameRecord] = []
        self.audits: list[object] = []
        self.existing_channel: GameRecord | None = None

    def find_event_receipt(self, platform: str, event_id: str) -> None:
        return None

    def load_by_channel(self, channel_id: str) -> GameRecord | None:
        return self.existing_channel

    def load_game(self, game_id: str) -> GameRecord | None:
        # Delivery's render seam (http_api._load_record) reads through here,
        # not through load_by_channel. A single seeded game is all any test
        # using this double needs, so game_id is not consulted — same
        # single-game simplification load_by_channel already makes.
        return self.existing_channel

    def resolve_installation(self, platform: str, workspace_id: str) -> str:
        return self._installation_id

    def upsert_installation(self, platform: str, workspace_id: str,
                            bot_token_ref: str) -> str:
        # Lazy self-install stub: http_api.handle calls this before route().
        # Record the call so a test can assert it fired, and return the known
        # installation_id (resolve_installation returns the same, so create
        # succeeds without a database).
        self.upserted: list[tuple[str, str, str]] = getattr(
            self, "upserted", [])
        self.upserted.append((platform, workspace_id, bot_token_ref))
        return self._installation_id

    def create_game(self, record: GameRecord, installation_id: str,
                    channel_id: str, receipt: object,
                    audit_events: tuple, deadline: object = None) -> GameRecord:
        self.created.append(record)
        self.created_deadline = deadline
        return record

    def write_audit(self, event: object) -> None:
        self.audits.append(event)
