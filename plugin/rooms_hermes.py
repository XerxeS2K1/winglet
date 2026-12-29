"""Feature-owned hosted-room worker using the installed Hermes scheduler and RPCs.

Hermes 1.1 builds a room service on a ``Persistence`` store (``store=``, ``placement=``) and reads rooms
through helpers that take that store; older Hermes took a database path. Both are handled here and in
``rooms.py`` through ``room_target``, so an older Hermes keeps working and nothing opens the room file
behind Hermes's back on 1.1.
"""
from pathlib import Path
import inspect
import os
import json
import sqlite3
import threading


def room_target(worker):
    """What Hermes's room helpers take first: ``(store,), {placement}`` on Hermes 1.1, ``(db_path,), {}`` before."""
    if getattr(worker, 'store', None) is not None:
        return (worker.store,), {'placement': worker.placement}
    return (worker.db_path,), {}


def accepted_payload(worker, room_id, event_id):
    """The payload of an already-recorded room event with this ID, or None."""
    store = getattr(worker, 'store', None)
    if store is not None:
        event = store.hosted_rooms.event_by_id(placement=worker.placement, room_id=room_id, event_id=event_id)
        return None if event is None else event['payload']
    with sqlite3.connect(worker.db_path) as db:
        row = db.execute('SELECT payload_json FROM hosted_room_events WHERE room_id=? AND event_id=?',
                         (room_id, event_id)).fetchone()
    return None if row is None else json.loads(row[0])


def missing_room_errors():
    """The error Hermes raises for a room its store does not hold (an empty tuple where Hermes has none)."""
    try:
        from gateway.hosted_rooms import RoomNotFoundError
    except ImportError:
        return ()
    return (RoomNotFoundError,)


def takes_store(service_class):
    """True when this Hermes builds its room service on a Persistence store (Hermes 1.1 and later)."""
    return 'store' in inspect.signature(service_class.__init__).parameters


