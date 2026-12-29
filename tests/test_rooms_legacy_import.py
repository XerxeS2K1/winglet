"""Rooms made before Hermes 1.1 keep their history after the upgrade.

Before 1.1 a room's events lived in Winglet's own ``rooms-runtime.sqlite`` (table ``hosted_room_events``).
Hermes 1.1 reads rooms through a Persistence store that lives in a folder beside that file and never opens it,
while ``rooms-meta.sqlite`` still lists every room. Without an import those rooms are listed but cannot be
opened or written to (``RoomNotFoundError``, a 502 to the app).

The old files are built here from the real old schema (tests/fixtures/legacy_rooms_runtime_schema.sql, taken
from a real file written before 1.1). Runs only on a Hermes that has the 1.1 room store.
"""
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('gateway.hosted_rooms')
from gateway import hosted_rooms
from tui_gateway.hosted_room_service import HostedRoomService
from plugin.hub import Hub
from plugin.rooms import Rooms, RoomError, _SCHEMA
from plugin.rooms_hermes import build_worker, takes_store
from plugin.store import Store

pytestmark = pytest.mark.skipif(not takes_store(HostedRoomService), reason='the room store arrived in Hermes 1.1')

SCHEMA = Path(__file__).with_name('fixtures') / 'legacy_rooms_runtime_schema.sql'
ROOT = 'wr-0f0a8a70ad41d149befef5568c8dd98a4ed08203'


def members():
    return [{'display_name': 'Main', 'handle': 'main', 'member_id': 'default', 'profile': 'default',
             'target': {'kind': 'local', 'profile': 'default'}},
            {'display_name': 'Ops', 'handle': 'ops', 'member_id': 'ops', 'profile': 'ops',
             'target': {'kind': 'local', 'profile': 'ops'}}]


def compact(value):
    return json.dumps(value, separators=(',', ':'), sort_keys=True)


def event_rows(room, device_id, count, start=1):
    """Whole discussions in the shape the real file has: the user's message, the bot's reply, its settle record
    and the round's activity record (Hermes checks these fields when it plans the next turn)."""
    rows = []
    gateway = {'id': hosted_rooms.local_authority_gateway_id(), 'kind': 'gateway'}
    for index in range(count):
        seq = start + index
        step, cycle = index % 4, start + index - index % 4
        discussion = f'wr-{room[-8:]}{cycle:04d}'
        task = f'dtask:{cycle:048x}'
        turn = f'd1.r0.p0.s{cycle}.m{cycle:024x}'
        common = {'discussion_event_id': discussion, 'thread_id': ROOT}
        if step == 0:
            rows.append((room, seq, discussion, 'message.user', compact({'id': 'winglet:' + device_id, 'kind': 'user'}), 1,
                         compact({'text': f'@ops question {seq}', 'thread_id': ROOT}), 1000.0 + seq))
        elif step == 1:
            rows.append((room, seq, f'dmessage:{cycle:048x}', 'message.member',
                         compact({'display_name': 'Ops', 'id': 'ops', 'kind': 'member', 'profile': 'ops'}), 1,
                         compact({**common, 'member_id': 'ops', 'member_index': 1, 'round_index': 0, 'task_id': task,
                                  'text': f'answer {seq}', 'turn_id': turn}), 1000.0 + seq))
        elif step == 2:
            rows.append((room, seq, f'dterminal:{cycle:048x}', 'turn.settled', compact(gateway), 1,
                         compact({**common, 'member_id': 'ops', 'member_index': 1, 'message_event_id': f'dmessage:{cycle:048x}',
                                  'passed': False, 'round_index': 0, 'seen_through_seq': cycle, 'task_id': task, 'turn_id': turn}),
                         1000.0 + seq))
        else:
            rows.append((room, seq, f'dactivity:{discussion}:silent_round', 'room.activity', compact(gateway), 1,
                         compact({**common, 'reason_code': 'silent_round', 'status': 'settled'}), 1000.0 + seq))
    return rows


def seed(directory, device_id, counts=(8, 4)):
    """An old-layout pair: rooms-meta.sqlite listing one room of ``len(counts)`` epochs, and the old runtime file."""
    directory.mkdir(parents=True, exist_ok=True)
    epochs = [f'{ROOT}-initial'] + [f'{ROOT}-roster{n}' for n in range(1, len(counts))]
    meta = sqlite3.connect(directory / 'rooms-meta.sqlite')
    meta.executescript(_SCHEMA)
    meta.execute('INSERT INTO winglet_rooms(id,title,members,epochs,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                 (ROOT, 'Old room', json.dumps([{k: m[k] for k in ('member_id', 'profile', 'handle', 'display_name')} for m in members()]),
                  json.dumps(epochs), 1.0, 2.0))
    meta.commit(); meta.close()
    old = sqlite3.connect(directory / 'rooms-runtime.sqlite')
    old.executescript(SCHEMA.read_text())
    authority = hosted_rooms.local_authority_gateway_id()
    for room, count in zip(epochs, counts):
        rows = event_rows(room, device_id, count)
        old.execute('INSERT INTO hosted_rooms VALUES(?,?,?,?,?,?,?,?,?,?,NULL)',
                    (room, 'Old room', json.dumps(members(), separators=(',', ':'), sort_keys=True), authority, 1, count + 1, 0, 1, 1.0, 2.0))
        old.executemany('INSERT INTO hosted_room_events VALUES(?,?,?,?,?,?,?,?)', rows)
    old.commit(); old.close()
    return epochs


