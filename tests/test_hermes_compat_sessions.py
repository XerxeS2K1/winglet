"""Reading a profile's session records without `hermes_state.SessionDB` (removed in Hermes v1.3.0)."""
import sys
import types

import pytest

from plugin import hermes_compat

storage = pytest.importorskip("persistence_assembly", reason="needs the Hermes storage interface (v1.1 or later)")


def _make_store(home, *sessions):
    from persistence.conversation.sessions import NewSession
    store = storage.open_persistence(storage.profile_scope(home=home), eager=True)
    try:
        for session_id, source in sessions:
            store.sessions.create(NewSession(session_id=session_id, source=source))
    finally:
        store.close()


def test_cron_runs_are_read_through_the_storage_interface(tmp_path):
    _make_store(tmp_path, ("cron_job1_20261025_100000", "cron"), ("cron_job1_20261025_110000", "cron"),
                ("cron_other_20261025_100000", "cron"), ("chat1", "winglet"))
    assert hermes_compat.sessions_available() is True
    with hermes_compat.session_reader(tmp_path) as reader:
        rows = reader.list_cron_job_runs("job1", limit=10, offset=0)
        assert {r["id"] for r in rows} == {"cron_job1_20261025_100000", "cron_job1_20261025_110000"}
        assert all({"id", "started_at", "ended_at", "source"} <= set(r) and r["source"] == "cron" for r in rows)
        assert len(reader.list_cron_job_runs("job1", limit=1, offset=0)) == 1
        assert len(reader.list_cron_job_runs("job1", limit=10, offset=1)) == 1


def test_a_missing_store_is_not_created_by_reading(tmp_path):
    with pytest.raises(Exception):
        with hermes_compat.session_reader(tmp_path) as reader:
            reader.list_cron_job_runs("job1", limit=5, offset=0)
    assert not (tmp_path / "state.db").exists()


def test_the_older_session_database_is_used_when_the_storage_interface_is_missing(tmp_path, monkeypatch):
    calls = []

    class OldDb:
        def __init__(self, db_path, read_only=False):
            calls.append((str(db_path), read_only))

        def list_cron_job_runs(self, job_id, limit=20, offset=0):
            return [{"id": "old", "started_at": 1, "ended_at": 2, "source": "cron"}]

        def close(self):
            calls.append("closed")

    monkeypatch.setitem(sys.modules, "persistence_assembly", None)
    fake = types.ModuleType("hermes_state")
    fake.SessionDB = OldDb
    monkeypatch.setitem(sys.modules, "hermes_state", fake)
    assert hermes_compat.sessions_available() is True
    with hermes_compat.session_reader(tmp_path) as reader:
        assert reader.list_cron_job_runs("j", limit=5, offset=0)[0]["id"] == "old"
    assert calls == [(str(tmp_path / "state.db"), True), "closed"]


def test_sessions_are_unavailable_only_when_both_are_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "persistence_assembly", None)
    monkeypatch.setitem(sys.modules, "hermes_state", None)
    assert hermes_compat.sessions_available() is False
