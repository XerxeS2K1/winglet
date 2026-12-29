"""More bots on one server: each other Hermes profile the gateway serves is a bot with its own chats.

The hub tests fake Hermes. The adapter tests check that a bot's chat is routed to its profile, and the store
tests at the end go through Hermes's own profile code, running only where Hermes is installed.
"""

import asyncio
import importlib.util
import json

from types import SimpleNamespace

import pytest
from pathlib import Path

from plugin.hub import Hub
from plugin.store import Store
from test_adapter_media import adapter  # noqa: F401  (fixture)
from test_trust import pair_phone, post_signed


class Refused(ValueError):
    pass


class Unavailable(RuntimeError):
    pass


class FakeHermes:
    HermesRefused = Refused
    HermesUnavailable = Unavailable

    def __init__(self):
        self.bot = None
        self.souls = {None: "You are Hermes.", "researcher": "You dig into papers."}
        self.made = []

    def set_bot(self, name):
        previous, self.bot = self.bot, name
        return previous

    def reset_bot(self, token):
        self.bot = token

    def bots_available(self):
        return True

    def read_persona(self):
        return {"content": self.souls[self.bot], "exists": True}

    def write_persona(self, content):
        self.souls[self.bot] = content

    def rename_bot(self, name, title):
        self.renamed = (self.bot, name, title)
        return {"name": name, "title": title, "description": ""}

    def delete_bot(self, name):
        self.deleted = (self.bot, name)

    def create_bot(self, name, title, persona, description=""):
        if name == "bad":
            raise Refused("Profile names can't be 'bad'.")
        self.made.append((name, title, persona))
        return {"name": name, "title": title, "description": description}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data.db")
    yield s
    s.close()


@pytest.fixture
def hub(store, tmp_path):
    store.ensure_chat("general", "General")
    h = Hub(store, web_root=tmp_path / "web", bot_info=lambda: {"name": "hermes", "title": "Hermes"})
    h.hermes = FakeHermes()
    h.roster = [{"name": "researcher", "title": "Researcher", "description": "Papers", "served": True}]
    h.bots_provider = lambda: {"bots": [dict(b) for b in h.roster], "multiplex": True, "reason": ""}
    return h


@pytest.fixture
async def client(aiohttp_client, hub):
    return await aiohttp_client(hub.build_app())


async def hello(client, phone, bot=""):
    ws = await client.ws_connect(f"/api/ws?token={phone.token}" + (f"&bot={bot}" if bot else ""))
    return ws, await ws.receive_json()


async def test_simultaneous_activity_requests_share_one_scan(hub):
    import time
    calls = []
    def provider():
        calls.append(1)
        time.sleep(0.05)
        return {"default": {"state": "idle", "queued": 0}}
    hub.activity_provider = provider
    await asyncio.gather(*[hub.refresh_bot_activity() for _ in range(8)])
    assert len(calls) == 1


async def test_slow_activity_scan_does_not_block_connections_or_start_duplicate_scans(hub):
    import threading
    gate = threading.Event()
    calls = []
    def provider():
        calls.append(1)
        assert gate.wait(2)
        return {"default": {"state": "idle", "queued": 0}}
    hub.activity_provider = provider
    hub.activity_wait = 0.01
    try:
        first = await asyncio.wait_for(hub.refresh_bot_activity(), timeout=0.5)
        assert first == {"default": {"state": "unknown", "queued": None}}
        await asyncio.wait_for(hub.refresh_bot_activity(), timeout=0.5)
        assert len(calls) == 1
    finally:
        gate.set()
        if hub._activity_refresh is not None:
            await asyncio.wait_for(hub._activity_refresh, timeout=1)
    assert hub._bot_activity == {"default": {"state": "idle", "queued": 0}}


