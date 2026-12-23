"""Unread replies: the awkward orders production really produces (hand-offs, edits, hidden rows, deletes)."""
from __future__ import annotations

import pytest

from plugin.hub import Hub
from plugin.store import Store, counts_as_reply


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data.db")
    s.ensure_chat("general", "General")
    yield s
    s.close()


@pytest.fixture
def hub(store, tmp_path):
    return Hub(store, web_root=tmp_path / "web", media_dir=tmp_path / "media")


def _marks(store, chat_id="general"):
    chat = store.get_chat(chat_id)
    return chat["reply_pos"], chat["read_pos"]


def _asked_then_answered_and_read(store, delivery="d1"):
    """The production order: hand-off note first, the bot's own reply after it, the reader catches up."""
    store.register_handoff(delivery, "general", "default", "Helper", "do it", 60)
    notes = store.begin_handoff_notes(delivery, "Me")
    assert notes, "the hand-off note must exist for this order to mean anything"
    reply = store.add_message("general", "bot", "I asked Helper.")
    store.note_reply("general", reply["position"])
    store.mark_read("general", reply["position"])
    return reply


@pytest.mark.parametrize("failed", [False, True])
def test_a_handoff_answer_behind_the_read_mark_is_unread(store, failed):
    reply = _asked_then_answered_and_read(store)
    assert _marks(store) == (reply["position"], reply["position"])
    row = store.finish_handoff("d1", "the answer", failed, notify=True)
    assert row["position"] < reply["position"], "the rewritten row sits behind the bot's later reply"
    reply_pos, read_pos = _marks(store)
    assert reply_pos == reply["position"] and read_pos < row["position"], "the answer is unread again"
    assert store.mark_read("general", reply_pos) is True and _marks(store) == (reply_pos, reply_pos)


def test_a_handoff_answer_when_the_reader_has_not_caught_up_leaves_the_mark_alone(store):
    store.register_handoff("d1", "general", "default", "Helper", "do it", 60)
    store.begin_handoff_notes("d1", "Me")
    reply = store.add_message("general", "bot", "I asked Helper.")
    store.note_reply("general", reply["position"])
    store.finish_handoff("d1", "answer", False, notify=True)
    assert _marks(store) == (reply["position"], 0)


def test_a_quiet_handoff_result_changes_no_marks(store):
    reply = _asked_then_answered_and_read(store)
    store.finish_handoff("d1", "x", False, notify=False)
    assert _marks(store) == (reply["position"], reply["position"])


async def test_editing_an_older_reply_does_not_rewind_the_marks(hub):
    old = await hub.post_message("general", "old")
    new = await hub.post_message("general", "new")
    await hub.edit_message(old["id"], "old, edited", final=True)
    assert _marks(hub.store)[0] == new["position"]


async def test_deleting_the_newest_reply_skips_rows_that_never_notify(hub):
    real = await hub.post_message("general", "real")
    await hub.post_message("general", "tool noise", meta={"hidden": True})
    await hub.post_message("general", "quiet", meta={"notify": False})
    newest = await hub.post_message("general", "newest")
    assert await hub.delete_message(newest["id"]) is True
    assert _marks(hub.store)[0] == real["position"], "falls back to a reply the reader could see, not a hidden row"


async def test_a_chat_with_only_hidden_rows_left_reads_as_read(hub):
    await hub.post_message("general", "tool noise", meta={"hidden": True})
    only = await hub.post_message("general", "only")
    await hub.delete_message(only["id"])
    assert _marks(hub.store) == (0, 0)


async def test_an_empty_bot_reply_is_not_unread(hub):
    await hub.post_message("general", "   ")
    assert _marks(hub.store) == (0, 0)


async def test_deleting_a_reply_broadcasts_the_lowered_marks(hub):
    first = await hub.post_message("general", "one")
    second = await hub.post_message("general", "two")
    sent = []
    original = hub._deliver_in_order

    async def spy(ticket, items):
        sent.extend(event for event, _scope, _x in items)
        return await original(ticket, items)

    hub._deliver_in_order = spy
    await hub.delete_message(second["id"])
    updates = [e for e in sent if e["type"] == "chat.update"]
    assert updates, "devices are told the chat changed"
    assert updates[-1]["chat"]["reply_pos"] == first["position"]


async def test_a_handoff_answer_broadcasts_the_lowered_mark_through_the_real_service(hub):
    """The completion goes out through HandoffService.finish_failed: the chat.update it publishes carries the marks."""
    store = hub.store
    reply = _asked_then_answered_and_read(store)
    sent = []
    original = hub._deliver_in_order

    async def spy(ticket, items):
        sent.extend(event for event, _scope, _x in items)
        return await original(ticket, items)

    hub._deliver_in_order = spy
    row = await hub.handoffs.finish_failed("d1", "it did not work")
    assert row is not None
    updates = [e for e in sent if e["type"] == "chat.update"]
    assert updates, "devices are told the chat changed"
    assert updates[-1]["chat"]["reply_pos"] == reply["position"]
    assert updates[-1]["chat"]["read_pos"] < row["position"], "and the reader's mark is behind the new answer"


def test_a_blank_handoff_answer_still_leaves_a_visible_notice_that_is_unread(store):
    """The row holds a generic notice, never the answer, so a blank answer still tells the reader something."""
    store.register_handoff("d1", "general", "default", "Helper", "do it", 60)
    store.begin_handoff_notes("d1", "Me")
    row = store.finish_handoff("d1", "   ", False, notify=True)
    assert row is not None and row["text"].strip(), "the notice has text"
    assert counts_as_reply(row)
    assert _marks(store) == (row["position"], 0)


def test_a_reply_cut_off_by_a_restart_becomes_unread(store):
    streaming = store.add_message("general", "bot", "half an ans", status="streaming")
    assert _marks(store) == (0, 0), "a streaming row is not a finished reply"
    assert store.settle_interrupted_streams() == 1
    assert _marks(store) == (streaming["position"], 0)


def test_a_cut_off_stream_with_no_text_is_removed_and_not_unread(store):
    store.add_message("general", "bot", "", status="streaming")
    assert store.settle_interrupted_streams() == 1
    assert _marks(store) == (0, 0)


def test_push_and_unread_share_one_rule(hub):
    import itertools
    from plugin.store import counts_as_reply
    metas = [{}, {"notify": False}, {"hidden": True}, {"picker": True}, {"attachments": [{"x": 1}]}, {"routine": True}]
    for role, status, text, meta in itertools.product(("bot", "user", "system"), ("final", "streaming"), ("", "hi"), metas):
        message = {"role": role, "status": status, "text": text, "meta": meta}
        assert hub._notifiable(message) is counts_as_reply(message), message
