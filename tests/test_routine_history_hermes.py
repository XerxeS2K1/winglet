"""Provider-free integration with the CI-pinned Hermes scheduler and SQLite ledger."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

executions=pytest.importorskip('cron.executions')
from cron import jobs
from hermes_constants import set_hermes_home_override, reset_hermes_home_override
from plugin import hermes_api
from plugin.routine_history import RoutineHistory


def make_session(home,session_id,source):
    """A session record in the profile's real store: the storage interface (Hermes 1.1+) or SessionDB."""
    try:
        from persistence_assembly import open_persistence, profile_scope
        from persistence.conversation.sessions import NewSession
    except ImportError:
        from hermes_state import SessionDB
        db=SessionDB(db_path=home/'state.db')
        db.create_session(session_id,source=source)
        db.close()
        return
    store=open_persistence(profile_scope(home=home),eager=True)
    try: store.sessions.create(NewSession(session_id=session_id,source=source))
    finally: store.close()


def record_unified_run(home,job_id,execution_id):
    """A scheduler fire as Hermes 1.1 records it: a source='cron' session under a runtime-minted ``local-*`` id,
    admitted by the scheduler principal as ``cron:<job>:<execution>`` (what ``gateway/session_cron.py`` writes).
    Only the public storage interface is used. Returns the session id."""
    from persistence_assembly import open_persistence, profile_scope
    from persistence.authority.bindings import cron_request_id, local_session_id
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
    from persistence.conversation.sessions import NewSession
    request_id=cron_request_id(job_id,execution_id)
    session_id=str(local_session_id(str(home),CRON_PRINCIPAL_ID,request_id))
    store=open_persistence(profile_scope(home=home),eager=True)
    try:
        epoch=store.runtime.begin_epoch(instance_id='winglet-test')
        store.sessions.create(NewSession(session_id=session_id,source='cron'))
        store.admissions.admit(epoch=epoch,principal_id=CRON_PRINCIPAL_ID,session_id=session_id,
                               request_id=request_id,payload={'text':''})
        identity=store.sessions.cron_run_identity(session_id)
        assert (identity.cron_job_id,identity.cron_execution_id)==(job_id,execution_id)  # Hermes itself calls it this run
    finally: store.close()
    return session_id


@pytest.fixture
def profile(tmp_path,monkeypatch):
    home=tmp_path/'synthetic-profile'; home.mkdir()
    monkeypatch.setenv('HERMES_HOME',str(home))
    monkeypatch.setenv('HERMES_DISABLE_LAZY_INSTALLS','1')
    monkeypatch.setattr(executions,'EXECUTIONS_FILE',None)
    token=set_hermes_home_override(home)
    with jobs.use_cron_store(home):
        try: yield home
        finally: reset_hermes_home_override(token)


def test_real_ledger_claim_running_finish_and_readonly_source(profile):
    job=jobs.create_job('Synthetic prompt','every 1h',name='Ledger test',deliver='local')
    run=executions.create_execution(job['id'],source='builtin',scheduled_instant='2026-10-25T10:00:00Z')
    first=hermes_api.routine_history_source(job['id'])
    assert first['executions'][0]['id']==run['id'] and first['executions'][0]['status']=='claimed'
    executions.mark_execution_running(run['id'])
    session_id='cron_'+job['id']+'_20261025_100000'
    make_session(profile,session_id,'cron')
    output=jobs.save_job_output(job['id'],'# Cron Job: Ledger test\n\n## Prompt\n\nSynthetic prompt\n\n## Response\n\nSynthetic result')
    executions.finish_execution(run['id'],success=True,delivery_outcome='local')
    before=(profile/'cron/executions.db').read_bytes()
    observed=hermes_api.routine_history_source(job['id'])
    assert (profile/'cron/executions.db').read_bytes()==before
    assert observed['executions'][0]['status']=='completed' and observed['sessions'][0]['id']==session_id
    h=RoutineHistory(profile/'mirror.db')
    try:
        h.sync(None,observed)
        row=h.detail(None,job['id'],run['id'])
        assert row['status']=='completed' and row['session_id']==session_id and 'Synthetic result' in row['output']
        jobs.remove_job(job['id'])
        assert not output.exists()
        h.sync(None,hermes_api.routine_history_source(job['id']))
        assert h.detail(None,job['id'],run['id'])['archived']
        assert 'Synthetic result' in h.detail(None,job['id'],run['id'])['output']
    finally: h.close()


@pytest.mark.parametrize('exit_code,status',[(0,'completed'),(7,'failed')])
def test_actual_scheduler_script_outcome(profile,monkeypatch,exit_code,status):
    from cron import scheduler
    # Dispatch stays in this test process; the real script runner/save/terminal lifecycle runs.
    monkeypatch.setattr(scheduler,'_launch_external_cron_worker',lambda job:False)
    (profile/'scripts').mkdir()
    script=profile/'scripts/synthetic.py'; script.write_text(f"print('synthetic script evidence')\nraise SystemExit({exit_code})\n")
    job=jobs.create_job(None,'every 1h',name='Script test',deliver='local',script=str(script),
                        interpreter=sys.executable,no_agent=True,workdir=str(profile))
    assert scheduler.run_one_job(job)
    observed=hermes_api.routine_history_source(job['id'])
    assert len(observed['executions'])==1
    row=observed['executions'][0]
    assert row['status']==status and row['source']=='direct'
    h=RoutineHistory(profile/'mirror.db')
    try:
        h.sync(None,observed); detail=h.detail(None,job['id'],row['id'])
        assert detail['status']==status and detail['trigger']=='manual'
        assert 'synthetic script evidence' in detail['output']
        assert not detail.get('session_id')
    finally: h.close()


