"""Canary stub: an adapter that signs a PARTIAL base, not the actor.

The consumed-subset invariant is VIOLATED here, so `consumed_subset` must
fire FAMILY_CELL_UNCOVERED naming `_action_to_command`.

The handler binds `actor_id` from the callback envelope's `user_id`, but
the only thing this adapter signs is the channel and timestamp - the
envelope carrying that user id is never covered. Any caller who knows a
channel can therefore claim to be any player. That is DEF-08's shape.

It signs SOMETHING, deliberately: an adapter that signed nothing at all
would be caught by a far weaker probe than the one under test. The
whole-body term of the predicate fails for the two reasons that make this
adapter genuinely narrow, not for a naming accident - this module builds no
whole-body base, and the value it does sign covers routing only, omitting
the payload. The actor-bound term fails because nothing here signs an
action over a recipient or actor.

As in its paired stub, this docstring must not restate the tokens the check
keys on: it reads the whole file, prose included, so a quotation here could
flip the verdict without changing the code.

Paired with `adapter_whole_body.py`, which must stay silent.
"""
import hashlib
import hmac
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    channel_id: str
    actor_id: str
    verb: str
    platform: str


class NarrowSignAdapter:
    def __init__(self, shared_token: str) -> None:
        self.shared_token = shared_token

    def _sign_callback_envelope(self, channel_id: str, timestamp: str) -> str:
        # Covers routing only. The acting player is NOT in here.
        partial_base = f"{channel_id}:{timestamp}".encode("utf-8")
        return hmac.new(
            self.shared_token.encode("utf-8"), partial_base, hashlib.sha256
        ).hexdigest()

    def verify(self, channel_id: str, timestamp: str, signature: str) -> bool:
        return hmac.compare_digest(
            self._sign_callback_envelope(channel_id, timestamp), signature)

    def _action_to_command(self, body: bytes, platform: str) -> Command:
        data = json.loads(body)
        user_id = (data.get("context") or {}).get("user_id")
        channel_id = data.get("channel_id")
        if not user_id or not channel_id:
            raise ValueError("incomplete action payload")
        return Command(
            channel_id=channel_id,
            actor_id=user_id,
            verb=str(data.get("verb") or ""),
            platform=platform,
        )