async def test_owner_receives_activity_on_connect_and_when_it_changes(client, hub):
    owner = await pair_phone(client, hub)
    activity = {"default": {"state": "working", "queued": 2}, "researcher": {"state": "idle", "queued": 0}}
    hub.activity_provider = lambda: dict(activity)
    ws, snapshot = await hello(client, owner)
    assert snapshot.get("bot_activity") == activity
    listing = await (await client.get("/api/bots", headers=owner.auth)).json()
    assert listing.get("bot_activity") == activity
    assert listing["bots"][0].get("activity") == activity["researcher"]
    activity["default"] = {"state": "idle", "queued": 0}
    await hub.refresh_bot_activity(fresh=True)
    update = await ws.receive_json(timeout=2)
    assert update == {"type": "bot.activity", "activities": activity}
    await ws.close()


async def test_activity_is_owner_only_in_hello_http_and_live_events(client, hub):
    member = await pair_phone(client, hub, "Alex", role="member")
    hub.activity_provider = lambda: {"default": {"state": "working", "queued": 1, "queue": [
        {"id": "bot:private", "sequence": 1, "from": "hermes", "preview": "owner-only queue text", "status": "queued"}]}}
    ws, snapshot = await hello(client, member)
    assert "bot_activity" not in snapshot
    assert (await client.get("/api/bots", headers=member.auth)).status == 403
    assert not hub._event_visible(hub.store.get_device(member.id), {"type": "bot.activity"})
    await hub.refresh_bot_activity()
    await ws.send_json({"type": "ping", "t": 123})
    assert (await ws.receive_json(timeout=2))["type"] == "pong"  # no activity leaked ahead of it
    await ws.close()


async def test_activity_provider_failure_does_not_report_idle_on_first_connection(client, hub):
    owner = await pair_phone(client, hub)
    def unavailable():
        raise RuntimeError("unsupported Hermes")
    hub.activity_provider = unavailable
    ws, snapshot = await hello(client, owner)
    assert snapshot["bot_activity"] == {name: {"state": "unknown", "queued": None}
                                        for name in ("default", "researcher")}
    await ws.close()


async def test_activity_reads_canonical_queue_not_stale_receipts(client, hub, tmp_path, monkeypatch):
    import sqlite3
    from plugin import hermes_api
    control = pytest.importorskip("gateway.control_socket")
    # The gateway has gateway.session loaded long before any phone connects. Hermes 1.1 takes about 1.5 seconds to import
    # it cold, which is longer than the hub waits for the first activity read, so load it here and test the queue read.
    pytest.importorskip("gateway.session")
    home = tmp_path / "profile"
    home.mkdir()
    with sqlite3.connect(home / "state.db") as db:
        db.execute("CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY, request_id TEXT, status TEXT)")
        db.executemany("INSERT INTO session_admissions VALUES (?, ?, ?)", [
            (1, "bot:running", "started"), (2, "bot:waiting", "queued"),
            (3, "bot:done", "terminal"), (4, "chat:unrelated", "queued")])
    monkeypatch.setattr(control, "query_gateway_control", lambda *a, **kw: {"active_agents": 1})
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: home)
    hub.activity_provider = lambda: {"default": hermes_api.bot_activity(home)}
    owner = await pair_phone(client, hub)
    ws, snapshot = await hello(client, owner)
    assert snapshot.get("bot_activity") == {"default": {"state": "working", "queued": 1}}
    await ws.close()


async def test_each_bot_has_its_own_chats_and_the_main_socket_lists_the_bots(client, hub):
    owner = await pair_phone(client, hub)
    main, main_hello = await hello(client, owner)
    assert main_hello["bots"][0]["name"] == "researcher" and main_hello["bot"]["title"] == "Hermes"
    assert "b-researcher" not in {c["id"] for c in main_hello["chats"]} and main_hello["me"]["home_chat"] == "general"
    side, side_hello = await hello(client, owner, "researcher")
    assert side_hello["bot"]["title"] == "Researcher" and "bots" not in side_hello
    # Its main chat is made on first use, and belongs to it.
    assert side_hello["me"]["home_chat"] == "b-researcher"
    assert [c["id"] for c in side_hello["chats"]] == ["b-researcher"]
    resp = await client.post("/api/chats?bot=researcher", json={"title": "Reading list"}, headers=owner.auth)
    made = (await resp.json())["chat"]
    assert made["bot"] == "researcher"
    listed = await (await client.get("/api/chats?bot=researcher", headers=owner.auth)).json()
    assert {c["id"] for c in listed["chats"]} == {"b-researcher", made["id"]}
    assert made["id"] not in {c["id"] for c in (await (await client.get("/api/chats", headers=owner.auth)).json())["chats"]}
    # A message in a bot's chat reaches only that bot's socket.
    await hub.post_message("b-researcher", "Found three papers.")
    got = await side.receive_json()
    while got["type"] != "message.new":
        got = await side.receive_json()
    assert got["chat_id"] == "b-researcher"
    with pytest.raises(asyncio.TimeoutError):
        while True:
            event = await main.receive_json(timeout=0.3)
            assert event.get("chat_id") != "b-researcher" and event.get("chat", {}).get("id") != made["id"]
    await main.close()
    await side.close()


