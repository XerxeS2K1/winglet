"""Actual pinned room policy/runtime, with a non-network session transport."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip('gateway.hosted_rooms')
from gateway import hosted_rooms
from tui_gateway.hosted_room_service import HostedRoomService
from plugin.rooms import Rooms, RoomError
from plugin.hub import Hub
from plugin.store import Store
from plugin.rooms_hermes import room_target, takes_store


class SessionStore:
    """A real session store for the tests: Hermes 1.1's Persistence handle (what its server hands the plugin),
    or SessionDB before 1.1. The two methods the tests need beyond reads are the only ones wrapped."""

    def __init__(self, home):
        home.mkdir(parents=True,exist_ok=True)
        try:
            from persistence_assembly import open_persistence, profile_scope
        except ImportError:
            from hermes_state import SessionDB
            self.handle = SessionDB(home/'state.db')
            self.new = None
        else:
            self.handle = open_persistence(profile_scope(home=home), eager=True)
            from persistence.conversation.sessions import NewSession
            self.new = NewSession

    def __getattr__(self, name):
        return getattr(self.handle, name)

    def row(self, session_id):
        """The stored session as a plain dict, or None (named apart from get_session: Hermes 1.1 has none)."""
        if self.new is None:
            return self.handle.get_session(session_id)
        record = self.handle.sessions.get(session_id)
        return None if record is None else record.as_session_row()

    def create_session(self, session_id, source):
        if self.new is None:
            return self.handle.create_session(session_id, source=source)
        return self.handle.sessions.create(self.new(session_id=session_id, source=source))

    def set_session_hidden(self, session_id, hidden):
        if self.new is None:
            return self.handle.set_session_hidden(session_id, hidden)
        return self.handle.sessions.set_hidden(session_id, hidden)

    def set_session_title(self, session_id, title):
        if self.new is None:
            return self.handle.set_session_title(session_id, title)
        return self.handle.sessions.set_title(session_id, title)


def make_service(server, tmp_path):
    """The real room service, built the way this Hermes wants it: a Persistence store (1.1) or a database path."""
    if not takes_store(HostedRoomService):
        return HostedRoomService(server, db_path=tmp_path/'rooms.db')
    from persistence_assembly import open_persistence, profile_scope
    home = tmp_path/'rooms-home'
    home.mkdir()
    return HostedRoomService(server, store=open_persistence(profile_scope(home=home)), placement='profile')


class RPC:
    def __init__(self):
        self.sessions = {}
        self.calls = []
        self.pending = {}
        self.hold = False
    def resolve_exact(self, **kw): return self.sessions.get((kw['profile'],kw['title']))
    def create(self, **kw):
        assert kw['source']=='bot_room'
        result={'session_id':kw['profile']+'-'+str(len(self.sessions)), 'title':kw['title']}
        self.sessions[kw['profile'],kw['title']]=result
        return result
    def resume(self, **kw): return {'session_id':kw['session_id']}
    def submit(self, **kw):
        self.calls.append(kw)
        if self.hold:
            self.pending[kw['session_id']]=kw
        else:
            kw['on_terminal']({'status':'settled','text':f"Reply from {kw['profile']}"})
        return {'accepted':True}
    def history(self, **kw): return []
    def info(self, **kw):
        pending=self.pending.get(kw['session_id'])
        return {'active':bool(pending),'task_id':pending['task'].task_id if pending else None}
    def interrupt(self, **kw):
        pending=self.pending.pop(kw['session_id'],None)
        if pending:
            assert pending['task'].task_id==kw['expected_task_id']
            pending['on_terminal']({'status':'cancelled','reason':'Stopped from Winglet'})
        return {'interrupted':True}


@pytest.fixture
def room_env(tmp_path,monkeypatch):
    monkeypatch.setenv('HERMES_HOME',str(tmp_path/'hermes'))
    store=Store(tmp_path/'winglet.db')
    owner,_=store.add_device('Owner','test',role='owner',verified=True)
    member,_=store.add_device('Reader','test',role='member',verified=True)
    hub=Hub(store,web_root=tmp_path/'web',bot_info=lambda:{'title':'Main'})
    hub.bots_provider=lambda:{'bots':[{'name':'ops','title':'Ops','served':True},
                                    {'name':'quiet','title':'Quiet','served':False}],'multiplex':True}
    worker=make_service(SimpleNamespace(_methods={},_sessions={},_sessions_lock=threading.Lock()),tmp_path)
    rpc=RPC()
    worker.rpc=worker.runtime.rpc=rpc
    worker.local_profiles=lambda:('default','ops')
    worker.runtime.poll_interval_seconds=.02
    worker.runtime.active_poll_interval_seconds=.01
    worker.start()
    rooms=Rooms(hub,worker,tmp_path/'rooms-meta.db')
    yield rooms,store.get_device(owner['id']),store.get_device(member['id']),rpc
    assert worker.stop(timeout=5)
    store.close()


def create(rooms,owner):
    return rooms.mutate(owner,'create','',{'operation_id':'create-operation-123','title':'Release room','bots':['default','ops']})['id']


def wait_for(predicate):
    until=time.monotonic()+5
    while time.monotonic()<until:
        if predicate(): return
        time.sleep(.01)
    raise AssertionError('Room did not settle')


def test_real_room_dispatch_is_addressed_durable_and_idempotent(room_env):
    rooms,owner,member,rpc=room_env
    rid=create(rooms,owner)
    assert create(rooms,owner)==rid
    request={'operation_id':'send-operation-123','revision':1,'text':'@ops inspect the release'}
    assert rooms.mutate(owner,'send',rid,request)=={'accepted':True}
    wait_for(lambda: any(e['kind']=='message.member' for e in rooms.log(owner,rid)['events']))
    assert rooms.mutate(owner,'send',rid,request)=={'accepted':True}
    assert [call['profile'] for call in rpc.calls]==['ops']
    log=rooms.log(owner,rid)
    user=[e for e in log['events'] if e['kind']=='message.user']
    assert len(user)==1 and user[0]['actor']['id']=='winglet:'+owner['id']
    assert all(call['source']=='bot_room' for call in rpc.calls)
    assert rooms.listing(member)['rooms']==[]
    with pytest.raises(RoomError): rooms.log(member,rid)


def test_member_read_grants_do_not_grant_execution_and_revocation_is_immediate(room_env):
    rooms,owner,member,rpc=room_env
    rid=create(rooms,owner)
    rooms.mutate(owner,'update',rid,{'operation_id':'share-operation-123','revision':1,'readers':[member['id']]})
    state=rooms.state(member,rid)
    assert not state['can_send'] and not state['member_write_supported']
    for action in ('send','stop','retry','approve','update','create'):
        with pytest.raises(RoomError) as error:
            rooms.mutate(member,action,rid,{'operation_id':'member-operation-123'})
        assert error.value.status==403
    cursor=state['latest']
    rooms.mutate(member,'seen',rid,{'operation_id':'seen-operation-123','cursor':cursor})
    assert not rooms.state(member,rid)['unread']
    rooms.mutate(owner,'update',rid,{'operation_id':'revoke-operation-123','revision':2,'readers':[]})
    with pytest.raises(RoomError): rooms.state(member,rid)
    with pytest.raises(RoomError):
        rooms.mutate(member,'seen',rid,{'operation_id':'seen-operation-123','cursor':cursor})


def test_unaddressed_unavailable_and_stale_requests_never_dispatch(room_env):
    rooms,owner,_,rpc=room_env
    rid=create(rooms,owner)
    for text,revision in [('hello room',1),('@nobody hello',1),('@ops hello',0)]:
        with pytest.raises(RoomError):
            rooms.mutate(owner,'send',rid,{'operation_id':'reject-operation-123','revision':revision,'text':text})
    with pytest.raises(RoomError):
        rooms.mutate(owner,'create','',{'operation_id':'invalid-create-123','title':'Broken','bots':['default','quiet']})
    assert not rpc.calls


def test_stop_and_roster_change_preserve_old_transcript(room_env):
    rooms,owner,_,rpc=room_env
    rid=create(rooms,owner)
    rpc.hold=True
    rooms.mutate(owner,'send',rid,{'operation_id':'held-operation-123','revision':1,'text':'@ops inspect'})
    wait_for(lambda:bool(rpc.pending))
    rooms.mutate(owner,'stop',rid,{'operation_id':'stop-operation-123'})
    wait_for(lambda:not rooms.state(owner,rid)['driver']['working'])
    assert not rpc.pending
    rooms.mutate(owner,'update',rid,{'operation_id':'roster-operation-123','revision':1,'bots':['ops','default']})
    assert rooms.state(owner,rid)['epoch_count']==2
    page=rooms.log(owner,rid)
    assert any(e['kind']=='message.user' for e in page['events'])
    assert page['has_more'] and page['cursor']==[1,0]
    assert rooms.log(owner,rid,*page['cursor'])['cursor'][0]==1


def test_restart_replays_receipts_without_new_dispatch(room_env):
    rooms,owner,_,rpc=room_env
    rid=create(rooms,owner)
    request={'operation_id':'durable-operation-123','revision':1,'text':'@main review'}
    rooms.mutate(owner,'send',rid,request)
    wait_for(lambda:any(e['kind']=='message.member' for e in rooms.log(owner,rid)['events']))
    restarted=Rooms(rooms.hub,rooms.worker,rooms.path)
    assert restarted.mutate(owner,'send',rid,request)=={'accepted':True}
    assert len(rpc.calls)==1
    changed={**request,'text':'@main changed request'}
    with pytest.raises(RoomError): restarted.mutate(owner,'send',rid,changed)
    rooms.hub.store.add_device('Other owner','test',role='owner',verified=True)
    rooms.hub.store.update_device(owner['id'],role='member')
    with pytest.raises(RoomError): restarted.mutate(owner,'send',rid,request)


def test_real_session_rpc_creates_room_identity_and_refuses_private_title_collision(room_env,tmp_path,monkeypatch):
    from tui_gateway import server
    from plugin.rooms_hermes import build_worker
    rooms,owner,_,_=room_env
    db=SessionStore(tmp_path/'session-guard')
    monkeypatch.setattr(server,'_get_db',lambda:db.handle)
    # The server caches its launch home at import; other integration tests may
    # have imported it under a different disposable HERMES_HOME.
    # Hermes 1.1 resolves the 'default' profile from HERMES_HOME, so move both together or it looks in the real home.
    monkeypatch.setenv('HERMES_HOME',str(tmp_path/'hermes'))
    (tmp_path/'hermes').mkdir(exist_ok=True)
    # ...and the default-profile root is computed from the machine's real home when the temp folder sits under it.
    from hermes_cli import profiles as hermes_profiles
    monkeypatch.setattr(hermes_profiles,'_get_default_hermes_home',lambda:tmp_path/'hermes',raising=False)
    monkeypatch.setattr(server,'_hermes_home',str(tmp_path/'hermes'))
    monkeypatch.setattr(server,'_sessions',{})
    monkeypatch.setattr(server,'_sessions_lock',threading.Lock())
    monkeypatch.setattr(server,'_schedule_agent_build',lambda sid:None)
    monkeypatch.setattr(server,'_schedule_session_cap_enforcement',lambda:None)
    adapter=SimpleNamespace(_bots_state=lambda:{'bots':[]})
    worker=build_worker(adapter,tmp_path/'guard-runtime.db',rooms.hub)
    try:
        created=worker.rpc.create(profile='default',title='Group: opaque-test-room',source='bot_room')
        record=worker.rpc._session_record(created['session_id'])
        assert record['source']=='bot_room' and record['room_plumbing'] and record['pending_hidden']
        db.create_session(record['session_key'],source='bot_room')
        db.set_session_hidden(record['session_key'],True)
        record.pop('pending_hidden')  # consumed when the first real prompt persists
        worker.rpc._guard('default',created['session_id'])
        db.create_session('private-collision',source='winglet')
        db.set_session_title('private-collision','Group: collision')
        with pytest.raises(RuntimeError,match='private session'):
            worker.rpc.resolve_exact(profile='default',title='Group: collision',source='bot_room')
        with pytest.raises(RuntimeError,match='non-room'):
            worker.rpc.resume(profile='default',session_id='private-collision',source='bot_room')
    finally:
        assert worker.stop(timeout=5)
        db.close()


def test_live_author_revocation_stops_held_turn_without_a_manual_policy_cycle(room_env,tmp_path):
    from plugin.rooms_hermes import build_worker
    rooms,owner,_,_=room_env
    rooms.hub.store.add_device('Remaining owner','test',role='owner',verified=True)
    adapter=SimpleNamespace(_bots_state=lambda:{'bots':[{'name':'ops','served':True}]})
    runtime_dir=tmp_path/'live-revocation'
    runtime_dir.mkdir()
    worker=build_worker(adapter,runtime_dir/'rooms-runtime.sqlite',rooms.hub)
    held=RPC();held.hold=True
    worker.install_rpc(held)
    scoped=Rooms(rooms.hub,worker,runtime_dir/'rooms-meta.sqlite')
    worker.runtime.poll_interval_seconds=.02
    worker.runtime.active_poll_interval_seconds=.01
    worker.start()
    try:
        rid=create(scoped,owner)
        scoped.mutate(owner,'send',rid,{'operation_id':'live-revoke-turn-123','revision':1,'text':'@ops wait'})
        wait_for(lambda:bool(held.pending))
        assert worker.rpc is worker.runtime.rpc
        rooms.hub.store.update_device(owner['id'],role='member')
        # No explicit prepare_room/Stop call here: only the real observation loop.
        wait_for(lambda:not held.pending)
        with scoped._db() as db:
            row=db.execute('SELECT epochs FROM winglet_rooms WHERE id=?',(rid,)).fetchone()
        upstream_id=json.loads(row[0])[-1]
        wait_for(lambda:not worker.status(upstream_id)['working'])
        assert worker.status(upstream_id)['counts'].get('cancelled')==1
        assert len(held.calls)==1
    finally:
        assert worker.stop(timeout=5)


def test_offline_roster_member_does_not_block_archive_or_access_revocation(room_env):
    rooms,owner,member,rpc=room_env
    rid=create(rooms,owner)
    rooms.mutate(owner,'update',rid,{'operation_id':'offline-share-1234','revision':1,'readers':[member['id']]})
    rooms.hub.bots_provider=lambda:{'bots':[{'name':'ops','title':'Ops','served':False}],'multiplex':True}
    rooms.hub.bots_state(fresh=True)
    rooms.mutate(owner,'update',rid,{'operation_id':'offline-archive-1234','revision':2,'archived':True,'readers':[]})
    assert rooms.state(owner,rid)['archived']
    with pytest.raises(RoomError): rooms.state(member,rid)


def test_real_prompt_submit_dispatches_isolated_room_session_without_a_provider(room_env,tmp_path,monkeypatch):
    from tui_gateway import server
    from tui_gateway import launch_profile_policy
    from agent import secret_scope
    from plugin.rooms_hermes import build_worker
    rooms,owner,_,_=room_env
    ops_home=tmp_path/'hermes'/'profiles'/'ops'
    ops_home.mkdir(parents=True)
    (ops_home/'config.yaml').write_text('model: {}\n',encoding='utf-8')
    db=SessionStore(tmp_path/'real-room-submit')
    monkeypatch.setattr(server,'_get_db',lambda:db.handle)
    # Hermes 1.1 resolves the 'default' profile from HERMES_HOME, so move both together or it looks in the real home.
    monkeypatch.setenv('HERMES_HOME',str(tmp_path/'hermes'))
    (tmp_path/'hermes').mkdir(exist_ok=True)
    # ...and the default-profile root is computed from the machine's real home when the temp folder sits under it.
    from hermes_cli import profiles as hermes_profiles
    monkeypatch.setattr(hermes_profiles,'_get_default_hermes_home',lambda:tmp_path/'hermes',raising=False)
    monkeypatch.setattr(server,'_hermes_home',str(tmp_path/'hermes'))
    # Exercise real multi-profile activation, then restore process-wide state
    # so this disposable host does not scope the tests that follow it.
    monkeypatch.setattr(server,'_served_profile_homes',set())
    monkeypatch.setattr(launch_profile_policy,'_snapshot',None)
    monkeypatch.setattr(secret_scope,'_MULTIPLEX_ACTIVE',secret_scope._MULTIPLEX_ACTIVE)
    monkeypatch.setattr(server,'_sessions',{})
    monkeypatch.setattr(server,'_sessions_lock',threading.RLock())
    monkeypatch.setattr(server,'_schedule_agent_build',lambda sid:None)
    monkeypatch.setattr(server,'_schedule_session_cap_enforcement',lambda:None)
    monkeypatch.setattr(server,'_start_agent_build',lambda *args:None)
    calls=[]
    def non_network_agent(rid,sid,session,text,kind,metadata,on_terminal,author,images=None):  # images: added in Hermes 0.22.7
        calls.append((session['session_key'],session['source'],text))
        # Run the real completion hook that commits the session's pending room
        # title. Skipping it would make the next turn create another session.
        server._after_complete_turn(sid,session,SimpleNamespace(tts_queue=object()),'')
        with session['history_lock']:
            session['running']=False
        on_terminal({'status':'settled','text':'Reply from the non-network test agent'})
    import inspect
    # Hermes calls this by position. A stand-in that takes fewer arguments than Hermes now passes fails far from
    # the cause (it did on 0.22.7), so check it here.
    real=[p for p in inspect.signature(server._run_after_agent_ready).parameters.values() if p.kind in (p.POSITIONAL_ONLY,p.POSITIONAL_OR_KEYWORD)]
    try: inspect.signature(non_network_agent).bind(*range(len(real)))
    except TypeError as exc: raise AssertionError(f'the test stand-in for Hermes takes fewer arguments than the {len(real)} Hermes passes: {exc}') from exc
    monkeypatch.setattr(server,'_run_after_agent_ready',non_network_agent)
    directory=tmp_path/'real-submit';directory.mkdir()
    adapter=SimpleNamespace(_bots_state=lambda:{'bots':[{'name':'ops','served':True}]})
    worker=build_worker(adapter,directory/'rooms-runtime.sqlite',rooms.hub)
    scoped=Rooms(rooms.hub,worker,directory/'rooms-meta.sqlite')
    worker.runtime.poll_interval_seconds=.02
    worker.runtime.active_poll_interval_seconds=.01
    worker.start()
    try:
        rid=create(scoped,owner)
        for index,handle in enumerate(('main','main','ops','ops')):
            scoped.mutate(owner,'send',rid,{'operation_id':f'real-submit-turn-{index}-123','revision':1,'text':f'@{handle} inspect this isolated room'})
            wait_for(lambda:len(calls)>index)
            # Wait for the recorded reply, not only for the driver to report idle: a new message sent while the
            # last reply is still being recorded cancels that turn in Hermes 1.1 (failed on a busy machine).
            wait_for(lambda:sum(e['kind']=='message.member' for e in scoped.log(owner,rid)['events'])==index+1
                     and not scoped.state(owner,rid)['driver']['working'])
        assert len(calls)==4 and all(source=='bot_room' for _,source,_ in calls)
        assert calls[0][0]==calls[1][0] and calls[2][0]==calls[3][0]
        assert calls[0][0]!=calls[2][0]
        row=db.row(calls[0][0])
        assert row['source']=='bot_room' and row['hidden']
        ops_db=SessionStore(ops_home)
        try:
            ops_row=ops_db.row(calls[2][0])
            assert ops_row['source']=='bot_room' and ops_row['hidden']
            assert db.row(calls[2][0]) is None
            assert ops_db.row(calls[0][0]) is None
        finally:
            ops_db.close()
        with pytest.raises(RuntimeError,match='another bot profile'):
            worker.rpc._guard('ops',next(key for key,value in server._sessions.items() if value['session_key']==calls[0][0]))
        assert sum(e['kind']=='message.member' for e in scoped.log(owner,rid)['events'])==4
    finally:
        assert worker.stop(timeout=5)
        db.close()


def test_build_worker_constructs_on_this_hermes_and_turns_the_rooms_flags_on(room_env,tmp_path):
    from plugin.rooms_hermes import build_worker
    rooms,owner,_,_=room_env
    adapter=SimpleNamespace(_bots_state=lambda:{'bots':[]})
    (tmp_path/'flags').mkdir()
    worker=build_worker(adapter,tmp_path/'flags'/'rooms-runtime.sqlite',rooms.hub)
    try:
        if takes_store(HostedRoomService):
            # Hermes 1.1: the service owns a Persistence store, and Winglet's rooms are not in the user's profile.
            assert worker.store is not None and worker.placement=='profile'
            assert str(worker.db_path).startswith(str(tmp_path/'flags'))
        worker.start()
        scoped=Rooms(rooms.hub,worker,tmp_path/'flags'/'rooms-meta.sqlite')
        hub=scoped.hub
        saved=hub.rooms
        hub.rooms=scoped
        try:
            wait_for(scoped.available)
            features=hub.features()
            assert {k:features[k] for k in ('rooms','room_mentions','project_rooms','project_rooms_sync')}=={k:True for k in ('rooms','room_mentions','project_rooms','project_rooms_sync')}
            assert features['rooms_member_write'] is False
        finally:
            hub.rooms=saved
    finally:
        assert worker.stop(timeout=5)


def test_the_rooms_flags_are_off_when_the_worker_cannot_be_built(room_env,tmp_path):
    rooms,_,_,_=room_env
    saved=rooms.hub.rooms
    rooms.hub.rooms=None
    try:
        features=rooms.hub.features()
        assert not any(features[k] for k in ('rooms','room_mentions','project_rooms','project_rooms_sync','rooms_member_write'))
    finally:
        rooms.hub.rooms=saved


@pytest.mark.skipif(not takes_store(HostedRoomService),reason='the room store API arrived in Hermes 1.1')
def test_author_check_and_send_dedupe_read_through_the_store_not_the_room_file(room_env,tmp_path,monkeypatch):
    from plugin import rooms_hermes
    from plugin.rooms_hermes import build_worker
    rooms,owner,_,_=room_env
    directory=tmp_path/'viastore';directory.mkdir()
    adapter=SimpleNamespace(_bots_state=lambda:{'bots':[{'name':'ops','served':True}]})
    worker=build_worker(adapter,directory/'rooms-runtime.sqlite',rooms.hub)
    held=RPC();held.hold=True
    worker.install_rpc(held)
    scoped=Rooms(rooms.hub,worker,directory/'rooms-meta.sqlite')
    worker.runtime.poll_interval_seconds=.02
    worker.runtime.active_poll_interval_seconds=.01
    worker.start()
    try:
        rid=create(scoped,owner)
        request={'operation_id':'via-store-turn-1234567','revision':1,'text':'@ops check'}
        scoped.mutate(owner,'send',rid,request)
        wait_for(lambda:bool(held.pending))
        with scoped._db() as db:
            upstream=json.loads(db.execute('SELECT epochs FROM winglet_rooms WHERE id=?',(rid,)).fetchone()[0])[-1]
        def refuse(*a,**k): raise AssertionError('the room file was opened directly with sqlite')
        with monkeypatch.context() as patched:
            patched.setattr(rooms_hermes,'sqlite3',SimpleNamespace(connect=refuse))
            assert worker.author_allowed(upstream) is True
            # A retry of the same request is recognised from the store, not by opening the room file.
            assert scoped.mutate(owner,'send',rid,request)=={'accepted':True}
            rooms.hub.store.add_device('Remaining owner','test',role='owner',verified=True)
            rooms.hub.store.update_device(owner['id'],role='member')
            assert worker.author_allowed(upstream) is False
    finally:
        assert worker.stop(timeout=5)


def store_room_env(rooms,tmp_path,name):
    """A real worker on its own Hermes 1.1 store, with a held bot turn, plus the Rooms wrapper around it."""
    from plugin.rooms_hermes import build_worker
    directory=tmp_path/name;directory.mkdir()
    adapter=SimpleNamespace(_bots_state=lambda:{'bots':[{'name':'ops','served':True}]})
    worker=build_worker(adapter,directory/'rooms-runtime.sqlite',rooms.hub)
    held=RPC();held.hold=True
    worker.install_rpc(held)
    scoped=Rooms(rooms.hub,worker,directory/'rooms-meta.sqlite')
    worker.runtime.poll_interval_seconds=.02
    worker.runtime.active_poll_interval_seconds=.01
    worker.start()
    return worker,scoped,held


def upstream_id(scoped,rid):
    with scoped._db() as db:
        return json.loads(db.execute('SELECT epochs FROM winglet_rooms WHERE id=?',(rid,)).fetchone()[0])[-1]


@pytest.mark.skipif(not takes_store(HostedRoomService),reason='the room store API arrived in Hermes 1.1')
def test_the_worker_only_schedules_rooms_winglet_made(room_env,tmp_path):
    """A room that sits in the same store but is not in Winglet's room list (a dashboard room) is never adopted."""
    rooms,owner,_,_=room_env
    worker,scoped,held=store_room_env(rooms,tmp_path,'bindings')
    try:
        rid=create(scoped,owner)
        worker.create_room(room_id='dashboard-room-1',name='Not a Winglet room',members=scoped._members(['default','ops']))
        scheduled={binding.room_id for binding in worker.bindings()}
        assert scheduled=={upstream_id(scoped,rid)}
        # Archiving a Winglet room takes it out of the schedule too.
        scoped.mutate(owner,'update',rid,{'operation_id':'archive-operation-1234','revision':1,'archived':True})
        assert not {binding.room_id for binding in worker.bindings()}
    finally:
        assert worker.stop(timeout=5)


