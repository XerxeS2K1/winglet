"""Unread replies: one read mark per chat, shared by every device that can see it."""
from __future__ import annotations

import pytest

from plugin.hub import Hub
from plugin.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data.db")
    yield s
    s.close()


@pytest.fixture
def hub(store, tmp_path):
    store.ensure_chat("general", "General")
    return Hub(store, web_root=tmp_path / "web", media_dir=tmp_path / "media")


@pytest.fixture
async def client(aiohttp_client, hub):
    return await aiohttp_client(hub.build_app())


async def pair(client, hub, name="Pixel"):
    """A verified owner device, as one that has been through the pairing check."""
    _device, token = hub.store.add_device(name, "android", role="owner", verified=True)
    return _bearer(token)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def _chat(client, auth, chat_id="general"):
    chats = (await (await client.get("/api/chats", headers=auth)).json())["chats"]
    return next(c for c in chats if c["id"] == chat_id)


async def _read(client, auth, position, chat_id="general"):
    return await client.post(f"/api/chats/{chat_id}/read", json={"position": position}, headers=auth)


async def test_a_new_chat_starts_read(client, hub):
    auth = await pair(client, hub)
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == 0 and chat["read_pos"] == 0


async def test_a_chat_with_history_from_before_the_feature_starts_read(tmp_path):
    """The real old-database check: a pre-feature chats table with a bot reply in it gains the columns at 0, so nothing
    lights up after the update (the same file also proves the columns are added: test_the_columns_are_added...)."""
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'chat',"
                     "created_at REAL NOT NULL, updated_at REAL NOT NULL, preview TEXT NOT NULL DEFAULT '');"
                     "INSERT INTO chats (id, title, created_at, updated_at, preview) VALUES ('old', 'Old', 1, 1, 'an old reply');")
    db.commit(); db.close()
    store = Store(path)
    try:
        chat = store.get_chat("old")
        assert chat["reply_pos"] == 0 == chat["read_pos"]
        assert chat["preview"] == "an old reply", "the old row survived the migration intact"
    finally:
        store.close()


async def test_a_finished_bot_reply_makes_the_chat_unread_and_reading_clears_it(client, hub):
    auth = await pair(client, hub)
    reply = await hub.post_message("general", "Done.")
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == reply["position"] > chat["read_pos"]
    resp = await _read(client, auth, reply["position"])
    assert resp.status == 200
    body = await resp.json()
    assert body["moved"] is True and body["chat"]["read_pos"] == reply["position"]
    assert (await _chat(client, auth))["read_pos"] == reply["position"]


async def test_your_own_messages_status_lines_and_silent_posts_are_not_unread(client, hub):
    await pair(client, hub)
    await hub.post_message("general", "hello", role="user")
    await hub.post_message("general", "Context at 80%", meta={"status_key": "ctx"})
    await hub.post_message("general", "quiet", push=False)
    await hub.post_message("general", "busy", status="streaming")
    assert hub.store.get_chat("general")["reply_pos"] == 0


async def test_a_streamed_reply_counts_once_it_is_finished(client, hub):
    await pair(client, hub)
    streaming = await hub.post_message("general", "wor", status="streaming")
    await hub.edit_message(streaming["id"], "working", final=False)
    assert hub.store.get_chat("general")["reply_pos"] == 0
    await hub.edit_message(streaming["id"], "worked", final=True)
    assert hub.store.get_chat("general")["reply_pos"] == streaming["position"]


async def test_the_mark_only_moves_forward_and_never_past_the_newest_reply(client, hub):
    auth = await pair(client, hub)
    first = await hub.post_message("general", "one")
    second = await hub.post_message("general", "two")
    await _read(client, auth, second["position"])
    back = await (await _read(client, auth, first["position"])).json()
    assert back["moved"] is False and back["chat"]["read_pos"] == second["position"]
    await _read(client, auth, 10**9)
    assert hub.store.get_chat("general")["read_pos"] == second["position"]
    third = await hub.post_message("general", "three")
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == third["position"] > chat["read_pos"], "a later reply is unread again"


async def test_reading_does_not_reorder_the_chat_list(client, hub):
    auth = await pair(client, hub)
    reply = await hub.post_message("general", "x")
    before = hub.store.get_chat("general")["updated_at"]
    await _read(client, auth, reply["position"])
    assert hub.store.get_chat("general")["updated_at"] == before


@pytest.mark.parametrize("bad", [-1, 1.5, "7", True, None, [1]])
async def test_a_bad_position_is_refused(client, hub, bad):
    auth = await pair(client, hub)
    await hub.post_message("general", "x")
    assert (await _read(client, auth, bad)).status == 400


async def test_a_member_cannot_mark_a_chat_it_cannot_see(client, hub):
    await pair(client, hub)
    reply = await hub.post_message("general", "x")
    _member, token = hub.store.add_device("Reader", "test", role="member", verified=True)
    assert (await _read(client, _bearer(token), reply["position"])).status == 404
    assert hub.store.get_chat("general")["read_pos"] == 0
    assert (await _read(client, _bearer(token), 1, chat_id="no-such-chat")).status == 404