async def test_hermes_calls_run_as_the_bot_and_members_stay_with_the_main_one(client, hub):
    owner = await pair_phone(client, hub)
    member = await pair_phone(client, hub, "Alex", role="member")
    hub.hermes.read_persona = lambda h=hub.hermes: {"content": h.souls[h.bot], "exists": True}
    data = await (await client.get("/api/identity?bot=researcher", headers=owner.auth)).json()
    assert data["content"] == "You dig into papers." and data["bot"]["title"] == "Researcher"
    assert (await (await client.get("/api/identity", headers=owner.auth)).json())["content"] == "You are Hermes."
    assert hub.hermes.bot is None  # the scope ends with the request
    # A signed change for a bot: `bot=` is inside the path the phone signs, and it lands in that bot.
    path, body = "/api/identity?bot=researcher", json.dumps({"content": "You read everything."}).encode()
    resp = await client.put(path, data=body, headers=owner.signed("PUT", path, body))
    assert resp.status == 200 and hub.hermes.souls["researcher"] == "You read everything."
    assert hub.hermes.souls[None] == "You are Hermes."
    # The same signature doesn't carry over to another bot.
    swapped = await client.put("/api/identity?bot=default", data=body, headers=owner.signed("PUT", path, body))
    assert swapped.status == 403
    assert (await client.get("/api/chats?bot=researcher", headers=member.auth)).status == 403
    assert (await client.get("/api/chats?bot=ghost", headers=owner.auth)).status == 404
    assert (await client.get("/api/chats?bot=../etc", headers=owner.auth)).status == 404
    ws = await client.ws_connect(f"/api/ws?token={owner.token}&bot=ghost")
    await ws.receive()
    assert ws.close_code == 4404


async def test_an_unreadable_bot_list_is_unknown_not_empty(client, hub):
    owner = await pair_phone(client, hub)
    good = hub.bots_state(fresh=True)
    assert good["bots"] and good.get("known", True)

    def broken():
        raise RuntimeError("profiles unreadable")
    hub.bots_provider = broken
    # With a good list on hand, the last one is kept.
    assert hub.bots_state(fresh=True)["bots"] == good["bots"]
    # With none on hand, it says it doesn't know; phones are then sent no list at all and keep their bots.
    hub._bots_cache = None
    assert hub.bots_state(fresh=True) == {"bots": [], "multiplex": False, "reason": "", "known": False}
    ws = await client.ws_connect(f"/api/ws?token={owner.token}")
    hello = await ws.receive_json(timeout=2)
    assert hello["type"] == "hello" and "bots" not in hello
    await ws.close()


async def test_inbox_counts_and_notifications_follow_the_bot(client, hub):
    owner = await pair_phone(client, hub)
    hub.store.ensure_chat("b-researcher", "Researcher", bot="researcher")
    await hub.add_inbox("approval", "b-researcher", "Run a command?", "rm -rf build", {"command": "rm -rf build"}, push=False)
    assert (await (await client.get("/api/inbox", headers=owner.auth)).json())["pending"] == 0
    side = await (await client.get("/api/inbox?bot=researcher", headers=owner.auth)).json()
    assert side["pending"] == 1 and side["items"][0]["chat_id"] == "b-researcher"
    sid = hub.server_id()
    assert hub.chat_path("b-researcher") == f"/chat/{sid}~researcher/b-researcher"
    assert hub.chat_path("general") == f"/chat/{sid}/general"
    note = hub._inbox_notification(hub.store.pending_items()[0])
    assert note["title"].startswith("Researcher · ") and f"server={sid}~researcher" in note["url"]


