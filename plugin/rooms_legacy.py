"""One-time import of rooms made before Hermes 1.1 into the 1.1 room store.

Before 1.1 a Winglet room's events lived in Winglet's own ``rooms-runtime.sqlite`` (``hosted_rooms`` and
``hosted_room_events``). Hermes 1.1 reads rooms through a Persistence store in a folder beside that file and never
opens it, while ``rooms-meta.sqlite`` still lists every room, so an old room could be listed but not opened.

This copies each room Winglet lists (every roster epoch of it) into the new store. It is built to be safe:

* The old files are only read (SQLite read-only mode); nothing in them changes, so a downgrade still works.
* One transaction per room: a room arrives whole or not at all.
* A marker row per room in ``rooms-meta.sqlite`` (``winglet_room_legacy_import``) records the outcome, so the
  import runs once. ``done``, ``present`` (the new store already had that room) and ``absent`` (the old file
  never had it) are final. ``failed`` is retried on the next start; until then the room is listed and flagged
  (see ``Rooms``), never lost, and the plugin never crashes because of it.
* A room id the new store already has is left alone, as Hermes's own import does: grafting old events under a
  room whose sequence has moved on would make later appends collide.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

MARKER = 'winglet_room_legacy_import'
FINAL = ('done', 'present', 'absent')
_EVENT_BYTES = """UPDATE hosted_rooms SET event_bytes=COALESCE((SELECT SUM(
    length(CAST(event_id AS BLOB)) + length(CAST(kind AS BLOB)) + length(CAST(actor_json AS BLOB))
    + length(CAST(payload_json AS BLOB))) FROM hosted_room_events
    WHERE hosted_room_events.room_id=hosted_rooms.room_id), 0) WHERE room_id=?"""


def _readonly(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f'file:{Path(path).resolve().as_posix()}?mode=ro', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _columns(db, table):
    return [row[1] for row in db.execute(f'PRAGMA table_info({table})')]


def _insert(target, table, source_row, source_columns, target_columns):
    values = {c: source_row[c] for c in target_columns if c in source_columns}
    names = list(values)
    target.execute(f'INSERT INTO {table} ({",".join(names)}) VALUES ({",".join("?" * len(names))})',
                   [values[n] for n in names])


def _copy_room(db_path, legacy, room_id):
    """Copy one room and its events in one transaction. Returns ('done', events) or ('present', 0) or ('absent', 0)."""
    room = legacy.execute('SELECT * FROM hosted_rooms WHERE room_id=?', (room_id,)).fetchone()
    if room is None:
        return 'absent', 0
    events = legacy.execute('SELECT * FROM hosted_room_events WHERE room_id=? ORDER BY seq', (room_id,)).fetchall()
    room_columns = set(room.keys())
    event_columns = set(events[0].keys()) if events else set(_columns(legacy, 'hosted_room_events'))
    target = sqlite3.connect(db_path, timeout=15, isolation_level=None)
    try:
        target.execute('PRAGMA foreign_keys=ON')
        target.execute('BEGIN IMMEDIATE')
        try:
            if target.execute('SELECT 1 FROM hosted_rooms WHERE room_id=?', (room_id,)).fetchone():
                target.execute('ROLLBACK')
                return 'present', 0
            if target.execute('SELECT 1 FROM hosted_room_retired_ids WHERE room_id=?', (room_id,)).fetchone():
                raise RuntimeError('the room id was retired in the new store')
            _insert(target, 'hosted_rooms', room, room_columns, _columns(target, 'hosted_rooms'))
            event_targets = _columns(target, 'hosted_room_events')
            for event in events:
                _insert(target, 'hosted_room_events', event, event_columns, event_targets)
            last = max((int(e['seq']) for e in events), default=0)
            recorded = int(room['next_seq']) if 'next_seq' in room_columns and room['next_seq'] else 1
            target.execute('UPDATE hosted_rooms SET next_seq=? WHERE room_id=?', (max(recorded, last + 1), room_id))
            target.execute(_EVENT_BYTES, (room_id,))
            copied = target.execute('SELECT COUNT(*) FROM hosted_room_events WHERE room_id=?', (room_id,)).fetchone()[0]
            if copied != len(events):
                raise RuntimeError(f'copied {copied} of {len(events)} events')
            target.execute('COMMIT')
            return 'done', copied
        except BaseException:
            if target.in_transaction:
                target.execute('ROLLBACK')
            raise
    finally:
        target.close()


def import_legacy_rooms(worker, runtime_file, meta_file):
    """Import every room listed in ``meta_file`` from ``runtime_file`` into ``worker``'s room store, once.

    Never raises. Returns ``{'imported_rooms', 'imported_events', 'failed': [room ids], 'error': str | None}``.
    """
    report = {'imported_rooms': 0, 'imported_events': 0, 'failed': [], 'error': None}
    try:
        _run(worker, Path(runtime_file), Path(meta_file), report)
    except Exception as exc:  # the plugin must come up whatever state the old files are in
        report['error'] = f'{type(exc).__name__}: {exc}'
        logger.warning('winglet rooms: legacy import stopped (%s); rooms made before Hermes 1.1 may be read-only', exc)
    return report


def _run(worker, runtime_file, meta_file, report):
    if getattr(worker, 'store', None) is None or not meta_file.is_file():
        return  # Hermes before 1.1 keeps rooms in the old file itself; nothing to import
    with closing(sqlite3.connect(meta_file, timeout=15, isolation_level=None)) as meta:
        if not meta.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='winglet_rooms'").fetchone():
            return
        meta.execute(f'CREATE TABLE IF NOT EXISTS {MARKER} (epoch_id TEXT PRIMARY KEY, status TEXT NOT NULL, '
                     'events INTEGER NOT NULL DEFAULT 0, detail TEXT, updated_at REAL NOT NULL)')
        settled = {row[0] for row in meta.execute(f'SELECT epoch_id FROM {MARKER} WHERE status IN (?,?,?)', FINAL)}
        pending = []
        for (epochs,) in meta.execute('SELECT epochs FROM winglet_rooms').fetchall():
            pending.extend(e for e in json.loads(epochs) if e not in settled and e not in pending)
        if not pending:
            return

        def mark(epoch, status, events=0, detail=None):
            meta.execute(f'INSERT OR REPLACE INTO {MARKER}(epoch_id,status,events,detail,updated_at) VALUES(?,?,?,?,?)',
                         (epoch, status, events, detail, time.time()))

        from .rooms_hermes import is_missing_room
        hosted = worker.store.hosted_rooms
        legacy = None
        legacy_error = None
        try:
            if runtime_file.is_file():
                legacy = _readonly(runtime_file)
                legacy.execute('SELECT 1 FROM hosted_rooms LIMIT 1').fetchall()
        except (sqlite3.Error, OSError) as exc:
            legacy_error = f'{type(exc).__name__}: {exc}'
            if legacy is not None:
                legacy.close()
            legacy = None
        try:
            for epoch in pending:
                try:
                    hosted.room_state(placement=worker.placement, room_id=epoch, include_disbanded=True)
                    mark(epoch, 'present')
                    continue
                except Exception as exc:
                    if not is_missing_room(exc):
                        report['failed'].append(epoch)
                        mark(epoch, 'failed', detail=f'{type(exc).__name__}: {exc}'[:500])
                        continue
                if legacy is None and legacy_error is None:
                    mark(epoch, 'absent', detail='no legacy room file')
                    continue
                try:
                    if legacy is None:
                        raise RuntimeError(f'the old room file is unreadable ({legacy_error})')
                    status, events = _copy_room(worker.db_path, legacy, epoch)
                except Exception as exc:
                    report['failed'].append(epoch)
                    mark(epoch, 'failed', detail=f'{type(exc).__name__}: {exc}'[:500])
                    logger.warning('winglet rooms: could not import room %s from the old room file: %s', epoch, exc)
                    continue
                mark(epoch, status, events)
                if status == 'done':
                    report['imported_rooms'] += 1
                    report['imported_events'] += events
        finally:
            if legacy is not None:
                legacy.close()
