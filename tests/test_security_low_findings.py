"""Regression tests for the low-rated findings of the 2026-11-27 security scan (media, uploads, device names)."""
from __future__ import annotations

import asyncio
from urllib.parse import quote

import aiohttp
import pytest

from plugin.hub import Hub
from plugin.store import Store
from test_device_links import Phone, seal
from test_uploads import PNG, pair, upload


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


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


# -- finding 6: a signed link cannot read another upload through ../ in the name ---------------

async def test_a_signed_link_cannot_read_another_uploads_file(client, hub):
    auth = await pair(client, hub)
    mine = (await (await upload(client, auth, PNG, "mine.png")).json())["upload"]
    theirs = (await (await upload(client, auth, PNG + b"secret", "theirs.png")).json())["upload"]
    assert (await client.get(theirs["url"])).status == 200  # the legitimate link works
    sig = mine["url"].split("sig=")[1]
    for evil in (f"../{theirs['id']}/theirs.png", f"..%2F{theirs['id']}%2Ftheirs.png", "../../data.db"):
        url = f"/api/media/{mine['id']}/{quote(evil, safe='')}?sig={sig}"
        assert (await client.get(url)).status == 404, evil
        raw = f"/api/media/{mine['id']}/{evil.replace('/', '%2F')}?sig={sig}"
        assert (await client.get(raw)).status == 404, raw


async def test_names_with_dot_segments_or_absolute_paths_are_not_served(client, hub, tmp_path):
    auth = await pair(client, hub)
    mine = (await (await upload(client, auth, PNG, "mine.png")).json())["upload"]
    sig = mine["url"].split("sig=")[1]
    outside = tmp_path / "media" / "outside.txt"
    outside.write_text("x")
    for evil in ("..%2Foutside.txt", "%2Fetc%2Fpasswd", "%2e%2e%2foutside.txt"):
        assert (await client.get(f"/api/media/{mine['id']}/{evil}?sig={sig}")).status == 404, evil


# -- finding 8: a token alone does not open files from chats the device cannot see --------------

async def test_a_member_token_cannot_fetch_an_upload_from_a_chat_it_cannot_see(client, hub):
    owner = await pair(client, hub, "Owner")
    up = (await (await upload(client, owner, PNG, "p.png")).json())["upload"]
    url = up["url"].split("?")[0]
    _member, token = hub.store.add_device("Reader", "test", role="member", verified=True)
    assert (await client.get(url, headers=_bearer(token))).status == 404
    assert (await client.get(url, headers=owner)).status == 200  # the owner still can
    assert (await client.get(up["url"])).status == 200  # and so can the signed link


async def test_a_member_can_still_fetch_its_own_upload_by_token(client, hub):
    member, token = hub.store.add_device("Reader", "test", role="member", verified=True)
    hub.store.ensure_chat("mine", "Mine", owner_device=member["id"])
    up = (await (await upload(client, _bearer(token), PNG, "p.png", chat="mine")).json())["upload"]
    assert (await client.get(up["url"].split("?")[0], headers=_bearer(token))).status == 200


# -- finding 10: parallel uploads share one allowance --------------------------------------------

async def test_parallel_uploads_cannot_each_spend_the_same_allowance(client, hub):
    auth = await pair(client, hub)
    hub.device_daily_upload_bytes = 200
    release = asyncio.Event()

    async def slow_body():
        yield PNG[:8] + b"\x00" * 32
        await release.wait()
        yield b"\x00" * 32

    form = aiohttp.FormData()
    form.add_field("file", slow_body(), filename="a.png", content_type="application/octet-stream")
    first = asyncio.ensure_future(client.post("/api/chats/general/uploads", data=form, headers=auth))
    for _ in range(100):
        if hub._upload_reserved:
            break
        await asyncio.sleep(0.02)
    assert hub._upload_reserved, "the first upload should hold its allowance while it streams"
    second = await upload(client, auth, PNG, "b.png")
    assert second.status == 429
    release.set()
    assert (await first).status == 200
    assert hub._upload_reserved == {}


async def test_a_failed_upload_releases_its_reservation(client, hub):
    auth = await pair(client, hub)
    hub.max_upload_bytes = 10
    assert (await upload(client, auth, PNG, "big.png")).status == 413
    assert hub._upload_reserved == {}
    hub.max_upload_bytes = 50 * 1024 * 1024
    assert (await upload(client, auth, PNG, "ok.png")).status == 200
    assert hub._upload_reserved == {}


# -- finding 12: a browser cannot choose a device name the owner reads differently -----------------

@pytest.mark.parametrize("name", ["Evil\u202egpj.exe", "zero\u200bwidth", "del\x7fchar", "c1\x85control", "iso\u2066late"])
async def test_formatting_characters_in_a_linked_browser_name_are_refused(client, hub, name):
    details = {"device_name": name, "platform": "web", "sign_key": Phone("Firefox").public}
    resp = await client.post("/api/device-links", json={"sealed": seal(hub.keys.public_info(), "device-link-create", details)})
    assert resp.status == 400
    assert not hub.device_links.pending


async def test_an_ordinary_browser_name_is_still_accepted(client, hub):
    details = {"device_name": "Firefox on Linux – Kraig's laptop", "platform": "web", "sign_key": Phone("Firefox").public}
    resp = await client.post("/api/device-links", json={"sealed": seal(hub.keys.public_info(), "device-link-create", details)})
    assert resp.status == 200, await resp.text()