@pytest.mark.skipif(not takes_store(HostedRoomService),reason='the room store API arrived in Hermes 1.1')
def test_a_retry_after_a_crash_is_recognised_from_the_recorded_event_and_not_refused_as_busy(room_env,tmp_path):
    """The room event was written, the receipt was not (a crash in between). The retry must be answered as already
    accepted even though the room is busy, and the same event ID with different text must be refused."""
    from plugin.rooms_hermes import accepted_payload
    rooms,owner,_,_=room_env
    worker,scoped,held=store_room_env(rooms,tmp_path,'dedupe')
    try:
        rid=create(scoped,owner)
        active=upstream_id(scoped,rid)
        request={'operation_id':'crash-retry-operation-1','revision':1,'text':'@ops first'}
        scoped.mutate(owner,'send',rid,request)
        wait_for(lambda:bool(held.pending))                   # the room is busy with that turn
        event_id=scoped._opaque(owner,request['operation_id'],'send')
        assert accepted_payload(worker,active,event_id)['text']=='@ops first'
        assert accepted_payload(worker,active,'no-such-event-id') is None
        with scoped._db() as db:                              # the crash: the receipt never committed
            db.execute('DELETE FROM winglet_room_ops WHERE id=?',(request['operation_id'],))
        assert scoped.mutate(owner,'send',rid,request)=={'accepted':True}
        with scoped._db() as db:
            db.execute('DELETE FROM winglet_room_ops WHERE id=?',(request['operation_id'],))
        with pytest.raises(RoomError,match='another message'):
            scoped.mutate(owner,'send',rid,{**request,'text':'@ops something else'})
        # A genuinely new request is still held back while the room is busy.
        with pytest.raises(RoomError,match='Wait for this room turn'):
            scoped.mutate(owner,'send',rid,{'operation_id':'a-new-operation-12345','revision':1,'text':'@ops second'})
    finally:
        assert worker.stop(timeout=5)