def test_exited_real_owner_is_interrupted_without_rewriting_native_ledger(profile):
    child="from cron.executions import create_execution,mark_execution_running; r=create_execution('crashed',source='direct'); mark_execution_running(r['id']); print(r['id'])"
    result=subprocess.run([sys.executable,'-c',child],env={**os.environ,'HERMES_HOME':str(profile)},
                          capture_output=True,text=True,timeout=30,check=True)
    run_id=result.stdout.strip().splitlines()[-1]
    observed=hermes_api.routine_history_source('crashed')
    assert observed['executions'][0]['owner_gone']
    assert observed['executions'][0]['status']=='running'
    h=RoutineHistory(profile/'mirror.db')
    try:
        h.sync(None,observed)
        assert h.detail(None,'crashed',run_id)['status']=='interrupted'
        assert executions.get_execution(run_id)['status']=='running'
    finally: h.close()


def test_observer_does_not_repair_or_initialize_upstream(profile):
    (profile/'cron').mkdir()
    path=profile/'cron/jobs.json'; path.write_text('{"jobs": "corrupt synthetic shape"}')
    before=path.read_bytes()
    with pytest.raises(hermes_api.HermesUnavailable): hermes_api.routine_history_source()
    assert path.read_bytes()==before and not (profile/'cron/executions.db').exists()
    path.write_text('{"jobs": []}')
    assert hermes_api.routine_history_source()['executions']==[]
    assert not (profile/'cron/executions.db').exists()


def test_artifact_cap_and_path_refusal(profile):
    job=jobs.create_job('Synthetic','every 1h',deliver='local')
    output=jobs.save_job_output(job['id'],'x'*70000+'token=do-not-expose')
    observed=hermes_api.routine_history_source(job['id'])
    assert len(observed['outputs'][0]['text'])==65536 and observed['outputs'][0]['truncated']
    for value in ['../private','bad/path','..','a'*129]:
        with pytest.raises(hermes_api.HermesRefused): hermes_api.routine_history_source(value)


def test_native_terminal_pruning_supplies_trusted_finish_coverage(profile,monkeypatch):
    from datetime import datetime, timezone, timedelta
    monkeypatch.setattr(executions,'MAX_TERMINAL_EXECUTIONS',2)
    base=datetime(2026,10,25,10,0,tzinfo=timezone.utc)
    records=[]
    for index in range(3):
        monkeypatch.setattr(executions,'_hermes_now',lambda index=index:base+timedelta(seconds=index*30))
        row=executions.create_execution('job',source='builtin')
        executions.mark_execution_running(row['id'])
        records.append(executions.finish_execution(row['id'],success=True))
    observed=hermes_api.routine_history_source('job')
    assert {r['id'] for r in observed['executions']}=={r['id'] for r in records[1:]}
    assert observed['complete_executions'] and observed['complete_records']
    assert observed['coverage_from']==records[1]['finished_at']


def test_missing_readsafe_native_primitive_disables_feature(monkeypatch):
    assert hermes_api.routine_history_available()
    monkeypatch.setattr(jobs,'_normalize_job_record',None)
    assert not hermes_api.routine_history_available()


def test_a_run_recorded_by_hermes_1_1_shows_up_in_history(profile):
    """Hermes 1.1 files a fire under a ``local-*`` id, not ``cron_<job>_<time>``; the history must still find it."""
    pytest.importorskip('persistence_assembly',reason='the Hermes 1.1 storage interface')
    job=jobs.create_job('Synthetic prompt','every 1h',name='Unified run',deliver='local')
    other=jobs.create_job('Other prompt','every 1h',name='Other job',deliver='local')
    run=executions.create_execution(job['id'],source='builtin')
    executions.mark_execution_running(run['id'])
    session_id=record_unified_run(profile,job['id'],run['id'])
    other_session=record_unified_run(profile,other['id'],executions.create_execution(other['id'],source='builtin')['id'])
    jobs.save_job_output(job['id'],'# Cron Job: Unified run\n\n## Prompt\n\nSynthetic prompt\n\n## Response\n\nSynthetic result')
    executions.finish_execution(run['id'],success=True,delivery_outcome='local')
    assert hermes_api.routine_history_available()
    observed=hermes_api.routine_history_source(job['id'])
    assert [row['id'] for row in observed['sessions']]==[session_id]  # this job's run only
    assert observed['sessions'][0]['source']=='cron' and observed['sessions'][0]['job_id']==job['id']
    assert other_session not in {row['id'] for row in observed['sessions']}
    h=RoutineHistory(profile/'mirror.db')
    try:
        h.sync(None,observed)
        assert h.detail(None,job['id'],run['id'])['session_id']==session_id
    finally: h.close()