async def test_making_a_bot_from_the_phone(client, hub):
    owner = await pair_phone(client, hub)
    events = []
    real = hub.broadcast

    async def broadcast(event):
        events.append(event)
        await real(event)
    hub.broadcast = broadcast
    bad = await post_signed(client, owner, "/api/bots", {"name": "Not OK!", "title": "X", "persona": ""})
    assert bad.status == 400
    taken = await post_signed(client, owner, "/api/bots", {"name": "researcher", "title": "Again", "persona": ""})
    assert taken.status == 409
    hub.bot_start_wait = 0  # don't wait for Hermes to start an adapter that this test never will
    real_create = hub.hermes.create_bot

    def create_and_serve(name, title, persona, description=""):
        made = real_create(name, title, persona, description)
        if name == "chef":  # Hermes serves it straight away (it serves every profile)
            hub.roster.append({"name": "chef", "title": "Chef", "description": "", "served": True})
        return made
    hub.hermes.create_bot = create_and_serve
    resp = await post_signed(client, owner, "/api/bots", {"name": "chef", "title": "Chef", "persona": "You cook.",
                                                         "idempotency_key": "b1"})
    assert resp.status == 202
    job_id = (await resp.json())["job"]["id"]
    for _ in range(100):
        job = hub.store.get_job(job_id)
        if job["state"] != "running":
            break
        await asyncio.sleep(0.01)
    assert job["state"] == "succeeded" and job["detail"]["message"] == "Chef is ready." and not job["detail"]["needs_restart"]
    assert hub.hermes.made == [("chef", "Chef", "You cook.")]
    assert any(e["type"] == "system.bots" and any(b["name"] == "chef" for b in e["bots"]) for e in events)
    # Not served yet (Hermes isn't serving every profile): it's made, and the phone is told to restart.
    resp = await post_signed(client, owner, "/api/bots", {"name": "scout", "title": "Scout", "persona": ""})
    job_id = (await resp.json())["job"]["id"]
    for _ in range(100):
        job = hub.store.get_job(job_id)
        if job["state"] != "running":
            break
        await asyncio.sleep(0.01)
    assert job["detail"]["needs_restart"] and "restart the server" in job["detail"]["message"]
    refused = await post_signed(client, owner, "/api/bots", {"name": "bad", "title": "Bad", "persona": ""})
    job_id = (await refused.json())["job"]["id"]
    for _ in range(100):
        job = hub.store.get_job(job_id)
        if job["state"] != "running":
            break
        await asyncio.sleep(0.01)
    assert job["state"] == "failed" and "can't be 'bad'" in job["detail"]["message"]
    listing = await (await client.get("/api/bots", headers=owner.auth)).json()
    assert listing["multiplex"] is True and [b["name"] for b in listing["bots"]] == ["researcher", "chef"]
    assert hub.features()["bots"] is True


async def test_renaming_and_deleting_a_bot(client, hub):
    owner = await pair_phone(client, hub)
    hub.store.ensure_chat("b-researcher", "Researcher", bot="researcher")
    other = hub.store.create_chat("Notes", bot="researcher")
    body = json.dumps({"title": "Scholar"}).encode()
    path = "/api/bots/researcher"
    resp = await client.patch(path, data=body, headers=owner.signed("PATCH", path, body))
    assert resp.status == 200 and hub.hermes.renamed == (None, "researcher", "Scholar")  # done as the main bot
    assert (await client.patch("/api/bots/ghost", data=body, headers=owner.signed("PATCH", "/api/bots/ghost", body))).status == 404
    resp = await client.delete(path, headers=owner.signed("DELETE", path))
    assert resp.status == 200 and hub.hermes.deleted == (None, "researcher")
    # Its chats here go with it; the main bot's stay.
    assert hub.store.get_chat("b-researcher") is None and hub.store.get_chat(other["id"]) is None
    assert hub.store.get_chat("general") is not None
    assert {a["action"] for a in hub.store.list_audit(limit=5)} >= {"bot.rename", "bot.delete"}


