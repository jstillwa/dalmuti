"""Canary stub: an adapter whose signature covers the WHOLE request body.

The consumed-subset invariant HOLDS here, so `consumed_subset` must stay
silent on this file. It is shaped after the real Slack adapter: the handler
binds `actor_id` from the envelope's `user.id`, and that field arrives
inside the body the v0 signature is computed over, so the consumed identity
is a subset of the authenticated one.

The load-bearing detail is the shape of the KEY argument in `verify` below:
the secret is encoded by a nested call, so a closing paren sits between the
start of the digest call and the base that follows it. A probe that scans
the argument list without crossing that paren stops short of the base and
reads a correctly signed adapter as an unsigned one - the exact false
positive the real Slack adapter produced. This stub exists so it cannot
come back unnoticed: if this file ever fires, the probe has regressed.

Nothing in this docstring may restate that argument list literally. The
check reads the whole file, prose included, so a faithful quotation here
would satisfy the predicate from the comment rather than from the code and
the fixture would prove nothing. Describe the shape; do not spell it.

Paired with `adapter_narrow_sign.py`, which must fire.
"""
import hashlib
import hmac
import json
from dataclasses import dataclass

SIGNATURE_VERSION = "v0"


@dataclass(frozen=True)
class Command:
    channel_id: str
    actor_id: str
    verb: str
    platform: str


def signing_base_string(timestamp: str, body: bytes) -> bytes:
    """The whole received body, prefixed by version and timestamp."""
    return f"{SIGNATURE_VERSION}:{timestamp}:".encode("utf-8") + body


class WholeBodyAdapter:
    def __init__(self, signing_secret: str) -> None:
        self.signing_secret = signing_secret

    def verify(self, timestamp: str, body: bytes, signature: str) -> bool:
        base = signing_base_string(timestamp, body)
        expected = f"{SIGNATURE_VERSION}=" + hmac.new(
            self.signing_secret.encode("utf-8"), base, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _interaction_to_command(self, payload_json: str,
                                platform: str) -> Command:
        data = json.loads(payload_json)
        user_id = (data.get("user") or {}).get("id")
        channel_id = (data.get("channel") or {}).get("id")
        if not user_id or not channel_id:
            raise ValueError("incomplete interaction payload")
        return Command(
            channel_id=channel_id,
            actor_id=user_id,
            verb=str(data.get("verb") or ""),
            platform=platform,
        )
