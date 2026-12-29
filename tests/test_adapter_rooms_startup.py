"""Rooms that fail to start leave the rest of Winglet running with the rooms switched off.

``connect()`` builds the room worker, wraps it in ``Rooms`` (which publishes itself on ``hub.rooms`` and turns the
rooms flags on) and only then starts it. If the start fails, the flags must go back off: a ``hub.rooms`` that is
left behind advertises rooms that cannot run, and every room request then fails against a worker that never started.

This drives the real ``WingletAdapter.connect()`` on a real Hermes (the gateway classes are not stubbed), with the
room worker replaced by one whose ``start()`` raises. It is skipped where Hermes is not installed.
"""
import asyncio
import socket
import types

import pytest

pytest.importorskip('gateway.platforms.base')
pytest.importorskip('gateway.platforms.shared_ingress')


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class FailingWorker:
    stopped = False

    def start(self):
        raise RuntimeError('the room scheduler could not start')

    def stop(self, timeout=None):
        FailingWorker.stopped = True


class PublishedRooms:
    """Stands in for Rooms: building it succeeds, which is the state the failing start has to undo."""
    def __init__(self, hub, worker, path):
        self.worker = worker

    async def close(self):
        pass


def test_a_room_worker_that_fails_to_start_leaves_the_rooms_flags_off(tmp_path, monkeypatch):
    from gateway.config import PlatformConfig
    from plugin import adapter as adapter_module, rooms, rooms_hermes
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes'))
    monkeypatch.setenv('WINGLET_PORT', str(free_port()))
    monkeypatch.setenv('WINGLET_HOST', '127.0.0.1')
    # The platform enum learns "winglet" only when Hermes loads the plugin; a name carrier is enough here.
    monkeypatch.setattr(adapter_module, 'Platform', lambda value: types.SimpleNamespace(value=value, name=value))
    monkeypatch.setattr(rooms_hermes, 'build_worker', lambda *a, **k: FailingWorker())
    monkeypatch.setattr(rooms, 'Rooms', PublishedRooms)
    FailingWorker.stopped = False
    adapter = adapter_module.WingletAdapter(PlatformConfig(enabled=True, extra={}))

    async def run():
        try:
            assert await adapter.connect() is True       # Winglet itself still comes up
            assert adapter._hub.rooms is None            # ... without rooms
            features = adapter._hub.features()
            assert not any(features[k] for k in ('rooms', 'room_mentions', 'project_rooms', 'project_rooms_sync'))
        finally:
            await adapter.disconnect()

    asyncio.run(run())
    assert FailingWorker.stopped is True                 # the half-built worker was released