# -- the adapter routes a bot's chat to its profile ----------------------------------------------


def _serve(adapter, **bots):
    """Hermes's registry of per-profile adapters, which the main adapter reads to find a bot's adapter."""
    runner = getattr(adapter, "gateway_runner", None) or SimpleNamespace()
    runner.adapters = {"winglet": adapter}
    runner._profile_adapters = {name: {"winglet": bot} for name, bot in bots.items()}
    adapter.gateway_runner = runner
    for bot in bots.values():  # Hermes hands every adapter it builds the same runner
        bot.gateway_runner = runner


def _bot_adapter(adapter, profile):
    """What Hermes builds for a served profile: another adapter that stamps that profile on every source."""
    other = adapter.module.WingletAdapter.__new__(adapter.module.WingletAdapter)
    other.name = "Winglet"
    other._hermes_profile_name = profile
    other._hub = adapter._hub
    other.handled = []
    other.build_source = lambda **kw: SimpleNamespace(profile=profile, **kw)

    async def handle_message(event):
        other.handled.append(event)

    other.handle_message = handle_message
    return other


async def test_a_bots_chat_goes_through_its_own_adapter_and_says_so_when_it_has_none(adapter, monkeypatch):  # noqa: F811
    store = adapter._hub.store
    store.ensure_chat("b-researcher", "Researcher", bot="researcher")
    _serve(adapter)
    device = {"id": "d", "name": "Pixel"}
    # Hermes has built no adapter for the profile: the main bot must not answer in its place.
    await adapter._on_user_message(store.get_chat("b-researcher"), "hi", device, {"id": "m0"})
    assert adapter.handled == []
    assert "isn't running yet" in store.list_messages("b-researcher")[-1]["text"]
    # Hermes built one: the turn goes through it, so Hermes binds the bot's profile. Winglet stamps nothing itself.
    bot = _bot_adapter(adapter, "researcher")
    _serve(adapter, researcher=bot)
    await adapter._on_user_message(store.get_chat("b-researcher"), "hi", device, {"id": "m1"})
    assert adapter.handled == [] and len(bot.handled) == 1 and bot.handled[0].source.profile == "researcher"
    # The bot's own adapter receiving the message handles it itself (no hand-off loop).
    await bot._on_user_message(store.get_chat("b-researcher"), "again", device, {"id": "m2"})
    assert len(bot.handled) == 2
    # The main chat stays with the main adapter and carries no profile.
    await adapter._on_user_message(store.get_chat("general") or {"id": "general", "title": "General"}, "hi", device, {"id": "m3"})
    assert len(adapter.handled) == 1 and not hasattr(adapter.handled[-1].source, "profile") and len(bot.handled) == 2
    monkeypatch.setattr(adapter.module.hermes_api, "list_bots", lambda: [
        {"name": "researcher", "title": "Researcher", "description": ""}, {"name": "idle", "title": "Idle", "description": ""}])
    monkeypatch.setattr(adapter.module.hermes_api, "multiplex_state",
                        lambda runner: {"multiplex": True, "served": ["default", "researcher"], "reason": ""})
    served = {b["name"]: b["served"] for b in adapter._bots_state()["bots"]}
    assert served == {"researcher": True, "idle": False}