def digest(directory):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.glob('rooms-*.sqlite*'))}


class Quiet:
    """A bot transport that never answers, so a send is only recorded."""
    def __init__(self): self.calls = []; self.pending = {}
    def resolve_exact(self, **kw): return None
    def create(self, **kw): return {'session_id': kw['profile'] + '-s', 'title': kw['title']}
    def resume(self, **kw): return {'session_id': kw['session_id']}
    def submit(self, **kw): self.calls.append(kw); self.pending[kw['session_id']] = kw; return {'accepted': True}
    def history(self, **kw): return []
    def info(self, **kw):
        pending = self.pending.get(kw['session_id'])
        return {'active': bool(pending), 'task_id': pending['task'].task_id if pending else None}
    def interrupt(self, **kw): return {'interrupted': True}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes'))
    store = Store(tmp_path / 'winglet.db')
    owner, _ = store.add_device('Owner', 'test', role='owner', verified=True)
    hub = Hub(store, web_root=tmp_path / 'web', bot_info=lambda: {'title': 'Main'})
    hub.bots_provider = lambda: {'bots': [{'name': 'ops', 'title': 'Ops', 'served': True}], 'multiplex': True}
    workers = []

    def open_rooms(directory):
        adapter = SimpleNamespace(_bots_state=lambda: {'bots': [{'name': 'ops', 'served': True}]})
        worker = build_worker(adapter, directory / 'rooms-runtime.sqlite', hub)
        workers.append(worker)
        quiet = Quiet()
        worker.install_rpc(quiet)
        worker.runtime.poll_interval_seconds = .02
        worker.runtime.active_poll_interval_seconds = .01
        rooms = Rooms(hub, worker, directory / 'rooms-meta.sqlite')
        worker.start()
        return rooms, worker, quiet

    yield store.get_device(owner['id']), open_rooms
    for worker in workers:
        worker.stop(timeout=5)
    store.close()


def wait_for(predicate):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError('timed out')


def count_events(worker, room):
    with sqlite3.connect(worker.db_path) as db:
        return db.execute('SELECT COUNT(*) FROM hosted_room_events WHERE room_id=?', (room,)).fetchone()[0]


