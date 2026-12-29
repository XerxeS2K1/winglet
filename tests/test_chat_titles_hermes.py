"""The adapter's title read against Hermes's own gateway ``SessionStore`` (no stand-in modules).

Kept apart from test_chat_titles.py because that file's fixture installs stand-in ``gateway`` modules.
"""

from types import SimpleNamespace

import pytest


def test_the_adapter_reads_a_title_from_hermes_real_gateway_session_store(tmp_path, monkeypatch):
    try:
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from persistence.conversation.sessions import NewSession, TitleSource
        from plugin.adapter import WingletAdapter
    except ImportError as exc:
        pytest.skip(f"needs Hermes with the storage interface (v1.1 or later): {exc!r}")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    try:
        handle = store._persistence_for_session_id("s1")  # the private per-session handle the adapter asks for
        handle.sessions.create(NewSession(session_id="s1", source="winglet"))
        handle.sessions.set_auto_title("s1", "Rate limits on Claude", source=TitleSource.LLM)
        store.peek_session_id = lambda key: {"the-key": "s1"}.get(key)  # the routing index is not under test
        adapter = SimpleNamespace(gateway_runner=SimpleNamespace(session_store=store), _session_key=lambda chat_id: "the-key")
        assert WingletAdapter._hermes_title(adapter, "c-x") == ("Rate limits on Claude", "llm")
        adapter._session_key = lambda chat_id: "other-key"
        assert WingletAdapter._hermes_title(adapter, "c-x") == (None, None)
    finally:
        store.close_all_db_handles()
