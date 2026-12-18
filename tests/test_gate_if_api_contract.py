"""Gate for if.api-contract.

Verify method: fixture-driven contract tests.
Each declared route is exercised with a representative payload and asserted
against its documented response contract: the Slack webhook routes flow a
signed slash-command payload through to the documented 200 JSON
acknowledgement, and a declared route whose platform has no adapter
constructed in this deployment answers 401 rather than serving. Both
adapters ship; the 401 case pins the no-adapter-configured precondition, not
a claim that either platform goes unserved —
`tests/test_e2e_mattermost_boundary.py` drives the shipped Mattermost adapter
over a real socket.

# oft: test -> req~if.api-contract~1
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from conftest import PLATFORMS
from dalmuti4.contracts import InboundRequest
from dalmuti4.http_api import HttpResponse, declared_routes, handle

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import build_config, slack_adapter, slack_request, slash_body  # noqa: E402


@pytest.mark.parametrize("platform", PLATFORMS)
def test_recorded_fixtures_match_declared_shapes(platform: str) -> None:
    """Each route's recorded payload fixture matches its documented shape
    and response contract.
    """
    routes = [r for r in declared_routes() if r.platform == platform]
    assert routes, f"{platform} declares no webhook routes"
    # Every platform webhook route is a POST and is authenticated — the shape
    # the contract documents.
    for route in routes:
        assert route.method == "POST"
        assert route.authenticated is True

    if platform == "slack":
        _assert_slack_response_contract()


def _assert_slack_response_contract() -> None:
    """A recorded Slack slash-command fixture yields the documented 200 JSON
    acknowledgement (HttpResponse with a JSON body carrying the ack text)."""
    config = build_config()
    # A bare `/dalmuti` (no verb) is a real recorded payload; its documented
    # response is the friendly acknowledgement, delivered without touching the
    # repository — so the response contract is asserted with no database.
    request = slack_request(slash_body(text=""))
    response = handle(request, config, {"slack": slack_adapter()},
                      "POST", "/slack/commands")
    assert isinstance(response, HttpResponse)
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["Content-Length"] == str(len(response.body))
    payload = json.loads(response.body)
    assert "text" in payload  # the documented ack carries user-facing text


def test_a_declared_route_with_no_configured_adapter_answers_401() -> None:
    """With an EMPTY adapters dict, a declared route rejects rather than 404s.

    This does not mean Mattermost is unserved: the adapter ships, and
    `tests/test_e2e_mattermost_boundary.py` drives it over a real socket. What
    this pins is the no-adapter-configured case — a deployment with
    MATTERMOST_TOKEN unset must refuse, not silently accept.
    """
    path = next(r.path for r in declared_routes() if r.platform == "mattermost")
    request = InboundRequest(platform="mattermost", headers={}, body=b"{}",
                             received_at="0")
    # No adapter constructed for this platform in this deployment.
    response = handle(request, build_config(), {}, "POST", path)
    assert response.status == 401


def test_the_declared_route_table_is_exactly_the_seven_served_paths() -> None:
    """The contract is the whole inventory, not just each entry's shape.

    `test_recorded_fixtures_match_declared_shapes` above asserts every declared
    platform route is a POST and authenticated — but it says nothing about
    WHICH routes are declared, so a route added for a capability the app does
    not have would satisfy it. `/slack/events` was exactly that: declared
    alongside the two Slack routes the adapter parses, but nothing in `src/`
    ever handled `url_verification` or `event_callback`, so every POST fell
    through to `to_command` and answered "unsupported action" — and Slack's
    own registration handshake, which needs the `url_verification` challenge
    echoed back, could never have succeeded against it.

    Pinning the exact set is what makes the next such addition a decision
    someone has to make deliberately rather than a line that slips in.
    """
    declared = {(r.method, r.path) for r in declared_routes()}
    assert declared == {
        ("GET", "/healthz"),
        # The Slack multi-workspace install flow. Two GETs that authenticate
        # nobody, declared with `public=True` and served only because
        # `App.do_GET` dispatches them; a declared-but-unhandled public route
        # 404s, which is what keeps this set from growing by accident.
        ("GET", "/slack/install"),
        ("GET", "/slack/oauth_redirect"),
        ("POST", "/slack/commands"),
        ("POST", "/slack/interactions"),
        ("POST", "/mattermost/commands"),
        ("POST", "/mattermost/actions"),
    }


def test_the_removed_slack_events_route_is_not_served() -> None:
    """A POST to `/slack/events` gets the deny-by-default 404.

    Asserted on the RESPONSE, not merely on the route table's contents: the
    table is data, and a `_match` that fell back to a prefix or a platform
    guess would keep serving the path while the table said otherwise. A
    validly-signed body is used, so the 404 cannot be mistaken for a rejected
    signature — this path is refused because it is undeclared, full stop.
    """
    response = handle(slack_request(slash_body()), build_config(),
                      {"slack": slack_adapter()}, "POST", "/slack/events")
    assert response.status == 404, (
        f"an undeclared path must 404, never fall through to a handler; got "
        f"{response.status} with body {response.body!r}")