async def test_reconnecting_mcp_reloads_the_bot_it_was_asked_for(adapter, aiohttp_client, monkeypatch):  # noqa: F811
    """Phone → hub → adapter → Hermes's own /reload-mcp, which reloads the profile its message is routed to."""
    hub = adapter._hub
    hub.hermes = adapter.module.hermes_api
    hub.bots_provider = lambda: {"bots": [{"name": "researcher", "title": "Researcher", "description": "",
                                           "served": True}], "multiplex": True, "reason": ""}
    hub.reload_mcp = adapter._reload_mcp
    reloaded = []

    async def execute_mcp_reload(event):
        reloaded.append(event)
        return "MCP servers reloaded"
    adapter.gateway_runner = SimpleNamespace(_execute_mcp_reload=execute_mcp_reload)
    # Hermes built an adapter for the profile; its sources carry the profile, so the reload is routed there.
    _serve(adapter, researcher=_bot_adapter(adapter, "researcher"))
    client = await aiohttp_client(hub.build_app())
    owner = await pair_phone(client, hub)

    resp = await post_signed(client, owner, "/api/mcp/reload?bot=researcher", {})
    assert resp.status == 200 and (await resp.json())["message"] == "MCP servers reloaded"
    source = reloaded[-1].source
    assert reloaded[-1].text == "/reload-mcp" and source.profile == "researcher" and source.chat_id == "b-researcher"
    assert hub.store.get_chat("b-researcher")["bot"] == "researcher"  # its main chat gets the "tools changed" note
    # The main bot's stays the main bot's.
    assert (await post_signed(client, owner, "/api/mcp/reload", {})).status == 200
    assert reloaded[-1].source.chat_id == "general" and not hasattr(reloaded[-1].source, "profile")
    # A bot the gateway doesn't serve yet: say so, and never reload the main bot instead.
    _serve(adapter)
    resp = await post_signed(client, owner, "/api/mcp/reload?bot=researcher", {})
    assert resp.status == 400 and "isn't running yet" in (await resp.json())["error"] and len(reloaded) == 2


async def test_dashboard_routes_get_the_bots_profile_when_they_take_one(monkeypatch):
    import contextlib
    from plugin import hermes_api as h
    monkeypatch.setattr(h, "_bot_scope", lambda name: contextlib.nullcontext())  # the scope itself is Hermes's
    got = []

    async def install(body, profile=None):
        got.append(profile)
        return {"ok": True, "name": "skills-install-x"}

    async def plain(body):
        got.append("plain")
        return {}
    token = h.set_bot("researcher")
    try:
        await h._route(install, "x")
        await h._route(plain, "x")
    finally:
        h.reset_bot(token)
    await h._route(install, "x")
    assert got == ["researcher", "plain", None]


# -- through Hermes's own profile code ------------------------------------------------------------

needs_hermes = pytest.mark.skipif(importlib.util.find_spec("tui_gateway") is None
                                  or importlib.util.find_spec("hermes_cli") is None,
                                  reason="needs Hermes Agent installed")