@pytest.mark.skipif(not takes_store(HostedRoomService),reason='the room store API arrived in Hermes 1.1')
def test_the_author_of_a_message_buried_under_many_events_is_still_found_and_revoked(room_env,tmp_path):
    rooms,owner,_,_=room_env
    worker,scoped,held=store_room_env(rooms,tmp_path,'buried')
    try:
        rid=create(scoped,owner)
        active=upstream_id(scoped,rid)
        scoped.mutate(owner,'send',rid,{'operation_id':'buried-operation-12345','revision':1,'text':'@ops hello'})
        wait_for(lambda:bool(held.pending))
        args,kwargs=room_target(worker)
        state=hosted_rooms.room_state(*args,room_id=active,**kwargs)
        for number in range(130):                             # more than one page of events after the human message
            hosted_rooms.rename_room(*args,room_id=active,event_id=f'rename-{number:04d}-padding',name=f'Name {number}',**kwargs)
        assert hosted_rooms.room_state(*args,room_id=active,**kwargs)['latest_seq']-state['latest_seq']>=130
        assert worker.author_allowed(active) is True
        rooms.hub.store.add_device('Remaining owner','test',role='owner',verified=True)
        rooms.hub.store.update_device(owner['id'],role='member')
        assert worker.author_allowed(active) is False
    finally:
        assert worker.stop(timeout=5)
