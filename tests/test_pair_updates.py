"""The app and the server plugin are a pair: the plugin learns which app the owner runs, and may follow it."""
from __future__ import annotations

import time

import pytest

from plugin import self_update
from plugin.hub import Hub
from plugin.store import Store

RUNNING = "0.12.12"
NEXT_MINOR = "0.13.0"

BASE = dict(enabled=True, release={"version": NEXT_MINOR}, current_version=RUNNING,
            running_hermes="0.23.0", idle=True, asset_ok=True, manifest_ok=True,
            attempted_release=False, failed_at=None, now=1000.0)


def refusal(**change):
    return self_update.gate_reason(**{**BASE, **change})


# -- the gate -------------------------------------------------------------------------------------------------

def test_a_minor_bump_is_still_refused_when_no_app_reports_a_version():
    assert refusal() == "major"
    assert refusal(paired_app_version=None) == "major"
    assert refusal(paired_app_version="") == "major"


def test_a_minor_bump_is_allowed_once_the_owners_app_runs_that_version():
    assert refusal(paired_app_version=NEXT_MINOR) is None


def test_an_app_that_is_older_than_the_release_does_not_pull_the_plugin_ahead():
    assert refusal(paired_app_version=RUNNING) == "major"
    assert refusal(paired_app_version="0.12.99") == "major"


def test_a_newer_app_allows_an_older_release_of_the_same_major():
    assert refusal(paired_app_version="0.14.0") is None


def test_a_new_major_always_needs_a_deliberate_update():
    assert refusal(release={"version": "1.0.0"}, paired_app_version="1.0.0") == "major"
    assert refusal(release={"version": "1.0.0"}, paired_app_version="2.0.0") == "major"


def test_a_garbage_app_version_never_opens_the_gate():
    for bad in ("0.13", "latest", "0.13.0-beta", "0.13.0\n", "0.013.0", "99999.0.0"):
        assert refusal(paired_app_version=bad) == "major", bad


def test_every_other_gate_still_applies_when_the_app_matches():
    assert refusal(paired_app_version=NEXT_MINOR, idle=False) == "busy"
    assert refusal(paired_app_version=NEXT_MINOR, enabled=False) == "autoUpdate"
    assert refusal(paired_app_version=NEXT_MINOR, manifest_ok=False) == "manifest"
    assert refusal(paired_app_version=NEXT_MINOR, attempted_release=True) == "attempt"


# -- what the server remembers --------------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data.db")
    yield s
    s.close()


def test_the_store_reports_the_newest_version_an_owner_phone_runs(store):
    a, _ = store.add_device("A", "android", role="owner", verified=True, sign_key="k")
    b, _ = store.add_device("B", "android", role="owner", verified=True, sign_key="k")
    assert store.owner_app_version() is None
    store.set_app_version(a["id"], "0.12.12")
    store.set_app_version(b["id"], "0.13.0")
    assert store.owner_app_version() == "0.13.0"


def test_a_member_phone_never_counts(store):
    m, _ = store.add_device("M", "android", role="member", verified=True, sign_key="k")
    store.set_app_version(m["id"], "0.99.0")
    assert store.owner_app_version() is None


def test_a_phone_not_seen_for_a_while_stops_counting(store):
    a, _ = store.add_device("A", "android", role="owner", verified=True, sign_key="k")
    store.set_app_version(a["id"], "0.13.0")
    store._exec("UPDATE devices SET last_seen = ? WHERE id = ?", (time.time() - 40 * 86400, a["id"]))
    assert store.owner_app_version() is None


def test_a_malformed_version_is_not_stored(store):
    a, _ = store.add_device("A", "android", role="owner", verified=True, sign_key="k")
    assert store.set_app_version(a["id"], "not a version") is False
    assert store.owner_app_version() is None


def test_an_old_database_gains_the_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, platform TEXT NOT NULL DEFAULT '',"
                     " token_hash TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, last_seen REAL NOT NULL);")
    db.commit()
    db.close()
    s = Store(path)
    try:
        d, _ = s.add_device("A", "android", role="owner", verified=True, sign_key="k")
        s.set_app_version(d["id"], "0.13.0")
        assert s.owner_app_version() == "0.13.0"
    finally:
        s.close()


# -- the header -----------------------------------------------------------------------------------------------

@pytest.fixture
def hub(store, tmp_path):
    return Hub(store, web_root=tmp_path / "web", media_dir=tmp_path / "media")


@pytest.fixture
async def client(aiohttp_client, hub):
    return await aiohttp_client(hub.build_app())


def _auth(token, version=None):
    headers = {"Authorization": f"Bearer {token}"}
    if version is not None:
        headers["X-Winglet-App"] = version
    return headers


async def test_a_request_with_the_app_header_records_the_version(client, hub):
    device, token = hub.store.add_device("Pixel", "android", role="owner", verified=True, sign_key="k")
    resp = await client.get("/api/chats", headers=_auth(token, "0.13.0"))
    assert resp.status == 200
    assert hub.store.owner_app_version() == "0.13.0"


async def test_a_new_app_version_replaces_the_old_one(client, hub):
    device, token = hub.store.add_device("Pixel", "android", role="owner", verified=True, sign_key="k")
    await client.get("/api/chats", headers=_auth(token, "0.12.12"))
    await client.get("/api/chats", headers=_auth(token, "0.13.0"))
    row = hub.store.get_device(device["id"])
    assert row["app_version"] == "0.13.0"


async def test_a_request_without_or_with_a_bad_header_changes_nothing(client, hub):
    device, token = hub.store.add_device("Pixel", "android", role="owner", verified=True, sign_key="k")
    await client.get("/api/chats", headers=_auth(token, "0.12.12"))
    await client.get("/api/chats", headers=_auth(token))
    await client.get("/api/chats", headers=_auth(token, "<script>"))
    assert hub.store.get_device(device["id"])["app_version"] == "0.12.12"


async def test_a_refused_request_does_not_record_a_version(client, hub):
    resp = await client.get("/api/chats", headers={"Authorization": "Bearer nope", "X-Winglet-App": "0.13.0"})
    assert resp.status == 401
    assert hub.store.owner_app_version() is None


def test_a_phone_that_never_proved_its_key_does_not_count(store):
    d, _ = store.add_device("A", "android", role="owner")
    store.set_app_version(d["id"], "0.13.0")
    assert store.owner_app_version() is None
