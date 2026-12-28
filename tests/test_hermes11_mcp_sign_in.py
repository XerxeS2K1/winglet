"""MCP sign-in against the installed Hermes's real OAuth flow class (no stand-in modules).

Hermes v1.1 moved the flow to ``tools.mcp.auth.flows`` and its constructor takes
``flow_id, server_name, hermes_home, redirect_uri, reconnect_live, persist_config`` only. Importing the
class was fixed earlier; these tests drive the whole start-to-callback path with the real class.
Only the browser-facing worker (``_run_dashboard_mcp_oauth``, which talks to the MCP server) is replaced.
"""
import asyncio
import contextlib
import inspect

import pytest

from plugin import hermes_api, hermes_compat

pytest.importorskip("hermes_cli.web_server_mcp")
mcp_config = pytest.importorskip("hermes_cli.mcp_config")
pytest.importorskip("tui_gateway.mcp_rpc_helpers")
pytest.importorskip("tools.mcp.auth.flows", reason="the real flow class exists from Hermes 1.1")

AUTH_URL = "https://auth.example/authorize?state=s-123&client_id=c"


@pytest.fixture
def signed_in_server(monkeypatch, tmp_path):
    import hermes_cli.web_server_mcp as web_mcp
    import hermes_constants

    def server(**extra):
        monkeypatch.setattr(mcp_config, "_get_mcp_servers",
                            lambda: {"example": {"url": "https://example.com/mcp", "auth": "oauth", **extra}})

    started = []

    def worker(flow, cfg):
        started.append((flow, cfg))
        asyncio.run(flow.publish_authorization_url(AUTH_URL))

    monkeypatch.setattr(web_mcp, "_run_dashboard_mcp_oauth", worker)
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(hermes_api, "_profile_scope", contextlib.nullcontext)
    monkeypatch.setattr(hermes_api, "_sign_ins", {})
    server()
    server.started = started
    return server


def test_the_class_winglet_builds_is_the_one_hermes_ships():
    flow_class, _ = hermes_compat.dashboard_oauth()
    from tools.mcp.auth import flows
    assert flow_class is flows.DashboardOAuthFlow


def test_every_keyword_winglet_passes_is_one_the_flow_class_takes():
    flow_class, _ = hermes_compat.dashboard_oauth()
    params = inspect.signature(flow_class).parameters
    passed = {"flow_id", "server_name", "hermes_home", "redirect_uri", "reconnect_live"}
    assert passed <= set(params)
    assert [p for p in params.values() if p.default is inspect.Parameter.empty and p.name not in passed] == []


async def test_a_sign_in_starts_with_the_real_flow_and_gives_the_phone_the_authorization_url(signed_in_server):
    view = await hermes_api.start_mcp_sign_in("example", "https://winglet.example/api/mcp/oauth/example")
    assert view["status"] == "authorization_required"
    assert view["authorization_url"] == AUTH_URL
    assert view["server"] == "example" and view["error"] is None
    flow, cfg = signed_in_server.started[0]
    assert flow.redirect_uri == "https://winglet.example/api/mcp/oauth/example"
    assert cfg["auth"] == "oauth"
    assert hermes_api.mcp_sign_in(view["id"])["status"] == "authorization_required"


async def test_the_browser_return_reaches_the_real_flow(signed_in_server):
    view = await hermes_api.start_mcp_sign_in("example", "https://winglet.example/cb")
    assert hermes_api.finish_mcp_sign_in("example", code="c1", state="s-123", error=None, iss=None) == "ok"
    flow = hermes_api._sign_ins[view["id"]]
    assert await flow.wait_for_callback(timeout=1) == ("c1", "s-123", None)
    assert hermes_api.finish_mcp_sign_in("example", code="c2", state="other", error=None, iss=None) == "expired"


async def test_cancelling_a_sign_in_ends_the_real_flow(signed_in_server):
    view = await hermes_api.start_mcp_sign_in("example", "https://winglet.example/cb")
    hermes_api.cancel_mcp_sign_in(view["id"])
    assert hermes_api.mcp_sign_in(view["id"])["status"] == "error"
    assert hermes_api._sign_ins[view["id"]].cancelled is True


async def test_a_custom_oauth_server_is_still_refused_before_any_flow_is_built(signed_in_server):
    signed_in_server(winglet_custom=True)
    with pytest.raises(hermes_api.HermesRefused, match="through Hermes"):
        await hermes_api.start_mcp_sign_in("example", "https://winglet.example/cb")
    assert hermes_api._sign_ins == {} and signed_in_server.started == []


async def test_an_older_flow_class_that_wants_a_profile_still_gets_one(signed_in_server, monkeypatch):
    real, exception_message = hermes_compat.dashboard_oauth()

    class OldFlow(real):  # shaped like the pre-1.1 class: ``profile`` is a required argument
        def __init__(self, *, profile, **rest):
            super().__init__(**rest)
            self.profile = profile

    monkeypatch.setattr(hermes_compat, "dashboard_oauth", lambda: (OldFlow, exception_message))
    view = await hermes_api.start_mcp_sign_in("example", "https://winglet.example/cb")
    assert view["status"] == "authorization_required"
    assert hermes_api._sign_ins[view["id"]].profile == hermes_api._BOT.get()
