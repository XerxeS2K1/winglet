"""Real Hermes approval hand-off: Hermes' own turn runner and base send method call Winglet's production adapter.

Nothing in the chain is copied or rebuilt from source text: ``TurnRunner._render_approval_sync`` (the sender of every
approval card), ``BasePlatformAdapter.send_exec_approval`` and ``ExecApprovalPrompt`` come from the installed Hermes,
and the adapter is the real ``WingletAdapter`` class on that real base. Only the run context a gateway would build
(chat, session, loop scheduling) and the pending-approval list are doubled. No model, gateway or phone is involved.

It skips only when no Hermes with the 1.1 approval layout is importable (plain CI, older Hermes). Every other
Hermes-free case of the hand-off is covered by test_adapter_approvals.
"""

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from plugin import bridge
from plugin.hub import Hub
from plugin.store import Store

pytest.importorskip("persistence_assembly", reason="the approval layout this test drives arrived in Hermes 1.1")
turn_runner = pytest.importorskip("gateway.run_turn_runner")
base_module = pytest.importorskip("gateway.platforms.base")
actor = pytest.importorskip("gateway.approval_actor")


@pytest.fixture
def real_adapter(tmp_path):
    from plugin.adapter import WingletAdapter
    assert WingletAdapter.__mro__[1] is base_module.BasePlatformAdapter, "the adapter is not on the real Hermes base"
    instance = WingletAdapter.__new__(WingletAdapter)
    store = Store(tmp_path / "adapter.db")
    instance.platform = SimpleNamespace(value="winglet")  # what the real base reads for ``name``
    instance._hub = Hub(store)
    instance.pause_typing_for_chat = lambda chat: None
    yield instance
    for task in list(instance._hub._push_tasks.values()):
        task.cancel()
    store.close()


def make_runner(adapter, loop):
    ctx = SimpleNamespace(_status_adapter=adapter, _status_chat_id="general", session_key="s1",
                          _status_thread_metadata={"thread_id": "t1"})
    runner = SimpleNamespace(_ctx=ctx, _close_native_stream_boundary=lambda *args: None, _approval_owner=None,
                             _schedule=lambda coroutine, *args: asyncio.run_coroutine_threadsafe(coroutine, loop))
    runner._render_approval_sync = lambda data, **kw: turn_runner.TurnRunner._render_approval_sync(runner, data, **kw)
    return runner


def notify(runner, data):
    return asyncio.to_thread(turn_runner.TurnRunner._approval_notify_sync, runner, data)


@pytest.fixture
def two_queued(monkeypatch):
    monkeypatch.setattr(bridge, "queued_approvals", lambda session:
                        [{"request_id": "a", "command": "echo secret"}, {"request_id": "b", "command": "echo secret"}])


async def test_actual_hermes_notifier_and_base_prompt_handoff(real_adapter, two_queued):
    runner = make_runner(real_adapter, asyncio.get_running_loop())
    key = "sk-abcdefghijklmnopqrstuvwxyz123456"
    await notify(runner, {"request_id": "b", "command": f"export OPENAI_API_KEY={key}", "description": "Inspect"})
    cards = real_adapter._hub.store.pending_items("approval")
    assert [c["payload"]["request_id"] for c in cards] == ["b"]
    assert key not in cards[0]["payload"]["command"], "Hermes redacts the command before Winglet sees it"
    assert "OPENAI_API_KEY" in cards[0]["payload"]["command"]
    assert runner._ctx._status_thread_metadata == {"thread_id": "t1"}

    # Hermes takes its typed fallback when Winglet cannot validate the request ID it was given.
    await notify(runner, {"request_id": "withdrawn", "command": "echo hi", "description": "Inspect"})
    assert real_adapter._hub.store.pending_count() == 1
    assert "approve" in real_adapter._hub.store.list_messages("general")[-1]["text"].lower()


async def test_a_card_in_a_shared_chat_or_room_still_arrives_when_hermes_names_the_audience(real_adapter, two_queued, monkeypatch):
    """Hermes 1.1 passes ``audience=`` (who may answer) for requests raised in shared chats. Before the override
    accepted it, the call raised TypeError and the phone never got the card."""
    monkeypatch.setattr(actor, "request_audience_line", lambda session_key, request_id: "Only Sam can answer this")
    sent = []
    original = base_module.BasePlatformAdapter.send_exec_approval

    def spy(self, *args, **kwargs):
        sent.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(base_module.BasePlatformAdapter, "send_exec_approval", spy)
    runner = make_runner(real_adapter, asyncio.get_running_loop())
    await notify(runner, {"request_id": "a", "command": "echo hi", "description": "Inspect"})
    assert sent and sent[0]["audience"] == "Only Sam can answer this", "Hermes did not pass the audience; the test proves nothing"
    assert [c["payload"]["request_id"] for c in real_adapter._hub.store.pending_items("approval")] == ["a"]


def test_the_override_takes_every_argument_the_real_base_method_takes():
    from plugin.adapter import WingletAdapter
    ours = inspect.signature(WingletAdapter.send_exec_approval).parameters
    theirs = inspect.signature(base_module.BasePlatformAdapter.send_exec_approval).parameters
    assert set(theirs) <= set(ours), f"Hermes passes {sorted(set(theirs) - set(ours))} but the override would reject it"