def build_worker(adapter, db_path: Path, hub):
    from tui_gateway import server
    from .hermes_compat import session_row
    from tui_gateway.hosted_room_service import HostedRoomService
    from tui_gateway.hosted_room_server_rpc import HostedRoomServerRPC
    from hermes_cli.profiles import _get_default_hermes_home
    from tools.bot_relay import acquire_turn_lock

    required = ('session.list', 'session.create', 'session.resume', 'prompt.submit',
                'session.history', 'session.interrupt', 'approval.respond')
    if not all(callable(server._methods.get(name)) for name in required):
        raise RuntimeError('Hermes room session handlers are unavailable')

    class RoomRPC(HostedRoomServerRPC):
        def _guard(self, profile, sid):
            # A title is not proof of ownership. Check the actual profile DB before
            # adopting a persisted room session (including a compression tip).
            record = self._session_record(sid)
            if record is not None:
                expected_home = server._profile_home(profile)
                live_home = record.get('profile_home')
                normalized = lambda value: os.path.normcase(os.path.abspath(value)) if value else None
                if normalized(expected_home) != normalized(live_home):
                    raise RuntimeError('Room session belongs to another bot profile')
            # Live IDs are short runtime aliases. Once the first prompt persists,
            # pending_hidden is consumed; look up its actual durable session key.
            stored_id = (record or {}).get('session_key') or sid
            with server._profile_db({'profile': profile}, writer=False) as db:
                if db is None:
                    raise RuntimeError('Room profile session store is unavailable')
                row = session_row(db, stored_id)
            if row is not None:
                if row.get('source') != 'bot_room' or not row.get('hidden'):
                    raise RuntimeError('Refusing to adopt a non-room session')
                return
            if (record is None or record.get('source') != 'bot_room'
                    or not record.get('room_plumbing') or not record.get('pending_hidden')):
                raise RuntimeError('Room session identity could not be verified')

        def resolve_exact(self, *, profile, title, source):
            result = self._call('session.list', {'profile': profile, 'title': title, 'include_hidden': True})
            rows = result.get('sessions') or []
            if not rows:
                return None
            row = rows[0]
            if row.get('source') != 'bot_room':
                raise RuntimeError('A private session has this room title; refusing to reuse it')
            sid = row.get('resolved_id') or row.get('id')
            self._guard(profile, sid)
            return {'session_id': sid, 'title': row.get('title') or title}

        def create(self, *, profile, title, source):
            result = super().create(profile=profile, title=title, source=source)
            self._guard(profile, result['session_id'])
            return result

        def resume(self, *, profile, session_id, source):
            self._guard(profile, session_id)
            return super().resume(profile=profile, session_id=session_id, source=source)

        def submit(self, **kwargs):
            self._guard(kwargs['profile'], kwargs['session_id'])
            return super().submit(**kwargs)

    class Worker(HostedRoomService):
        _revocation = threading.local()

        def _last_user_actor(self, room_id):
            """The actor of the room's newest ``message.user`` event, or None. Reads through Hermes's room API."""
            from gateway.hosted_rooms import read_events, room_state
            args, kwargs = room_target(self)
            low = max(0, room_state(*args, room_id=room_id, **kwargs)['latest_seq'] - 100)
            while True:
                page = read_events(*args, room_id=room_id, since_seq=low, limit=100, **kwargs)
                for event in reversed(page['events']):
                    if event['kind'] == 'message.user':
                        return event['actor']
                if low == 0:
                    return None
                low = max(0, low - 100)

        def author_allowed(self, room_id):
            if takes_store(HostedRoomService):
                last = self._last_user_actor(room_id)
            else:
                with sqlite3.connect(self.db_path) as db:
                    row = db.execute("SELECT actor_json FROM hosted_room_events WHERE room_id=? AND kind='message.user' ORDER BY seq DESC LIMIT 1",
                                     (room_id,)).fetchone()
                last = json.loads(row[0]) if row else None
            if last is None:
                return True
            actor_id = last.get('id','')
            actor = hub.store.get_device(actor_id.removeprefix('winglet:')) if actor_id.startswith('winglet:') else None
            return actor is not None and actor.get('role')=='owner'

        def _make_rpc(self, server):
            # Hermes 1.1 builds the RPC inside the service, with the room store's path, root, placement and
            # progress owner. Winglet's guarded RPC takes the same four so attachments and member progress
            # keep working; install_rpc then puts the identity-checking wrapper around it.
            return RoomRPC(server, db_path=self.db_path, root=self._root, placement=self.placement,
                           progress_owner=self.progress_owner)

        def stop(self, *, timeout=5.0):
            stopped = super().stop(timeout=timeout)
            if stopped and getattr(self, 'store', None) is not None and hasattr(self.store, 'close'):
                self.store.close()
            return stopped

        def install_rpc(self, base):
            worker = self

            class AuthorizedLocalRPC:
                def __getattr__(self, name):
                    return getattr(base, name)

                def info(self, **kwargs):
                    binding = getattr(worker._revocation,'binding',None)
                    if binding is None:
                        raise RuntimeError('Room observation has no bound authority')
                    # prepare_room is not called during an active wait. Recheck
                    # on the actual observation path, outside any history lock.
                    if not getattr(worker._revocation,'active',False) and not worker.author_allowed(binding.room_id):
                        worker._revocation.active=True
                        try:
                            worker.stop_room(binding.room_id,cancel_id='winglet-author-revoked')
                        finally:
                            worker._revocation.active=False
                    return base.info(**kwargs)

            # Identity is part of Hermes's local recovery contract. Keep one
            # stable object shared by the service, runtime and local resolver.
            self.rpc = self.runtime.rpc = AuthorizedLocalRPC()

        def _resolve_member_transport(self, binding, task):
            transport = super()._resolve_member_transport(binding,task)
            if transport is not self.rpc:
                raise RuntimeError('Winglet rooms only support local bot turns')
            self._revocation.binding=binding
            return self.rpc

        def bindings(self):
            metadata = db_path.with_name('rooms-meta.sqlite')
            if not metadata.exists():
                return ()
            with sqlite3.connect(metadata) as db:
                current = {json.loads(row[0])[-1] for row in db.execute('SELECT epochs FROM winglet_rooms WHERE archived=0')}
            return tuple(binding for binding in super().bindings() if binding.room_id in current)

        def prepare_room(self, binding):
            # A restart must not resume a queued privileged turn for an unpaired
            # or demoted author. Check on each policy cycle, including live turns.
            if not self.author_allowed(binding.room_id):
                self.stop_room(binding.room_id,cancel_id='winglet-author-revoked')
                return
            super().prepare_room(binding)

        def local_profiles(self):
            state = adapter._bots_state()
            return tuple(['default'] + [b['name'] for b in state['bots'] if b.get('served')])

        def _turn_lock(self, profile):
            return acquire_turn_lock(_get_default_hermes_home(), profile)

    if takes_store(HostedRoomService):
        # Winglet's rooms live in their own store, in a folder beside the room file, and never in the
        # user's profile database, so the dashboard's room list does not show them.
        from persistence_assembly import open_persistence, profile_scope
        home = Path(db_path).with_suffix('')
        home.mkdir(parents=True, exist_ok=True)
        worker = Worker(server, store=open_persistence(profile_scope(home=home)), placement='profile', peer_routes={})
        rpc = worker.rpc
        # Rooms made before 1.1 keep their events in the old room file; bring them across once (never raises).
        from .rooms_legacy import import_legacy_rooms
        import_legacy_rooms(worker, db_path, Path(db_path).with_name('rooms-meta.sqlite'))
    else:
        worker = Worker(server, db_path=db_path)
        rpc = RoomRPC(server)
    worker.install_rpc(rpc)
    return worker