async def test_marking_read_is_sent_to_a_live_socket_with_the_whole_chat(client, hub):
    auth = await pair(client, hub)
    reply = await hub.post_message("general", "x")
    sent = []
    original = hub._deliver_in_order

    async def spy(ticket, items):
        sent.extend(event for event, _scope, _x in items)
        return await original(ticket, items)

    hub._deliver_in_order = spy
    await _read(client, auth, reply["position"])
    updates = [e for e in sent if e["type"] == "chat.update"]
    assert updates and updates[-1]["chat"]["read_pos"] == reply["position"]
    assert updates[-1]["chat"]["reply_pos"] == reply["position"]


async def test_the_visibility_rule_that_filters_the_read_update_per_device(client, hub):
    """Rule only: owner devices see the chat update, a member who does not own the chat does not. This calls the
    per-device filter directly; it does not open two sockets, so real two-device delivery is not tested here."""
    await pair(client, hub)
    other_owner, _t = hub.store.add_device("Browser", "web", role="owner", verified=True)
    member, _t2 = hub.store.add_device("Reader", "test", role="member", verified=True)
    event = {"type": "chat.update", "chat": {"id": "general", "bot": None, "owner_device": None}}
    assert hub._event_visible(other_owner, event) is True
    assert hub._event_visible(member, event) is False


async def test_a_member_can_mark_read_in_their_own_chat(client, hub):
    member, token = hub.store.add_device("Reader", "test", role="member", verified=True)
    chat = hub.store.create_chat("Mine", owner_device=member["id"])
    reply = await hub.post_message(chat["id"], "hi")
    resp = await _read(client, _bearer(token), reply["position"], chat_id=chat["id"])
    assert resp.status == 200 and (await resp.json())["chat"]["read_pos"] == reply["position"]


async def test_the_columns_are_added_to_an_old_database(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'chat',"
                     "created_at REAL NOT NULL, updated_at REAL NOT NULL, preview TEXT NOT NULL DEFAULT '');"
                     "INSERT INTO chats (id, title, created_at, updated_at) VALUES ('old', 'Old', 1, 1);")
    db.commit(); db.close()
    store = Store(path)
    try:
        chat = store.get_chat("old")
        assert chat["reply_pos"] == 0 and chat["read_pos"] == 0
    finally:
        store.close()


@pytest.mark.parametrize("failed", [False, True])
async def test_a_notifying_handoff_result_is_an_unread_reply(client, hub, failed):
    await pair(client, hub)
    hub.store.register_handoff("d1", "general", "default", "Helper", "do it", 60)
    row = hub.store.finish_handoff("d1", "the answer", failed, notify=True)
    assert row is not None and row["role"] == "bot"
    assert hub.store.get_chat("general")["reply_pos"] == row["position"] > 0


async def test_a_quiet_handoff_notice_is_not_unread(client, hub):
    await pair(client, hub)
    hub.store.register_handoff("d2", "general", "default", "Helper", "do it", 60)
    hub.store.finish_handoff("d2", "x", False, notify=False)
    assert hub.store.get_chat("general")["reply_pos"] == 0


async def test_deleting_the_newest_reply_falls_back_to_the_one_before(client, hub):
    auth = await pair(client, hub)
    first = await hub.post_message("general", "one")
    second = await hub.post_message("general", "two")
    await _read(client, auth, first["position"])
    assert await hub.delete_message(second["id"]) is True
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == chat["read_pos"] == first["position"], "nothing is unread for a reply that is gone"


async def test_a_reply_that_reuses_a_deleted_position_is_still_unread(client, hub):
    """Positions are row ids: a regenerated reply lands on the number the deleted one had."""
    auth = await pair(client, hub)
    reply = await hub.post_message("general", "old answer")
    await _read(client, auth, reply["position"])
    await hub.delete_message(reply["id"])
    again = await hub.post_message("general", "new answer")
    assert again["position"] == reply["position"], "this test only means something if the number was reused"
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == again["position"] > chat["read_pos"]


async def test_deleting_the_newest_reply_keeps_an_older_unread_one_unread(client, hub):
    auth = await pair(client, hub)
    first = await hub.post_message("general", "one")
    second = await hub.post_message("general", "two")
    await hub.delete_message(second["id"])
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == first["position"] > chat["read_pos"] == 0


async def test_deleting_an_older_message_keeps_a_newer_reply_unread(client, hub):
    auth = await pair(client, hub)
    first = await hub.post_message("general", "one")
    second = await hub.post_message("general", "two")
    await hub.delete_message(first["id"])
    chat = await _chat(client, auth)
    assert chat["reply_pos"] == second["position"] > chat["read_pos"]