@needs_hermes
def test_a_bot_made_here_is_a_hermes_profile_with_its_own_persona(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    (home / "config.yaml").write_text("model:\n  provider: anthropic\n  default: claude-x\n")
    (home / ".env").write_text("ANTHROPIC_API_KEY=sk-test\nTELEGRAM_BOT_TOKEN=123\n")
    (home / "SOUL.md").write_text("You are Hermes.")
    from plugin import hermes_api as h
    assert h.bots_available() and h.list_bots() == []
    made = h.create_bot("chef", "Chef", "You are Chef. You plan meals.", "Plans meals")
    assert made == {"name": "chef", "title": "Chef", "description": "Plans meals"}
    assert h.list_bots() == [made]
    profile = home / "profiles" / "chef"
    # Hermes serves a bot in this app through a Winglet adapter of its own, built only for a profile that has the
    # plugin and the platform enabled: a new bot is set up that way, with the one installed plugin copy.
    import yaml
    chef_cfg = yaml.safe_load((profile / "config.yaml").read_text())
    assert chef_cfg["platforms"]["winglet"]["enabled"] is True and chef_cfg["plugins"]["enabled"] == ["winglet"]
    assert (profile / "plugins" / "winglet").resolve() == Path(h.__file__).resolve().parent
    env = (profile / ".env").read_text()
    assert "ANTHROPIC_API_KEY=sk-test" in env and "TELEGRAM_BOT_TOKEN" not in env  # keys yes, chat tokens no
    from tools.bot_mode_probe import is_bot_mode_managed
    assert is_bot_mode_managed(str(home))  # a teammate of the other bots, as in Hermes Desktop
    # Hermes calls made for the bot run as its profile, and only for as long as asked.
    token = h.set_bot("chef")
    try:
        assert h.read_persona()["content"] == "You are Chef. You plan meals."
    finally:
        h.reset_bot(token)
    assert h.read_persona()["content"] == "You are Hermes."
    with pytest.raises(h.HermesRefused):
        h.create_bot("chef", "Chef again", "")
    assert h.rename_bot("chef", "Head Chef")["title"] == "Head Chef"
    assert h.list_bots()[0]["title"] == "Head Chef" and h._bot_meta("chef")["created"]  # its other settings stay
    h.delete_bot("chef")
    assert h.list_bots() == [] and not profile.exists()
    with pytest.raises(h.HermesRefused):
        h.delete_bot("chef")


def _hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    (home / "config.yaml").write_text("model:\n  provider: anthropic\n  default: claude-x\n")
    (home / ".env").write_text("ANTHROPIC_API_KEY=sk-test\n")
    (home / "SOUL.md").write_text("You are Hermes.")
    return home


class FakeGateway:
    """Stands in for the running gateway's control socket: records each ask, and what the profile looked like when
    it was made. `answers` is what it replies, one per ask (the last one repeats)."""

    def __init__(self, profile, answers):
        self.profile, self.answers, self.asks = profile, list(answers), []

    def __call__(self, home, verb, *, params=None, timeout=30.0):
        import yaml
        link = self.profile / "plugins" / "winglet"
        cfg = yaml.safe_load((self.profile / "config.yaml").read_text()) if (self.profile / "config.yaml").exists() else {}
        self.asks.append({"home": Path(home), "verb": verb, "params": params,
                          "linked": link.exists(), "plugin_enabled": "winglet" in ((cfg.get("plugins") or {}).get("enabled") or []),
                          "platform_enabled": ((cfg.get("platforms") or {}).get("winglet") or {}).get("enabled") is True})
        return self.answers[min(len(self.asks), len(self.answers)) - 1]


@needs_hermes
def test_a_new_bot_tells_the_running_gateway_to_look_again_once_winglet_is_set_up_in_it(tmp_path, monkeypatch):
    """Hermes's gateway looks at a profile the moment `profiles.create` returns, and it looks at its plugins only
    once: it reads the profile *before* Winglet's symlink and config are written, never rescans, and so can never
    start the bot's Winglet adapter (its retry loop only re-arms plugins that were seen). Writing the files first is
    impossible (Hermes publishes the profile and notifies the gateway inside `profiles.create`), so after writing
    them the bot must ask the gateway to rediscover that profile's plugins."""
    home = _hermes_home(tmp_path, monkeypatch)
    from gateway import control_socket
    from plugin import hermes_api as h
    gateway = FakeGateway(home / "profiles" / "chef", [{"reloaded": True, "adapters_rewired": 0}])
    monkeypatch.setattr(control_socket, "query_gateway_control", gateway)
    h.create_bot("chef", "Chef", "You are Chef.")
    assert len(gateway.asks) == 1, gateway.asks
    ask = gateway.asks[0]
    assert ask["verb"] == "reload-plugins" and ask["home"].resolve() == home.resolve()
    assert Path(ask["params"]["home"]).resolve() == (home / "profiles" / "chef").resolve()
    # The point of the ordering: by the time the gateway rescans, the bot is fully set up for Winglet.
    assert ask["linked"] and ask["plugin_enabled"] and ask["platform_enabled"]


@needs_hermes
def test_a_gateway_that_hasnt_taken_the_profile_in_yet_is_asked_again(tmp_path, monkeypatch):
    home = _hermes_home(tmp_path, monkeypatch)
    from gateway import control_socket
    from plugin import hermes_api as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    not_yet = {"reloaded": False, "error": "home is not served by this gateway"}
    gateway = FakeGateway(home / "profiles" / "chef", [not_yet, not_yet, {"reloaded": True}])
    monkeypatch.setattr(control_socket, "query_gateway_control", gateway)
    h.create_bot("chef", "Chef", "You are Chef.")
    assert len(gateway.asks) == 3


@needs_hermes
def test_no_gateway_or_one_that_never_answers_still_makes_the_bot(tmp_path, monkeypatch, caplog):
    home = _hermes_home(tmp_path, monkeypatch)
    from gateway import control_socket
    from plugin import hermes_api as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    gateway = FakeGateway(home / "profiles" / "chef", [None])  # no socket, or a gateway too old for the verb
    monkeypatch.setattr(control_socket, "query_gateway_control", gateway)
    made = h.create_bot("chef", "Chef", "You are Chef.")
    assert made["name"] == "chef" and len(gateway.asks) == 1  # nobody there: no point asking again
    refused = FakeGateway(home / "profiles" / "cook", [{"reloaded": False, "error": "home is not served by this gateway"}])
    monkeypatch.setattr(control_socket, "query_gateway_control", refused)
    with caplog.at_level("WARNING"):
        assert h.create_bot("cook", "Cook", "You are Cook.")["name"] == "cook"
    assert 1 < len(refused.asks) <= h.GATEWAY_RESCAN_TRIES  # it gives up, and says what to do
    assert "restart" in caplog.text.lower() and "cook" in caplog.text


@needs_hermes
def test_a_gateway_that_blows_up_does_not_stop_the_bot_being_made(tmp_path, monkeypatch):
    home = _hermes_home(tmp_path, monkeypatch)
    from gateway import control_socket
    from plugin import hermes_api as h

    def explode(*a, **k):
        raise RuntimeError("socket on fire")
    monkeypatch.setattr(control_socket, "query_gateway_control", explode)
    assert h.create_bot("chef", "Chef", "You are Chef.")["name"] == "chef"
    assert (home / "profiles" / "chef" / "plugins" / "winglet").exists()


@needs_hermes
def test_no_rescan_is_asked_for_when_winglet_could_not_be_enabled(tmp_path, monkeypatch):
    home = _hermes_home(tmp_path, monkeypatch)
    from gateway import control_socket
    from plugin import hermes_api as h
    gateway = FakeGateway(home / "profiles" / "chef", [{"reloaded": True}])
    monkeypatch.setattr(control_socket, "query_gateway_control", gateway)

    def refuse(name):
        raise OSError("read-only")
    monkeypatch.setattr(h, "_enable_winglet_for", refuse)
    assert h.create_bot("chef", "Chef", "You are Chef.")["name"] == "chef"
    assert gateway.asks == []  # nothing changed in the profile, so nothing for the gateway to see


async def test_the_server_says_whether_bots_can_ask_each_other(hub):
    assert hub.features()["bot_teamwork"] is False  # nothing wired: off
    hub.teamwork_ok = lambda: True
    assert hub.features()["bot_teamwork"] is True
    hub.teamwork_ok = lambda: False
    assert hub.features()["bot_teamwork"] is False
    def broken():
        raise RuntimeError("no")
    hub.teamwork_ok = broken
    assert hub.features()["bot_teamwork"] is False  # an error means off, never a crash


async def test_a_failed_bot_list_refresh_is_logged_and_the_task_is_kept(hub, caplog, monkeypatch):
    import logging
    seen = []

    async def broken_broadcast(event, *a, **k):
        seen.append(event["type"])
        raise RuntimeError("socket table changed")

    monkeypatch.setattr(hub, "broadcast", broken_broadcast)
    with caplog.at_level(logging.WARNING, logger="plugin.hub"):
        task = hub.bots_changed_soon()
        assert task in hub._tasks  # referenced, so it cannot be collected mid-run
        await task  # does not raise: nobody retrieves this task's exception in production
    assert seen == ["system.bots"]
    assert any("bot list changed" in r.getMessage() and r.exc_info for r in caplog.records)
    await asyncio.sleep(0)
    assert task not in hub._tasks  # and let go again when done


async def test_a_good_bot_list_refresh_still_reaches_the_phones(client, hub):
    owner = await pair_phone(client, hub)
    ws, _ = await hello(client, owner)
    hub.roster.append({"name": "writer", "title": "Writer", "description": "", "served": True})
    await hub.bots_changed_soon()
    event = await ws.receive_json(timeout=2)
    assert event["type"] == "system.bots" and {b["name"] for b in event["bots"]} >= {"researcher", "writer"}
    await ws.close()