def test_a_room_made_before_1_1_opens_shows_its_history_and_takes_a_new_message(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'upgrade'
    first, second = seed(directory, owner['id'])
    before = digest(directory)

    rooms, worker, quiet = open_rooms(directory)

    # Listed, openable, readable: both rooms of the history (the roster change made a second one).
    listing = rooms.listing(owner)['rooms']
    assert [r['id'] for r in listing] == [ROOT]
    assert rooms.state(owner, ROOT)['epoch_count'] == 2
    page0 = rooms.log(owner, ROOT, 0, 0)
    assert [e['seq'] for e in page0['events'] if e['kind'] == 'message.user'] == [1, 5]
    assert len(page0['events']) == 8 and page0['events'][0]['payload']['text'] == '@ops question 1'
    assert page0['events'][0]['actor']['label'] == 'Owner'
    page1 = rooms.log(owner, ROOT, 1, 0)
    assert len(page1['events']) == 4

    # A new message appends after the old ones, in the newest epoch.
    answer = rooms.mutate(owner, 'send', ROOT, {'operation_id': 'after-upgrade-send-1', 'revision': 1, 'text': '@ops still there?'})
    assert answer == {'accepted': True}
    events = rooms.log(owner, ROOT, 1, 0)['events']
    assert [e['seq'] for e in events] == [1, 2, 3, 4, 5]
    assert events[-1]['payload']['text'] == '@ops still there?'
    wait_for(lambda: quiet.calls)

    # The old runtime file was only read, byte for byte. (rooms-meta.sqlite gains the marker table and the normal
    # send bookkeeping, nothing else of the listing changes.)
    assert digest(directory)['rooms-runtime.sqlite'] == before['rooms-runtime.sqlite']


def test_running_the_import_again_adds_nothing(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'twice'
    first, second = seed(directory, owner['id'])
    rooms, worker, _ = open_rooms(directory)
    assert (count_events(worker, first), count_events(worker, second)) == (8, 4)
    from plugin.rooms_legacy import import_legacy_rooms
    report = import_legacy_rooms(worker, directory / 'rooms-runtime.sqlite', directory / 'rooms-meta.sqlite')
    assert report['imported_events'] == 0 and report['failed'] == []
    assert (count_events(worker, first), count_events(worker, second)) == (8, 4)
    # A new process (a fresh worker on the same files) does not import again either.
    worker.stop(timeout=5)
    again, worker2, _ = open_rooms(directory)
    assert (count_events(worker2, first), count_events(worker2, second)) == (8, 4)
    with sqlite3.connect(directory / 'rooms-meta.sqlite') as db:
        assert sorted(db.execute('SELECT epoch_id,status,events FROM winglet_room_legacy_import').fetchall()) == \
               sorted([(first, 'done', 8), (second, 'done', 4)])


def test_a_room_with_history_beyond_one_page_arrives_whole_and_in_order(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'long'
    first, = seed(directory, owner['id'], counts=(252,))
    rooms, worker, _ = open_rooms(directory)
    assert count_events(worker, first) == 252
    with sqlite3.connect(worker.db_path) as db:
        assert [r[0] for r in db.execute('SELECT seq FROM hosted_room_events WHERE room_id=? ORDER BY seq', (first,))] == list(range(1, 253))
        assert db.execute('SELECT next_seq FROM hosted_rooms WHERE room_id=?', (first,)).fetchone()[0] == 253
    assert rooms.log(owner, ROOT, None)['events'][-1]['seq'] == 252


def test_a_broken_old_file_degrades_to_a_flagged_room_and_never_crashes_or_loses_data(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'broken'
    seed(directory, owner['id'])
    (directory / 'rooms-runtime.sqlite').write_bytes(b'this is not a sqlite file' * 400)
    before = digest(directory)
    rooms, worker, _ = open_rooms(directory)           # does not raise
    listing = rooms.listing(owner)['rooms']            # the room is still listed
    assert [r['id'] for r in listing] == [ROOT]
    assert listing[0]['history_unavailable'] is True and listing[0]['can_send'] is False
    with pytest.raises(RoomError) as caught:
        rooms.log(owner, ROOT, 0, 0)
    assert caught.value.status == 409 and 'upgrade' in str(caught.value)
    with pytest.raises(RoomError) as caught:
        rooms.mutate(owner, 'send', ROOT, {'operation_id': 'send-into-broken-1', 'revision': 1, 'text': '@ops hi'})
    assert caught.value.status == 409
    assert digest(directory)['rooms-runtime.sqlite'] == before['rooms-runtime.sqlite']
    # The failure is remembered so it is retried on the next start, not silently treated as done.
    with sqlite3.connect(directory / 'rooms-meta.sqlite') as db:
        assert {r[0] for r in db.execute("SELECT status FROM winglet_room_legacy_import")} == {'failed'}


def test_a_room_missing_from_the_old_file_is_recorded_and_not_retried(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'absent'
    first, second = seed(directory, owner['id'])
    with sqlite3.connect(directory / 'rooms-runtime.sqlite') as db:
        db.execute('DELETE FROM hosted_room_events WHERE room_id=?', (second,))
        db.execute('DELETE FROM hosted_rooms WHERE room_id=?', (second,))
    rooms, worker, _ = open_rooms(directory)
    assert count_events(worker, first) == 8
    with sqlite3.connect(directory / 'rooms-meta.sqlite') as db:
        assert dict(db.execute('SELECT epoch_id,status FROM winglet_room_legacy_import')) == {first: 'done', second: 'absent'}


def test_a_fresh_install_with_no_old_files_does_nothing(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'fresh'
    directory.mkdir()
    rooms, worker, _ = open_rooms(directory)
    assert rooms.listing(owner)['rooms'] == []
    assert not (directory / 'rooms-runtime.sqlite').exists()


def _forget_import(directory):
    """Drop the done-markers, as if the process died after the room store committed but before the marker was written."""
    with sqlite3.connect(directory / 'rooms-meta.sqlite') as db:
        db.execute('DELETE FROM winglet_room_legacy_import')


def test_a_room_already_in_the_new_store_is_marked_present_and_not_copied_again(env, tmp_path):
    owner, open_rooms = env
    directory = tmp_path / 'present-state'
    first, second = seed(directory, owner['id'])
    rooms, worker, _ = open_rooms(directory)
    assert (count_events(worker, first), count_events(worker, second)) == (8, 4)
    worker.stop(timeout=5)
    _forget_import(directory)
    again, worker2, _ = open_rooms(directory)
    assert (count_events(worker2, first), count_events(worker2, second)) == (8, 4)
    with sqlite3.connect(directory / 'rooms-meta.sqlite') as db:
        assert sorted(db.execute('SELECT epoch_id,status,events FROM winglet_room_legacy_import').fetchall()) == \
               sorted([(first, 'present', 0), (second, 'present', 0)])


def test_copying_a_room_the_new_store_already_holds_reports_present_and_changes_nothing(env, tmp_path):
    from plugin.rooms_legacy import _copy_room, _readonly
    owner, open_rooms = env
    directory = tmp_path / 'present-copy'
    first, _second = seed(directory, owner['id'])
    rooms, worker, _ = open_rooms(directory)
    assert count_events(worker, first) == 8
    legacy = _readonly(directory / 'rooms-runtime.sqlite')
    try:
        assert _copy_room(worker.db_path, legacy, first) == ('present', 0)
    finally:
        legacy.close()
    assert count_events(worker, first) == 8
