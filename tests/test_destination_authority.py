"""Synthetic-only completeness, preimage and cross-process fence qualification."""
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys

import pytest
import destination_authority as gate
import request_execution_plans as plans
import request_plan_refresh as refresh
from test_request_execution_plans import env, digest

FIXTURE=Path(__file__).parent/'fixtures/destination-fence-model-v66-plain-request-lines.json'
FIXTURE_SHA='da159b08d72ff19d2a0ac37317e78f4fd0e7ca18cb57b5c930186f69c5905946'
INVENTORY=FIXTURE.with_name('destination-path-inventory-v66-plain-request-lines.json')
INVENTORY_SHA='b4b2e2d4633ebf825f6ffac5f850e1dccd76b72980edb6ecd8981f9c4a7f6908'
MODEL=json.loads(FIXTURE.read_text())
MEMBERS=[(kind,member) for kind in ('writer','reader') for member in MODEL[kind+'s']]


@pytest.fixture()
def case(env,monkeypatch):
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest()==FIXTURE_SHA
    assert hashlib.sha256(INVENTORY.read_bytes()).hexdigest()==INVENTORY_SHA
    assert MODEL['source_inventory_sha256']==INVENTORY_SHA
    assert hashlib.sha256(Path(gate.__file__).read_bytes()).hexdigest()==MODEL['gateway_sha256']
    c=env[1];refresh.init_schema(c);gate.init_schema(c)
    assert c.execute('SELECT COUNT(*) FROM destination_model_domains').fetchone()[0]==0
    state={'env':env,'manifest':copy.deepcopy(MODEL),'effects':0,'provider':0,'input_tamper':False}
    def no_network(*args,**kwargs):
        state['provider']+=1
        raise AssertionError('Provider/network access forbidden in offline fence test')
    monkeypatch.setattr(socket.socket,'connect',no_network);monkeypatch.setattr(socket,'getaddrinfo',no_network)
    yield state
    assert state['effects']==state['provider']==0
    env[5].update(destination_authority_fixture_sha256=FIXTURE_SHA,source_inventory_sha256=INVENTORY_SHA,
                  destination_effects=state['effects'],destination_provider_calls=state['provider'],
                  all_writer_fences=c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0],
                  modeled_writer_count=len(MODEL['writers']),modeled_reader_count=len(MODEL['readers']),
                  declared_synthetic_input_tamper=state['input_tamper'],live_coverage_qualified=False)


def enroll(case,missing=None,manifest=None):
    m=case['manifest'] if manifest is None else manifest;c=case['env'][1]
    gate.enroll(c,m,digest(m))
    for kind,member in MEMBERS:
        if (kind,member)!=missing:gate.register(c,m['domain_id'],kind,member,m['gateway_sha256'])
    return m['domain_id']


def closed(case):
    domain=enroll(case);gate.seal(case['env'][1],domain);return domain


def plan(case,snapshot=None):
    env=case['env'];_,c,uid,rid,fixture,_,_=env
    if snapshot is None:snapshot=gate.observe(c,case['manifest']['domain_id'])
    pins={key:snapshot[key] for key in plans._PRECONDITIONS};md=fixture['metadata']['selected']
    p=plans.prepare(c,rid,uid,expected_dispatch_attempt=0,metadata=md,metadata_sha256=digest(md),preconditions=pins)
    h=plans.claim(c,rid,uid,expected_revision=0,plan_sha256=p['plan_sha256'],worker_id='synthetic_plan_worker')
    p=plans.validate(c,h,metadata=md,metadata_sha256=digest(md),current_preconditions=pins)
    return {**p,'generation':0}


def reserve(case,p,expected=None,observed_preimage=None,**override):
    domain=case['manifest']['domain_id'];c=case['env'][1]
    args={'plan_generation':p['generation'],'plan_sha256':p['plan_sha256'],
          'expected':gate.observe(c,domain) if expected is None else expected,
          'observed_preimage':case['manifest']['preimage'] if observed_preimage is None else observed_preimage,
          'worker_id':'synthetic_fence_worker'}
    args.update(override)
    return gate.reserve(c,domain,p['request_id'],p['owner_id'],**args)


def test_source_inventory_has_actual_unfenced_writers_and_reader_unknowns(case):
    inventory=json.loads(INVENTORY.read_text());source=Path(__file__).resolve().parents[1]
    assert inventory['runtime_completeness']=='UNPROVED'
    assert not inventory['source_search_is_completeness_proof']
    assert len(inventory['writer_groups'])==14 and len(inventory['reader_domains'])==6
    assert {x['id'] for x in inventory['writer_groups']}==set(MODEL['writers'])
    assert {x['id'] for x in inventory['reader_domains']}==set(MODEL['readers'])
    assert all(not x['runtime_fenced'] for x in inventory['writer_groups'])
    assert all(not x['runtime_authority_complete'] for x in inventory['reader_domains'])
    for item in inventory['audited_python_files']+[pin for x in inventory['writer_groups']+inventory['reader_domains'] for pin in x['source_files']]:
        assert hashlib.sha256((source/item['path']).read_bytes()).hexdigest()==item['sha256']
    assert len(inventory['audited_python_files'])==114 and len(inventory['static_sink_calls'])==178
    from tools.source_inventory import sink_calls
    assert inventory['static_sink_calls']==sink_calls(source, [x['path'] for x in inventory['audited_python_files']])
    assert inventory['omitted_runtime_domains']
    for runtime in ['app.py','db.py','processor.py','monitor.py','retry_queue.py','arr_import.py','cleanup.py','identity_repair.py']:
        assert 'import destination_authority' not in (source/runtime).read_text()
    case['env'][5].update(source_writer_groups=14,source_reader_domains=6,audited_python_files=114,static_sink_calls=178)


def test_complete_closed_model_can_CAS_check_but_never_call_effect_adapter(case):
    domain=closed(case);c=case['env'][1];before=gate.observe(c,domain);p=plan(case);h=reserve(case,p,expected=before)
    for kind,member in MEMBERS:
        with pytest.raises(plans.PlanConflict):gate.enter(c,domain,kind,member,expected_generation=before[kind+'_generation'])
    checked=gate.check(c,h,observed_preimage=case['manifest']['preimage'])
    assert checked['model_coverage_checked'] and not checked['qualified_for_effects']
    with pytest.raises(plans.EffectsUnqualified):
        gate.require_effect_authority(c,checked)
        case['effects']+=1
    assert gate.observe(c,domain)=={**before,'fence_revision':1}
    assert c.execute('SELECT preimage FROM destination_model_domains').fetchone()[0]==case['manifest']['preimage']
    with pytest.raises(plans.PlanConflict):gate.check(c,h,observed_preimage=case['manifest']['preimage'])
    with pytest.raises(plans.PlanConflict):reserve(case,p,expected=before)
    case['env'][5].update(model_checked=True,all20_entrypoints_blocked=True,preimage_before_after_sha256=before['destination_sha256'],qualified_for_effects=False)


@pytest.mark.parametrize('kind,member',MEMBERS)
def test_every_omitted_writer_or_reader_gateway_prevents_completeness(case,kind,member):
    domain=enroll(case,missing=(kind,member));c=case['env'][1]
    assert c.execute('SELECT COUNT(*) FROM destination_model_events').fetchone()[0]==0
    with pytest.raises(plans.PlanConflict):gate.seal(c,domain)
    # Zero observed readers does not permit a fence even if supplied hashes agree.
    snapshot=gate._snapshot(gate._domain(c,domain)[0]);p=plan(case,snapshot)
    with pytest.raises(plans.PlanConflict):reserve(case,p,expected=snapshot)
    assert c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]==0


@pytest.mark.parametrize('domain',['cdn_bearer','external_nfs_handles','jellyfin_indexer','unlisted_admin_import','excluded_runtime_process'])
def test_unknown_reader_or_writer_blocks_even_empty_observations(case,domain):
    m=case['manifest'];m['unknown_domains']=[domain];enroll(case)
    assert case['env'][1].execute('SELECT COUNT(*) FROM destination_model_events').fetchone()[0]==0
    with pytest.raises(plans.PlanConflict):gate.seal(case['env'][1],m['domain_id'])


@pytest.mark.parametrize('field,value',[('mode','production'),('version',True),('readers',[]),('writers',[]),('domain_id','/media/library'),('gateway_sha256','bad'),('reader_generation',True),('writer_generation',-1),('readers',['x','x'])])
def test_fabricated_completeness_or_malformed_manifest_never_enrolls(case,field,value):
    m={**case['manifest'],field:value}
    with pytest.raises(plans.PlanConflict):gate.enroll(case['env'][1],m,digest(m))
    assert case['env'][1].execute('SELECT COUNT(*) FROM destination_model_domains').fetchone()[0]==0


def test_complete_boolean_gateway_mismatch_and_new_member_cannot_supply_authority(case):
    c=case['env'][1];m=case['manifest']
    with pytest.raises(plans.PlanConflict):gate.enroll(c,{**m,'complete':True},digest({**m,'complete':True}))
    gate.enroll(c,m,digest(m))
    with pytest.raises(plans.PlanConflict):gate.register(c,m['domain_id'],'writer',m['writers'][0],'0'*64)
    with pytest.raises(plans.PlanConflict):gate.register(c,m['domain_id'],'reader','unlisted_reader',m['gateway_sha256'])
    for kind,member in MEMBERS:gate.register(c,m['domain_id'],kind,member,m['gateway_sha256'])
    gate.seal(c,m['domain_id'])
    with pytest.raises(plans.PlanConflict):gate.register(c,m['domain_id'],'writer',m['writers'][0],m['gateway_sha256'])
    with pytest.raises(sqlite3.IntegrityError):c.execute('DELETE FROM destination_model_members')


@pytest.mark.parametrize('kind,member',MEMBERS)
def test_each_active_or_unknown_reader_writer_refuses_fence_without_expiry(case,kind,member):
    domain=closed(case);c=case['env'][1];before=gate.observe(c,domain)
    h=gate.enter(c,domain,kind,member,expected_generation=before[kind+'_generation']);p=plan(case)
    for unknown in [False,True]:
        if unknown:gate.finish(c,h,unknown=True)
        with pytest.raises(plans.PlanConflict):reserve(case,p)
        assert c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]==0
    with pytest.raises(plans.PlanConflict):gate.finish(c,h)
    with pytest.raises(plans.PlanConflict):gate.enter(c,domain,kind,member,expected_generation=gate.observe(c,domain)[kind+'_generation'])
    assert c.execute("SELECT COUNT(*) FROM destination_model_events WHERE state='unknown'").fetchone()[0]==1


@pytest.mark.parametrize('kind',['reader','writer'])
def test_explicit_completion_advances_generation_and_stale_plan_remains_refused(case,kind):
    domain=closed(case);c=case['env'][1];snapshot=gate.observe(c,domain);p=plan(case)
    h=gate.enter(c,domain,kind,case['manifest'][kind+'s'][0],expected_generation=snapshot[kind+'_generation'])
    gate.finish(c,h)
    assert gate.observe(c,domain)[kind+'_generation']==snapshot[kind+'_generation']+2
    with pytest.raises(plans.PlanConflict):gate.finish(c,h)
    with pytest.raises(plans.PlanConflict):reserve(case,p,expected=snapshot)
    with pytest.raises(plans.PlanConflict):reserve(case,p)


@pytest.mark.parametrize('field,value',[('destination_sha256','0'*64),('destination_revision',1),('reader_generation',8),('writer_generation',5),('fence_revision',1),('reader_generation',True)])
def test_exact_expected_preimage_revision_and_generation_mismatch_refused(case,field,value):
    domain=closed(case);c=case['env'][1];p=plan(case);before=gate.observe(c,domain)
    with pytest.raises(plans.PlanConflict):reserve(case,p,expected={**before,field:value})
    assert gate.observe(c,domain)==before
    assert c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]==0


def test_observed_preimage_bytes_are_required_not_just_caller_digest(case):
    domain=closed(case);c=case['env'][1];p=plan(case);before=gate.observe(c,domain)
    with pytest.raises(plans.PlanConflict):reserve(case,p,expected=before,observed_preimage='synthetic different bytes')
    assert gate.observe(c,domain)==before
    assert c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]==0


@pytest.mark.parametrize('field,value',[('preimage','synthetic foreign replacement'),('destination_revision',1),('reader_generation',8),('writer_generation',5)])
def test_changed_preimage_or_generations_after_reservation_refuse_check(case,field,value):
    domain=closed(case);c=case['env'][1];p=plan(case);h=reserve(case,p)
    # Explicit synthetic adversarial preimage, not a product effect or adapter.
    c.execute('UPDATE destination_model_domains SET '+field+'=? WHERE domain_id=?',(value,domain));case['input_tamper']=True
    before=tuple(c.execute('SELECT * FROM destination_model_domains').fetchone())
    with pytest.raises(plans.PlanConflict):gate.check(c,h,observed_preimage=case['manifest']['preimage'])
    assert tuple(c.execute('SELECT * FROM destination_model_domains').fetchone())==before
    assert c.execute('SELECT revision FROM destination_model_fences').fetchone()[0]==0


@pytest.mark.parametrize('field,value',[('worker_id','stale_worker'),('owner_id',999),('owner_id',True),('plan_generation',True),('plan_generation',1),('plan_sha256','0'*64),('fence_revision',0),('fence_revision',True),('revision',True),('binding_sha256','0'*64)])
def test_substituted_or_stale_fence_handle_cannot_check(case,field,value):
    closed(case);c=case['env'][1];p=plan(case);h=reserve(case,p)
    with pytest.raises(plans.PlanConflict):gate.check(c,{**h,field:value},observed_preimage=case['manifest']['preimage'])
    assert c.execute('SELECT revision FROM destination_model_fences').fetchone()[0]==0


@pytest.mark.parametrize('change',['disabled','denied','unknown_dispatch','dispatch_attempt','new_metadata_head'])
def test_live_owned_plan_source_and_metadata_generation_rechecked(case,change):
    closed(case);env=case['env'];db,c,uid,rid,fixture,_,_=env;p=plan(case);h=reserve(case,p)
    if change=='disabled':db.update_user(uid,enabled=0)
    elif change=='denied':db.update_user_request_status(rid,'denied')
    elif change=='unknown_dispatch':c.execute("UPDATE native_request_dispatch SET state='unknown',attempts=1 WHERE request_id=?",(rid,))
    elif change=='dispatch_attempt':c.execute('UPDATE native_request_dispatch SET attempts=1 WHERE request_id=?',(rid,))
    else:
        md=copy.deepcopy(fixture['metadata']['selected']);md['episodes'][0]['name']='Synthetic later metadata description'
        refresh.refresh(c,rid,uid,expected_generation=0,expected_plan_sha256=p['plan_sha256'],expected_revision=2,policy_version=1,metadata=md,metadata_sha256=digest(md),current_preconditions=p['plan']['preconditions'])
    with pytest.raises(plans.PlanConflict):gate.check(c,h,observed_preimage=case['manifest']['preimage'])
    assert c.execute('SELECT revision FROM destination_model_fences').fetchone()[0]==0


def test_interrupted_fence_has_no_reclaim_even_with_no_observed_readers(case):
    domain=closed(case);c=case['env'][1];p=plan(case);h=reserve(case,p)
    with pytest.raises(plans.PlanConflict):reserve(case,p,worker_id='replacement_worker')
    assert c.execute('SELECT COUNT(*) FROM destination_model_events').fetchone()[0]==0
    assert gate.observe(c,domain)['fence_revision']==1
    with pytest.raises(plans.EffectsUnqualified):gate.require_effect_authority(c,h)
    with pytest.raises(sqlite3.IntegrityError):c.execute('DELETE FROM destination_model_fences')
    with pytest.raises(sqlite3.IntegrityError):c.execute("UPDATE destination_model_fences SET worker_id='replacement'")


def test_nested_transaction_refused_without_rolling_back_caller(case):
    closed(case);c=case['env'][1];p=plan(case);c.execute('BEGIN IMMEDIATE')
    with pytest.raises(plans.PlanConflict):reserve(case,p)
    assert c.in_transaction;c.execute('ROLLBACK')


def test_two_processes_have_one_all_writer_fence_winner_zero_effects(case):
    domain=closed(case);env=case['env'];c=env[1];p=plan(case);tmp=env[6];go=tmp/'fence-go';children=[]
    script=r'''
import json,sqlite3,sys,time
from pathlib import Path
import destination_authority as gate
import request_execution_plans as plans
path,go,domain,rid,uid,digest,expected,preimage,worker=sys.argv[1:]
c=sqlite3.connect(path,isolation_level=None,timeout=5);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=5000')
end=time.monotonic()+10
while not Path(go).exists():
 if time.monotonic()>end:raise RuntimeError('bounded start deadline')
 time.sleep(.01)
try:
 h=gate.reserve(c,domain,int(rid),int(uid),plan_generation=0,plan_sha256=digest,expected=json.loads(expected),observed_preimage=preimage,worker_id=worker)
 result=gate.check(c,h,observed_preimage=preimage)
 print(json.dumps({'outcome':'winner','result':result,'effects':0}))
except plans.PlanConflict:print(json.dumps({'outcome':'loser','effects':0}))
finally:c.close()
'''
    environment={k:v for k,v in os.environ.items() if k in ('PATH','HOME','TMPDIR')};environment['PYTHONDONTWRITEBYTECODE']='1'
    expected=gate.observe(c,domain)
    try:
        for worker in ('synthetic_fence_one','synthetic_fence_two'):
            children.append(subprocess.Popen([sys.executable,'-c',script,env[0].DB_PATH,str(go),domain,str(p['request_id']),str(p['owner_id']),p['plan_sha256'],json.dumps(expected),case['manifest']['preimage'],worker],cwd=Path(__file__).resolve().parents[1],env=environment,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True))
        go.write_text('start');outputs=[]
        for child in children:
            out,err=child.communicate(timeout=15);assert child.returncode==0,err[-1000:];outputs.append(json.loads(out))
    finally:
        for child in children:
            if child.poll() is None:child.terminate();child.wait(timeout=5)
    assert sorted(x['outcome'] for x in outputs)==['loser','winner']
    assert c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]==1
    assert c.execute('SELECT revision FROM destination_model_fences').fetchone()[0]==1
    assert c.execute('SELECT preimage FROM destination_model_domains').fetchone()[0]==case['manifest']['preimage']
    case['env'][5].update(fence_process_pids=[p.pid for p in children],fence_process_results=outputs,fence_winners=1,fence_losers=1,preimage_unchanged=True)


@pytest.mark.parametrize('kind',['reader','writer'])
def test_old_completion_cannot_erase_new_reader_or_writer_generation(case,kind):
    domain=closed(case);c=case['env'][1];member=case['manifest'][kind+'s'][0]
    first=gate.enter(c,domain,kind,member,expected_generation=gate.observe(c,domain)[kind+'_generation']);gate.finish(c,first)
    second=gate.enter(c,domain,kind,member,expected_generation=gate.observe(c,domain)[kind+'_generation'])
    p=plan(case)
    with pytest.raises(plans.PlanConflict):gate.finish(c,first)
    with pytest.raises(plans.PlanConflict):reserve(case,p)
    assert c.execute("SELECT COUNT(*) FROM destination_model_events WHERE state='active'").fetchone()[0]==1
    assert second['generation']>first['generation']


def test_cross_owner_and_other_destination_handles_are_not_interchangeable(case):
    domain=closed(case);env=case['env'];db,c=env[:2];p=plan(case);first=reserve(case,p)
    other=db.create_user('synthetic-fence-other','fixture$disabled')
    with pytest.raises(plans.PlanConflict):gate.reserve(c,domain,p['request_id'],other,plan_generation=0,plan_sha256=p['plan_sha256'],expected=gate.observe(c,domain),observed_preimage=case['manifest']['preimage'],worker_id='synthetic_fence_worker')
    m=copy.deepcopy(case['manifest']);m['domain_id']='synthetic_other_destination'
    gate.enroll(c,m,digest(m))
    for kind,member in MEMBERS:gate.register(c,m['domain_id'],kind,member,m['gateway_sha256'])
    gate.seal(c,m['domain_id'])
    second=gate.reserve(c,m['domain_id'],p['request_id'],p['owner_id'],plan_generation=0,plan_sha256=p['plan_sha256'],expected=gate.observe(c,m['domain_id']),observed_preimage=m['preimage'],worker_id='synthetic_fence_worker')
    assert first['binding_sha256']!=second['binding_sha256']
    with pytest.raises(plans.PlanConflict):gate.check(c,{**first,'domain_id':m['domain_id']},observed_preimage=m['preimage'])
    assert c.execute('SELECT SUM(revision) FROM destination_model_fences').fetchone()[0]==0


@pytest.mark.parametrize('kind',['reader','writer'])
def test_concurrent_entry_and_fence_cannot_both_win(case,kind):
    domain=closed(case);env=case['env'];c=env[1];p=plan(case);tmp=env[6];go=tmp/'entry-fence-go';children=[]
    script=r'''
import json,sqlite3,sys,time
from pathlib import Path
import destination_authority as gate
import request_execution_plans as plans
path,go,domain,rid,uid,digest,expected,preimage,kind,member,action=sys.argv[1:]
c=sqlite3.connect(path,isolation_level=None,timeout=5);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=5000')
end=time.monotonic()+10
while not Path(go).exists():
 if time.monotonic()>end:raise RuntimeError('bounded start deadline')
 time.sleep(.01)
try:
 if action=='entry':gate.enter(c,domain,kind,member,expected_generation=json.loads(expected)[kind+'_generation'])
 else:gate.reserve(c,domain,int(rid),int(uid),plan_generation=0,plan_sha256=digest,expected=json.loads(expected),observed_preimage=preimage,worker_id='synthetic_race_fence')
 print(json.dumps({'action':action,'outcome':'winner','effects':0}))
except plans.PlanConflict:print(json.dumps({'action':action,'outcome':'loser','effects':0}))
finally:c.close()
'''
    environment={k:v for k,v in os.environ.items() if k in ('PATH','HOME','TMPDIR')};environment['PYTHONDONTWRITEBYTECODE']='1'
    expected=gate.observe(c,domain)
    try:
        for action in ('entry','fence'):
            children.append(subprocess.Popen([sys.executable,'-c',script,env[0].DB_PATH,str(go),domain,str(p['request_id']),str(p['owner_id']),p['plan_sha256'],json.dumps(expected),case['manifest']['preimage'],kind,case['manifest'][kind+'s'][0],action],cwd=Path(__file__).resolve().parents[1],env=environment,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True))
        go.write_text('start');outputs=[]
        for child in children:
            out,err=child.communicate(timeout=15);assert child.returncode==0,err[-1000:];outputs.append(json.loads(out))
    finally:
        for child in children:
            if child.poll() is None:child.terminate();child.wait(timeout=5)
    assert sorted(x['outcome'] for x in outputs)==['loser','winner']
    events=c.execute("SELECT COUNT(*) FROM destination_model_events WHERE state='active'").fetchone()[0]
    fences=c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]
    assert (events,fences) in [(1,0),(0,1)]
    env[5].update(admission_race_kind=kind,admission_race_process_pids=[p.pid for p in children],admission_race_results=outputs,admission_race_active_events=events,admission_race_fences=fences)


@pytest.mark.parametrize('operation',['delete','clear_unknown','rewrite_generation'])
def test_unknown_reader_history_requires_retained_completion_evidence(case,operation):
    domain=closed(case);c=case['env'][1]
    event=gate.enter(c,domain,'reader',case['manifest']['readers'][0],expected_generation=7)
    gate.finish(c,event,unknown=True);p=plan(case)
    sql={'delete':'DELETE FROM destination_model_events',
         'clear_unknown':"UPDATE destination_model_events SET state='closed'",
         'rewrite_generation':'UPDATE destination_model_events SET generation=generation+1'}[operation]
    before=[tuple(row) for row in c.execute('SELECT * FROM destination_model_events')]
    with pytest.raises(sqlite3.IntegrityError):c.execute(sql)
    assert [tuple(row) for row in c.execute('SELECT * FROM destination_model_events')]==before
    with pytest.raises(plans.PlanConflict):reserve(case,p)
    assert c.execute('SELECT COUNT(*) FROM destination_model_fences').fetchone()[0]==0
    case['env'][5].update(journal_guard_operation=operation,unknown_reader_retained=True,model_fence_refused=True)


def test_prior_inventory_versions_are_preserved_with_explicit_source_delta():
    from collections import Counter
    old_path=INVENTORY.with_name('destination-path-inventory-v1.json')
    old_model=FIXTURE.with_name('destination-fence-model-v1.json')
    assert hashlib.sha256(old_path.read_bytes()).hexdigest()=='a5b82372b0fbd603d17e04e9198651b33b281c7e2b1347bbf862de42141da87a'
    assert hashlib.sha256(old_model.read_bytes()).hexdigest()=='cb8912326af25eae735c12cfcf257cf91b1d4532364e405ddc70d30756ca228f'
    prior_path=INVENTORY.with_name('destination-path-inventory-v2.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v2.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='6fdcbc7e7573a7dacc4fd519e71f6b0448ed60df835157bf9d8539fd68c3f465'
    assert hashlib.sha256(prior_model.read_bytes()).hexdigest()=='057fef162e62e7332f145281a048da11c145474984dfe516210723f059c7d9c5'
    old=json.loads(old_path.read_text());prior=json.loads(prior_path.read_text())
    subtitle_path=INVENTORY.with_name('destination-path-inventory-v9-subtitle-completion.json')
    assert hashlib.sha256(subtitle_path.read_bytes()).hexdigest()=='762ba3b049f877d08263c95b637981e508a9ea6ee82b178dce03c97430b76c0e'
    current=json.loads(subtitle_path.read_text());source=Path(__file__).resolve().parents[1]
    assert {x['path'] for x in prior['reviewed_source_changes']}=={'app.py','mdblist.py'}
    assert prior['parent_inventory_sha256']==hashlib.sha256(old_path.read_bytes()).hexdigest()
    def calls(items):return Counter((x['path'],x['function'],x['call']) for x in items)
    assert calls(prior['static_sink_calls'])==calls(old['static_sink_calls'])
    integrated_path=INVENTORY.with_name('destination-path-inventory-v3.json')
    integrated_model=FIXTURE.with_name('destination-fence-model-v3.json')
    assert hashlib.sha256(integrated_path.read_bytes()).hexdigest()=='d4eedc6a1f47b94fda34b5bd223a3fe8947f09bc2c9977790fa8db475478cbe8'
    assert hashlib.sha256(integrated_model.read_bytes()).hexdigest()=='efdb993d9b8ca44a1b7cf6c8c1760456366281cc539a5f84a7072bd720310dbb'
    integrated=json.loads(integrated_path.read_text())
    prior_pins={x['path']:x['sha256'] for x in prior['audited_python_files']}
    integrated_pins={x['path']:x['sha256'] for x in integrated['audited_python_files']}
    assert integrated['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert {x['path'] for x in integrated['reviewed_source_changes']}=={p for p in prior_pins if prior_pins[p]!=integrated_pins[p]}
    assert integrated['added_audited_paths']==['episode_scheme.py']
    assert not any(x['path']=='episode_scheme.py' for x in prior['audited_python_files'])
    assert any(x['path']=='episode_scheme.py' for g in current['writer_groups'] for x in g['source_files'])
    fixed_path=INVENTORY.with_name('destination-path-inventory-v4.json')
    fixed_model=FIXTURE.with_name('destination-fence-model-v4.json')
    assert hashlib.sha256(fixed_path.read_bytes()).hexdigest()=='edec12a611d7cea66b01550a05093047e4f2f764aee3d547f68ceac57318fb3d'
    assert hashlib.sha256(fixed_model.read_bytes()).hexdigest()=='2b8e5b1e0a15017f15043e19311e8de9d7900ac95a65514f2b4889e48a920c81'
    fixed=json.loads(fixed_path.read_text())
    fixed_pins={x['path']:x['sha256'] for x in fixed['audited_python_files']}
    assert {x['path'] for x in fixed['reviewed_source_changes']}=={'plugins/webplayer/routes.py','plugins/webplayer/web_player.py'}
    assert fixed['parent_inventory_sha256']==hashlib.sha256(integrated_path.read_bytes()).hexdigest()
    for item in fixed['reviewed_source_changes']:
        assert item['old_sha256']==integrated_pins[item['path']]
        assert item['new_sha256']==fixed_pins[item['path']]
    startup_path=INVENTORY.with_name('destination-path-inventory-v5.json')
    startup_model=FIXTURE.with_name('destination-fence-model-v5.json')
    assert hashlib.sha256(startup_path.read_bytes()).hexdigest()=='013de3c56d9f2f77ab67c375f3365e2f6b55b758809adf052ab27b5c4d5c3437'
    assert hashlib.sha256(startup_model.read_bytes()).hexdigest()=='dfbe2f56e8d2b60946b1699363cddfdb8cb5ebc0e9bcb05ff0296d828a921ae9'
    startup=json.loads(startup_path.read_text())
    startup_pins={x['path']:x['sha256'] for x in startup['audited_python_files']}
    assert {p for p in fixed_pins if fixed_pins[p]!=startup_pins[p]}=={'app.py'}
    assert startup['parent_inventory_sha256']==hashlib.sha256(fixed_path.read_bytes()).hexdigest()
    for item in startup['reviewed_source_changes']:
        assert item['old_sha256']==fixed_pins[item['path']]
        assert item['new_sha256']==startup_pins[item['path']]
    nfo_path=INVENTORY.with_name('destination-path-inventory-v6-nfo.json')
    nfo_model=FIXTURE.with_name('destination-fence-model-v6-nfo.json')
    assert hashlib.sha256(nfo_path.read_bytes()).hexdigest()=='4a153eb9d4cd6cd52c69c53ed4330827d9982fe711a41546bdfc7299bdebdda0'
    assert hashlib.sha256(nfo_model.read_bytes()).hexdigest()=='8824555d6d432e731a2725805258d03594635bd625eebdf8944c892e845ae807'
    nfo=json.loads(nfo_path.read_text())
    nfo_pins={x['path']:x['sha256'] for x in nfo['audited_python_files']}
    assert {p for p in startup_pins if startup_pins[p]!=nfo_pins[p]}=={'nfo_generator.py'}
    assert nfo['parent_inventory_sha256']==hashlib.sha256(startup_path.read_bytes()).hexdigest()
    for item in nfo['reviewed_source_changes']:
        assert item['old_sha256']==startup_pins[item['path']]
        assert item['new_sha256']==nfo_pins[item['path']]
    independent_size_path=INVENTORY.with_name('destination-path-inventory-v6-size.json')
    independent_size_model=FIXTURE.with_name('destination-fence-model-v6-size.json')
    assert hashlib.sha256(independent_size_path.read_bytes()).hexdigest()=='524adc6b27863e9633d4d75d593648bbc65b73e94d4f73769c592ff616b8de26'
    assert hashlib.sha256(independent_size_model.read_bytes()).hexdigest()=='4c89b55e291b9da3871a6060618e37dc0ab01d40891c5ba25635ff5267bb3a84'
    independent_size=json.loads(independent_size_path.read_text())
    independent_size_pins={x['path']:x['sha256'] for x in independent_size['audited_python_files']}
    assert independent_size['parent_inventory_sha256']==hashlib.sha256(startup_path.read_bytes()).hexdigest()
    assert {p for p in startup_pins if startup_pins[p]!=independent_size_pins[p]}=={'torrentio.py'}
    for item in independent_size['reviewed_source_changes']:
        assert item['old_sha256']==startup_pins[item['path']]
        assert item['new_sha256']==independent_size_pins[item['path']]
    integrated_nfo_size_path=INVENTORY.with_name('destination-path-inventory-v7-nfo-size.json')
    integrated_nfo_size_model=FIXTURE.with_name('destination-fence-model-v7-nfo-size.json')
    assert hashlib.sha256(integrated_nfo_size_path.read_bytes()).hexdigest()=='9f6edc0c075a6ff646d66ea198f08e8965113841de4bbeededb289e28474fc54'
    assert hashlib.sha256(integrated_nfo_size_model.read_bytes()).hexdigest()=='419d70a0a330c9f54bf71ac8e7631ee29260de0f46158be41261cd26d3cd51a7'
    integrated_nfo_size=json.loads(integrated_nfo_size_path.read_bytes())
    integrated_nfo_size_pins={x['path']:x['sha256'] for x in integrated_nfo_size['audited_python_files']}
    drift={p for p in nfo_pins if integrated_nfo_size_pins[p]!=nfo_pins[p]}
    assert drift=={'torrentio.py'}
    assert {x['path'] for x in integrated_nfo_size['reviewed_source_changes']}==drift
    assert integrated_nfo_size['parent_inventory_sha256']==hashlib.sha256(nfo_path.read_bytes()).hexdigest()
    for item in integrated_nfo_size['reviewed_source_changes']:
        assert item['old_sha256']==nfo_pins[item['path']]
        assert item['new_sha256']==integrated_nfo_size_pins[item['path']]
    player_path=INVENTORY.with_name('destination-path-inventory-v8-player-account.json')
    player_model=FIXTURE.with_name('destination-fence-model-v8-player-account.json')
    assert hashlib.sha256(player_path.read_bytes()).hexdigest()=='526c9577b544bb33c93a517d651775dd8367bab9842f05ef633b21b70591cd67'
    assert hashlib.sha256(player_model.read_bytes()).hexdigest()=='f33fc01a512ee5dd4a60e5c767ca1e05d9af9b000bf2f6082ac0547ab0cfb16e'
    player=json.loads(player_path.read_bytes())
    player_pins={x['path']:x['sha256'] for x in player['audited_python_files']}
    drift={p for p in integrated_nfo_size_pins if player_pins[p]!=integrated_nfo_size_pins[p]}
    assert drift=={'native_request_scopes.py','native_request_dispatch.py','plugins/webplayer/web_player.py'}
    assert player['parent_inventory_sha256']==hashlib.sha256(integrated_nfo_size_path.read_bytes()).hexdigest()
    assert {x['path'] for x in player['reviewed_source_changes']}==drift
    for item in player['reviewed_source_changes']:
        assert item['old_sha256']==integrated_nfo_size_pins[item['path']]
        assert item['new_sha256']==player_pins[item['path']]
    current_pins={x['path']:x['sha256'] for x in current['audited_python_files']}
    drift={p for p in player_pins if current_pins[p]!=player_pins[p]}
    assert drift=={'plugins/webplayer/web_player.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(player_path.read_bytes()).hexdigest()
    assert {x['path'] for x in current['reviewed_source_changes']}==drift
    for item in current['reviewed_source_changes']:
        assert item['old_sha256']==player_pins[item['path']]
        assert item['new_sha256']==hashlib.sha256((source/item['path']).read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert current['runtime_completeness']=='UNPROVED' and not current['source_search_is_completeness_proof']


def test_dash_inventory_only_updates_wrapper_and_preserves_history():
    old_path=INVENTORY.with_name('destination-path-inventory-v9-subtitle-completion.json')
    old=json.loads(old_path.read_text());current=json.loads(INVENTORY.with_name('destination-path-inventory-v10-dash-maps.json').read_text())
    def pins(inventory):
        return {item['path']:item['sha256'] for group in inventory['writer_groups']+inventory['reader_domains'] for item in group['source_files']}
    before,after=pins(old),pins(current)
    assert before.keys()==after.keys()
    assert {p for p in before if before[p]!=after[p]}=={'spore/plex_transcoder_wrapper.sh'}
    assert current['parent_inventory_sha256']==hashlib.sha256(old_path.read_bytes()).hexdigest()
    assert current['reviewed_source_changes']==[{'path':'spore/plex_transcoder_wrapper.sh','old_sha256':before['spore/plex_transcoder_wrapper.sh'],'new_sha256':after['spore/plex_transcoder_wrapper.sh']}]
    for key in ['audited_python_files','static_sink_calls','omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof']:
        assert current[key]==old[key]


def test_hygiene_inventory_preserves_prior_authority_limits_and_observes_new_runner():
    prior_path=INVENTORY.with_name('destination-path-inventory-v10-dash-maps.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='c38d4532c427976b3ad8767457a6cab8f7b9791c32bb6433ede3d26f1b54ccc0'
    current_path=INVENTORY.with_name('destination-path-inventory-v11-hygiene-fence.json')
    assert hashlib.sha256(current_path.read_bytes()).hexdigest()=='c1a868a9a7eb2bab7670e22f29cd73813f925dbc6de0f192fb5c334be53de8a6'
    prior=json.loads(prior_path.read_text());current=json.loads(current_path.read_text())
    before={x['path']:x['sha256'] for x in prior['audited_python_files']}
    after={x['path']:x['sha256'] for x in current['audited_python_files']}
    assert before.keys() <= after.keys()
    assert after.keys()-before.keys()=={'episode_hygiene.py'}
    assert {p for p in before if before[p]!=after[p]}=={'app.py','config.py'}
    assert current['added_audited_paths']==['episode_hygiene.py']
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','config.py'}
    for item in current['reviewed_source_changes']:
        assert item['old_sha256']==before[item['path']]
        assert item['new_sha256']==after[item['path']]
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    assert not any(x['runtime_fenced'] for x in current['writer_groups'])
    cleanup=next(x for x in current['writer_groups'] if x['id']=='cleanup_repair')
    assert {'phantom_cleanup.py','episode_hygiene.py'} <= {x['path'] for x in cleanup['source_files']}
    assert 'import destination_authority' not in (Path(__file__).parents[1]/'episode_hygiene.py').read_text()


def test_spore_cold_size_inventory_only_moves_existing_sinks_and_preserves_limits():
    prior_path=INVENTORY.with_name('destination-path-inventory-v11-hygiene-fence.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v11-hygiene-fence.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='c1a868a9a7eb2bab7670e22f29cd73813f925dbc6de0f192fb5c334be53de8a6'
    assert hashlib.sha256(prior_model.read_bytes()).hexdigest()=='fb633581762153420a357a980d2f2b1b031ee507937381cc9fad4d4a4e38d9a6'
    current_path=INVENTORY.with_name('destination-path-inventory-v12-spore-cold-size.json')
    current_model=FIXTURE.with_name('destination-fence-model-v12-spore-cold-size.json')
    assert hashlib.sha256(current_path.read_bytes()).hexdigest()=='f9f1103747cbd5e393650fc85517a31a62ebeef6ba9200585bd5925bdb044a22'
    assert hashlib.sha256(current_model.read_bytes()).hexdigest()=='92ef5ad8813b2a540fbe4063e5708284b7ec1001aba96869a166ca5125b79b92'
    prior=json.loads(prior_path.read_text());current=json.loads(current_path.read_text())
    before={x['path']:x['sha256'] for x in prior['audited_python_files']}
    after={x['path']:x['sha256'] for x in current['audited_python_files']}
    assert before.keys()==after.keys() and current['added_audited_paths']==[]
    assert {p for p in before if before[p]!=after[p]}=={'app.py','mp4_faststart.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','mp4_faststart.py'}
    for item in current['reviewed_source_changes']:
        assert item['old_sha256']==before[item['path']]
        assert item['new_sha256']==after[item['path']]
    # Same sink calls. Only line numbers move, and the .fsh writer's helper is
    # renamed from build_and_cache to _build_once around the stale-link retry.
    def calls(inventory):
        from collections import Counter
        return Counter((x['path'],x['function'].replace('build_and_cache.','_build_once.'),x['call']) for x in inventory['static_sink_calls'])
    assert calls(current)==calls(prior)
    assert any(x['function']=='_build_once._atomic_write' for x in current['static_sink_calls'])
    for key in ['writer_groups','reader_domains']:
        assert [(g['id'],[x['path'] for x in g['source_files']]) for g in current[key]]==[(g['id'],[x['path'] for x in g['source_files']]) for g in prior[key]]
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    assert not any(x['runtime_fenced'] for x in current['writer_groups'])
    old_model=json.loads(prior_model.read_text());new_model=json.loads(current_model.read_text())
    assert new_model['source_inventory_sha256']==hashlib.sha256(current_path.read_bytes()).hexdigest()
    assert {k:v for k,v in new_model.items() if k!='source_inventory_sha256'}=={k:v for k,v in old_model.items() if k!='source_inventory_sha256'}


def test_guarded_rescan_inventory_only_moves_existing_sinks_and_preserves_limits():
    prior_path=INVENTORY.with_name('destination-path-inventory-v12-spore-cold-size.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v12-spore-cold-size.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='f9f1103747cbd5e393650fc85517a31a62ebeef6ba9200585bd5925bdb044a22'
    current_path=INVENTORY.with_name('destination-path-inventory-v13-guarded-rescan.json')
    current_model=FIXTURE.with_name('destination-fence-model-v13-guarded-rescan.json')
    assert hashlib.sha256(current_path.read_bytes()).hexdigest()=='e1c83dfa204ce386bcd90821cbca0c40f1afc9ab76a95a9dda525a039d05eee3'
    assert hashlib.sha256(current_model.read_bytes()).hexdigest()=='5a2c49e7665002f19033eebd8e458d1eb1cbebefb3e32637b3b6879bfa27cd21'
    prior=json.loads(prior_path.read_text());current=json.loads(current_path.read_text())
    before={x['path']:x['sha256'] for x in prior['audited_python_files']}
    after={x['path']:x['sha256'] for x in current['audited_python_files']}
    assert before.keys()==after.keys() and current['added_audited_paths']==[]
    assert {p for p in before if before[p]!=after[p]}=={'app.py','media_servers.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','media_servers.py'}
    for item in current['reviewed_source_changes']:
        assert item['old_sha256']==before[item['path']]
        assert item['new_sha256']==after[item['path']]
    def calls(inventory):
        from collections import Counter
        return Counter((x['path'],x['function'],x['call']) for x in inventory['static_sink_calls'])
    assert calls(current)==calls(prior)
    for key in ['writer_groups','reader_domains']:
        assert [(g['id'],[x['path'] for x in g['source_files']]) for g in current[key]]==[(g['id'],[x['path'] for x in g['source_files']]) for g in prior[key]]
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    assert not any(x['runtime_fenced'] for x in current['writer_groups'])
    old_model=json.loads(prior_model.read_text())
    assert {k:v for k,v in json.loads(current_model.read_text()).items() if k!='source_inventory_sha256'}=={k:v for k,v in old_model.items() if k!='source_inventory_sha256'}


def test_classifier_inventory_only_updates_phantom_cleanup_and_one_proposal_write():
    prior_path=INVENTORY.with_name('destination-path-inventory-v13-guarded-rescan.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v13-guarded-rescan.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='e1c83dfa204ce386bcd90821cbca0c40f1afc9ab76a95a9dda525a039d05eee3'
    assert hashlib.sha256(prior_model.read_bytes()).hexdigest()=='5a2c49e7665002f19033eebd8e458d1eb1cbebefb3e32637b3b6879bfa27cd21'
    current_path=INVENTORY.with_name('destination-path-inventory-v14-hygiene-classifier.json')
    current_model=FIXTURE.with_name('destination-fence-model-v14-hygiene-classifier.json')
    assert hashlib.sha256(current_path.read_bytes()).hexdigest()=='4839957c7499673965e577a9d16be9f4568facfcb749605b5b21947f41b6eb16'
    assert hashlib.sha256(current_model.read_bytes()).hexdigest()=='8512b88eac2409f59a6c2b4e7829624c3e6f695da761caf156aa79b08a020a63'
    prior=json.loads(prior_path.read_text());current=json.loads(current_path.read_text())
    def pins(inventory):
        found={x['path']:x['sha256'] for x in inventory['audited_python_files']}
        for group in inventory['writer_groups']+inventory['reader_domains']:
            for item in group['source_files']:
                assert found.setdefault(item['path'],item['sha256'])==item['sha256']
        return found
    before,after=pins(prior),pins(current)
    assert before.keys()==after.keys()
    assert {p for p in before if before[p]!=after[p]}=={'phantom_cleanup.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert current['reviewed_source_changes']==[{'path':'phantom_cleanup.py','old_sha256':before['phantom_cleanup.py'],'new_sha256':after['phantom_cleanup.py']}]
    assert current['added_audited_paths']==[]
    def calls(inventory,path):
        return sorted((x['function'],x['call']) for x in inventory['static_sink_calls'] if x['path']==path)
    assert calls(current,'phantom_cleanup.py')==sorted(calls(prior,'phantom_cleanup.py')+[('cleanup','atomic_write_text')])
    others=lambda inventory:[(x['path'],x['line'],x['function'],x['call']) for x in inventory['static_sink_calls'] if x['path']!='phantom_cleanup.py']
    assert others(current)==others(prior)
    strip=lambda groups:[{k:v for k,v in g.items() if k!='source_files'} for g in groups]
    for key in ['writer_groups','reader_domains']:
        assert strip(current[key])==strip(prior[key])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    old_model=json.loads(prior_model.read_text());new_model=json.loads(current_model.read_text())
    assert {k:v for k,v in new_model.items() if k!='source_inventory_sha256'}=={k:v for k,v in old_model.items() if k!='source_inventory_sha256'}


def test_episode_tag_inventory_only_moves_lines_in_the_five_episode_consumers():
    current_path=INVENTORY.with_name('destination-path-inventory-v15-episode-tags.json')
    current_model=FIXTURE.with_name('destination-fence-model-v15-episode-tags.json')
    assert hashlib.sha256(current_path.read_bytes()).hexdigest()=='6d89c8632f478433ce40caddabb262d372156f9f23d7dd1635f55264f46ae64c'
    assert hashlib.sha256(current_model.read_bytes()).hexdigest()=='e9b92a8bce978cd781325cf2f2eac443c59f80904666f1787a493a066bf4eb1c'
    prior_path=INVENTORY.with_name('destination-path-inventory-v14-hygiene-classifier.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v14-hygiene-classifier.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='4839957c7499673965e577a9d16be9f4568facfcb749605b5b21947f41b6eb16'
    prior=json.loads(prior_path.read_text());current=json.loads(current_path.read_text())
    before={x['path']:x['sha256'] for x in prior['audited_python_files']}
    after={x['path']:x['sha256'] for x in current['audited_python_files']}
    changed={'app.py','cleanup.py','nfo_generator.py','placeholder_cleanup.py','strm_generator.py'}
    assert before.keys()==after.keys() and current['added_audited_paths']==[]
    assert {p for p in before if before[p]!=after[p]}==changed
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert current['reviewed_source_changes']==[{'path':p,'old_sha256':before[p],'new_sha256':after[p]} for p in sorted(changed)]
    from collections import Counter
    calls=lambda inventory:Counter((x['path'],x['function'],x['call']) for x in inventory['static_sink_calls'])
    assert calls(current)==calls(prior)
    others=lambda inventory:[(x['path'],x['line'],x['function'],x['call']) for x in inventory['static_sink_calls'] if x['path'] not in changed]
    assert others(current)==others(prior)
    strip=lambda groups:[{k:v for k,v in g.items() if k!='source_files'} for g in groups]
    for key in ['writer_groups','reader_domains']:
        assert strip(current[key])==strip(prior[key])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    old_model=json.loads(prior_model.read_text())
    assert {k:v for k,v in json.loads(current_model.read_text()).items() if k!='source_inventory_sha256'}=={k:v for k,v in old_model.items() if k!='source_inventory_sha256'}


def test_numbering_inventory_only_moves_episode_scheme_lines():
    prior_path=INVENTORY.with_name('destination-path-inventory-v15-episode-tags.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v15-episode-tags.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='6d89c8632f478433ce40caddabb262d372156f9f23d7dd1635f55264f46ae64c'
    assert hashlib.sha256(prior_model.read_bytes()).hexdigest()=='e9b92a8bce978cd781325cf2f2eac443c59f80904666f1787a493a066bf4eb1c'
    current_path=INVENTORY.with_name('destination-path-inventory-v16-numbering-keeps-played.json')
    current_model=FIXTURE.with_name('destination-fence-model-v16-numbering-keeps-played.json')
    assert hashlib.sha256(current_path.read_bytes()).hexdigest()=='70397b4586006ce776887d6f78d80a2276adc42655850ca24339a92ab22e9594'
    assert hashlib.sha256(current_model.read_bytes()).hexdigest()=='fad8ddf5f1a4b596fefc186106a78d2cbe8d10923dad4029b285c5deb1194334'
    prior=json.loads(prior_path.read_text());current=json.loads(current_path.read_text())
    def pins(inventory):
        found={x['path']:x['sha256'] for x in inventory['audited_python_files']}
        for group in inventory['writer_groups']+inventory['reader_domains']:
            for item in group['source_files']:
                assert found.setdefault(item['path'],item['sha256'])==item['sha256']
        return found
    before,after=pins(prior),pins(current)
    assert before.keys()==after.keys() and current['added_audited_paths']==[]
    assert {p for p in before if before[p]!=after[p]}=={'episode_scheme.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert current['reviewed_source_changes']==[{'path':'episode_scheme.py','old_sha256':before['episode_scheme.py'],'new_sha256':after['episode_scheme.py']}]
    assert len(current['integration_base_commit'])==40
    # Same sink calls; only episode_scheme.py line numbers move. Keeping a watched duplicate adds no write.
    def calls(inventory):
        from collections import Counter
        return Counter((x['path'],x['function'],x['call']) for x in inventory['static_sink_calls'])
    assert calls(current)==calls(prior)
    others=lambda inventory:[(x['path'],x['line'],x['function'],x['call']) for x in inventory['static_sink_calls'] if x['path']!='episode_scheme.py']
    assert others(current)==others(prior)
    strip=lambda groups:[{k:v for k,v in g.items() if k!='source_files'} for g in groups]
    for key in ['writer_groups','reader_domains']:
        assert strip(current[key])==strip(prior[key])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    old_model=json.loads(prior_model.read_text());new_model=json.loads(current_model.read_text())
    assert {k:v for k,v in new_model.items() if k!='source_inventory_sha256'}=={k:v for k,v in old_model.items() if k!='source_inventory_sha256'}


def test_exact_episode_match_inventory_only_moves_lines_in_episode_tag_files():
    prior_path=INVENTORY.with_name('destination-path-inventory-v16-numbering-keeps-played.json')
    prior_model=FIXTURE.with_name('destination-fence-model-v16-numbering-keeps-played.json')
    assert hashlib.sha256(prior_path.read_bytes()).hexdigest()=='70397b4586006ce776887d6f78d80a2276adc42655850ca24339a92ab22e9594'
    prior=json.loads(prior_path.read_text());current=json.loads(INVENTORY.with_name('destination-path-inventory-v20-metadata-maintenance.json').read_text())
    before={x['path']:x['sha256'] for x in prior['audited_python_files']}
    after={x['path']:x['sha256'] for x in current['audited_python_files']}
    assert before.keys()==after.keys() and current['added_audited_paths']==[]
    changed=['app.py', 'cleanup.py', 'identity_repair.py', 'monitor.py', 'nfo_generator.py', 'phantom_cleanup.py', 'placeholder_cleanup.py', 'strm_generator.py']
    assert {p for p in before if before[p]!=after[p]}==set(changed)
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert current['reviewed_source_changes']==[{'path':p,'old_sha256':before[p],'new_sha256':after[p]} for p in changed]
    from collections import Counter
    calls=lambda inventory:Counter((x['path'],x['function'],x['call']) for x in inventory['static_sink_calls'])
    assert calls(current)==calls(prior)
    others=lambda inventory:[(x['path'],x['line'],x['function'],x['call']) for x in inventory['static_sink_calls'] if x['path'] not in changed]
    assert others(current)==others(prior)
    strip=lambda groups:[{k:v for k,v in g.items() if k!='source_files'} for g in groups]
    for key in ['writer_groups','reader_domains']:
        assert strip(current[key])==strip(prior[key])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]
    old_model=json.loads(prior_model.read_text())
    assert {k:v for k,v in MODEL.items() if k!='source_inventory_sha256'}=={k:v for k,v in old_model.items() if k!='source_inventory_sha256'}


def test_episode_selection_inventory_adds_only_its_explicit_source_observation():
    prior_path=INVENTORY.with_name('destination-path-inventory-v20-metadata-maintenance.json')
    prior=json.loads(prior_path.read_text());current=json.loads(INVENTORY.with_name('destination-path-inventory-v21-episode-selection.json').read_text())
    before={x['path']:x['sha256'] for x in prior['audited_python_files']}
    after={x['path']:x['sha256'] for x in current['audited_python_files']}
    assert set(after)-set(before)=={'episode_selection.py'}
    changed={p for p in before if before[p]!=after[p]}
    assert changed=={'catbox.py','db.py','monitor.py','search_engine.py','strm_generator.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]


def test_proof_reader_inventory_changes_only_explicit_source_hashes():
    prior_path=INVENTORY.with_name('destination-path-inventory-v21-episode-selection.json')
    prior=json.loads(prior_path.read_text());current=json.loads(INVENTORY.with_name('destination-path-inventory-v22-episode-proof-readers.json').read_text())
    before={r['path']:r['sha256'] for r in prior['audited_python_files']}
    after={r['path']:r['sha256'] for r in current['audited_python_files']}
    assert before.keys()==after.keys() and current['added_audited_paths']==[]
    assert {p for p in before if before[p]!=after[p]}=={'catbox.py','db.py','episode_selection.py','monitor.py','spore_server.py','strm_generator.py','torbox.py'}
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]


def test_playback_progress_inventory_keeps_the_same_writer_scope():
    parent=INVENTORY.with_name('destination-path-inventory-v22-episode-proof-readers.json')
    before=json.loads(parent.read_bytes());after=json.loads(INVENTORY.with_name('destination-path-inventory-v24-playback-progress.json').read_bytes())
    assert after['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert after['added_audited_paths']==[]
    assert {r['path'] for r in after['reviewed_source_changes']}=={'db.py','enrichment.py','playback_guard.py'}
    strip=lambda rows:[{k:v for k,v in row.items() if k!='line'} for row in rows]
    assert strip(after['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert after[key]==before[key]


def test_rebased_season_width_inventory_preserves_sink_membership():
    parent=INVENTORY.with_name('destination-path-inventory-v24-playback-progress.json')
    before=json.loads(parent.read_bytes());after=json.loads(INVENTORY.with_name('destination-path-inventory-v25-season-pack-width.json').read_bytes())
    assert after['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert after['added_audited_paths']==[]
    assert {r['path'] for r in after['reviewed_source_changes']}=={'strm_generator.py'}
    strip=lambda rows:[{k:v for k,v in row.items() if k!='line'} for row in rows]
    assert strip(after['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert after[key]==before[key]


def test_release_metadata_inventory_preserves_limits_and_names_new_sink():
    prior_path=INVENTORY.with_name('destination-path-inventory-v22-episode-proof-readers.json')
    prior=json.loads(prior_path.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v23-release-metadata.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(prior_path.read_bytes()).hexdigest()
    assert current['added_audited_paths']==['spore_metadata.py']
    assert {r['path'] for r in current['reviewed_source_changes']}=={'app.py','catbox.py','db.py','mp4_faststart.py','strm_generator.py'}
    added=[r for r in current['static_sink_calls'] if r['path']=='spore_metadata.py']
    assert [(r['function'],r['call']) for r in added]==[('invalidate','atomic_write_text'),('invalidate','os.rename')]
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==prior[key]




def test_current_release_inventory_joins_merged_main():
    parent=INVENTORY.with_name('destination-path-inventory-v25-season-pack-width.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v26-release-publication.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==['spore_metadata.py']
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','catbox.py','db.py','mp4_faststart.py','strm_generator.py'}
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_fsh_binding_inventory_keeps_prior_scope_and_exact_parent():
    parent=INVENTORY.with_name('destination-path-inventory-v26-release-publication.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v27-fsh-binding.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','mp4_faststart.py','spore_metadata.py'}
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_keyring_config_error_inventory_keeps_prior_scope_and_exact_parent():
    parent=INVENTORY.with_name('destination-path-inventory-v27-fsh-binding.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v28-keyring-config-error.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'integration_auth.py'}
    assert current['static_sink_calls']==before['static_sink_calls']
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_spore_tree_initializing_inventory_keeps_prior_scope_and_exact_parent():
    parent=INVENTORY.with_name('destination-path-inventory-v28-keyring-config-error.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v29-spore-tree-initializing.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'spore-nfs/main.go'}
    assert current['audited_python_files']==before['audited_python_files']
    assert current['static_sink_calls']==before['static_sink_calls']
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v30_repins_only_the_public_path_spelling():
    parent=INVENTORY.with_name('destination-path-inventory-v29-spore-tree-initializing.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v30-public-path-spelling.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'auth.py'}
    changed=[a['path'] for a,b in zip(current['audited_python_files'],before['audited_python_files'],strict=True) if a!=b]
    assert changed==['auth.py']
    assert [a['path'] for a in current['audited_python_files']]==[b['path'] for b in before['audited_python_files']]
    assert current['static_sink_calls']==before['static_sink_calls']
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_signed_request_writes_inventory_keeps_prior_scope_and_exact_parent():
    parent=INVENTORY.with_name('destination-path-inventory-v30-public-path-spelling.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v31-signed-request-writes.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','config.py','db.py','integration_api.py','monitor.py','request_intents.py'}
    # Each recorded change runs from the parent's pin to this inventory's pin.
    before_pins={x['path']:x['sha256'] for x in before['audited_python_files']}
    current_pins={x['path']:x['sha256'] for x in current['audited_python_files']}
    for item in current['reviewed_source_changes']:
        assert item['old_sha256']==before_pins[item['path']]
        assert item['new_sha256']==current_pins[item['path']]
    strip=lambda calls:[(x['path'],x['function'],x['call']) for x in calls]
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    # The signed request route is a new caller of the same unfenced native dispatch group, not a new group.
    group=lambda inv:next(x for x in inv['writer_groups'] if x['id']=='native_and_compat_dispatch')
    assert [x['path'] for x in group(current)['source_files']]==[x['path'] for x in group(before)['source_files']]+['integration_api.py']
    assert not group(current)['runtime_fenced']
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v32_repins_only_the_proxy_identity_secret():
    parent=INVENTORY.with_name('destination-path-inventory-v31-signed-request-writes.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v32-proxy-identity-secret.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'auth.py'}
    changed=[a['path'] for a,b in zip(current['audited_python_files'],before['audited_python_files'],strict=True) if a!=b]
    assert changed==['auth.py']
    assert [a['path'] for a in current['audited_python_files']]==[b['path'] for b in before['audited_python_files']]
    assert current['static_sink_calls']==before['static_sink_calls']
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v33_repins_only_the_release_swap_log_line():
    parent=INVENTORY.with_name('destination-path-inventory-v32-proxy-identity-secret.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v33-release-swap-log.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'db.py'}
    # Lines move; no sink is added, removed or changed.
    strip=lambda calls:[(x['path'],x['function'],x['call']) for x in calls]
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v34_adds_only_the_keep_ready_job():
    parent=INVENTORY.with_name('destination-path-inventory-v33-release-swap-log.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v34-keep-ready.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==['keep_ready.py']
    assert {x['path'] for x in current['reviewed_source_changes']}=={'app.py','catbox.py','config.py','db.py','keep_ready.py','metrics_prom.py','settings.py','torbox.py'}
    # Lines move; no sink is added, removed or changed.
    strip=lambda calls:[(x['path'],x['function'],x['call']) for x in calls]
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v35_repins_only_the_transcoder_wrapper():
    parent=INVENTORY.with_name('destination-path-inventory-v34-keep-ready.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v35-plex-track-decoder.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    assert {x['path'] for x in current['reviewed_source_changes']}=={'spore/plex_transcoder_wrapper.sh'}
    for key in ['audited_python_files','static_sink_calls','omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v36_repins_only_the_stream_wait_limit():
    parent=INVENTORY.with_name('destination-path-inventory-v35-plex-track-decoder.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v36-bounded-stream-wait.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    changed={'app.py','mp4_faststart.py','spore_readthrough.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert {p for p in pins(before) if pins(before)[p]!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v37_adds_only_the_format_notice():
    parent=INVENTORY.with_name('destination-path-inventory-v36-bounded-stream-wait.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v37-plex-format-notice.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==['plex_format.py']
    changed={'config.py','enrichment.py','media_servers.py','strm_generator.py','plex_format.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v38_repins_only_the_deletion_notices():
    parent=INVENTORY.with_name('destination-path-inventory-v37-plex-format-notice.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v38-one-jellyfin-scan.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    changed={'catbox.py','cleanup.py','config.py','jellyfin.py','media_servers.py','upgrader.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v39_repins_only_the_log_masking():
    parent=INVENTORY.with_name('destination-path-inventory-v38-one-jellyfin-scan.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v39-log-masking.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    changed={'notify.py','redact.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v40_removes_only_the_unused_byte_server():
    parent=INVENTORY.with_name('destination-path-inventory-v39-log-masking.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v40-byte-server-removed.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    changed=set()
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert current['removed_audited_paths']==['spore_server.py'] and set(pins(before))-set(pins(current))==set(['spore_server.py'])
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v41_repins_only_the_jellyfin_header():
    parent=INVENTORY.with_name('destination-path-inventory-v40-byte-server-removed.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v41-jellyfin-auth-header.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    changed={'app.py','continue_watching.py','health.py','jellyfin.py','media_servers.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_v42_repins_only_the_log_mask():
    parent=INVENTORY.with_name('destination-path-inventory-v41-jellyfin-auth-header.json')
    before=json.loads(parent.read_bytes());current=json.loads(INVENTORY.with_name('destination-path-inventory-v42-quoted-token-mask.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['added_audited_paths']==[]
    changed={'redact.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}==changed
    pins=lambda inventory:{x['path']:x['sha256'] for x in inventory['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}==changed
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]


def test_next_inventory_repins_only_format_notice():
    parent=INVENTORY.with_name('destination-path-inventory-v42-quoted-token-mask.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v43-format-playback-check.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'plex_format.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}=={'plex_format.py'}
    strip=lambda cs:sorted((a['path'],a['function'],a['call']) for a in cs)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert current['private_review_sha256']=='99ceae838eb8ad12ae41c8f69c66e28cb3e277fc2bf07207c6cae4186abd9929'
    assert current['omitted_runtime_domains'] and current['required_before_live_authority']
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_next_inventory_repins_only_continue_watching():
    parent=INVENTORY.with_name('destination-path-inventory-v43-format-playback-check.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v44-continue-watching-users.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'continue_watching.py'}
    assert {x['path'] for x in current['reviewed_source_changes']}=={'continue_watching.py'}
    strip=lambda cs:sorted((a['path'],a['function'],a['call']) for a in cs)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert current['private_review_sha256']=='d3db92cb77ceb59959ae2b041a4bad0c29c732aa3620233f1f6d330832ef02cc'
    assert current['omitted_runtime_domains'] and current['required_before_live_authority']
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v45_repins_only_maintenance_start():
    parent=INVENTORY.with_name('destination-path-inventory-v44-continue-watching-users.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v45-maintenance-start-retry.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v45-maintenance-start-retry'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'maintenance.py'}
    assert current['reviewed_source_changes']==[{'path':'maintenance.py','old_sha256':pins(before)['maintenance.py'],'new_sha256':pins(current)['maintenance.py']}]
    assert current['static_sink_calls']==before['static_sink_calls']
    assert current['private_review_sha256']=='1e10972ecdfe67dae5870e9f5e5da808bfc455fbfc183aef040978951a430721'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert current['omitted_runtime_domains'] and current['required_before_live_authority']
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v46_repins_only_the_scheduler():
    parent=INVENTORY.with_name('destination-path-inventory-v45-maintenance-start-retry.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v46-scheduler-slots.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v46-scheduler-slots'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'app.py'}
    assert current['reviewed_source_changes']==[{'path':'app.py','old_sha256':pins(before)['app.py'],'new_sha256':pins(current)['app.py']}]
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['private_review_sha256']=='42cd42c45e40732a703528f63907cdad6927f96ca54f4acbaf1fdbc7bcc95b8a'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v47_repins_only_retry_queue():
    parent=INVENTORY.with_name('destination-path-inventory-v46-scheduler-slots.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v47-retry-durability.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v47-retry-durability'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'retry_queue.py'}
    assert current['reviewed_source_changes']==[{'path':'retry_queue.py','old_sha256':pins(before)['retry_queue.py'],'new_sha256':pins(current)['retry_queue.py']}]
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['private_review_sha256']=='b4af9cc5b2726b978c3ca2f1edb046791e8873f97f7546807e0cb3d2172bd755'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v48_repins_only_cleanup_and_removes_unverified_deletions():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v47-retry-durability.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v48-cleanup-preservation.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v48-cleanup-preservation'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert not calls(current['static_sink_calls'])-calls(before['static_sink_calls'])
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({('cleanup.py','_repair_strm','path.unlink'):4,('cleanup.py','_repair_strm',"path.with_suffix('.nfo').unlink"):3,('cleanup.py','_repair_strm','db.delete_virtual_item_by_strm_path'):4})
    assert current['private_review_sha256']=='0966ba903d43f7cd3a87fe359f7ebbad2eaaac30e19b8ebef1f970c001779825'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v49_repins_only_monitor_and_records_attempt_write():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v48-cleanup-preservation.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v49-monitor-fairness.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v49-monitor-fairness'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'monitor.py'}
    assert current['reviewed_source_changes']==[{'path':'monitor.py','old_sha256':pins(before)['monitor.py'],'new_sha256':pins(current)['monitor.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert not calls(before['static_sink_calls'])-calls(current['static_sink_calls'])
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({('monitor.py','refresh_monitored_series','db.update_monitored_series'):1})
    assert current['private_review_sha256']=='acc0ab6eccdc36de851e4451355119c65b2b4f2145c5fab563f7a1c6a04116be'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v50_repins_only_processor_collision_handling():
    parent=INVENTORY.with_name('destination-path-inventory-v49-monitor-fairness.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v50-collision-retry.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v50-collision-retry'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'processor.py'}
    assert current['reviewed_source_changes']==[{'path':'processor.py','old_sha256':pins(before)['processor.py'],'new_sha256':pins(current)['processor.py']}]
    strip=lambda cs:sorted((x['path'],x['function'],x['call']) for x in cs)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['private_review_sha256']=='90622e8f342ea632e021106b0f1d0422768f90d0d858bb3c490c64d6130b4144'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v51_repins_only_cleanup_identity():
    parent=INVENTORY.with_name('destination-path-inventory-v50-collision-retry.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v51-dedup-identity.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v51-dedup-identity'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    strip=lambda cs:sorted((x['path'],x['function'],x['call']) for x in cs)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['private_review_sha256']=='e53165b2382058c8390e7519b02ca951db8089f176843766f190df9ef307686f'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v52_repins_only_cleanup_carry_forward():
    parent=INVENTORY.with_name('destination-path-inventory-v51-dedup-identity.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v52-cleanup-carry.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v52-cleanup-carry'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    strip=lambda cs:sorted((x['path'],x['function'],x['call']) for x in cs)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['private_review_sha256']=='24810243ca2628bf66e2ea378b6e67a55a5db98133ee61841ed423a4437b01d8'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v53_account_backed_dedup_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v52-cleanup-carry.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v53-account-backed-dedup.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v53-account-backed-dedup'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='14b9704738e6a24e9a39f02c54b2209c81eb82f09715fb7fcd0b1badc1a7ee4c'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v54_failed_repair_pause_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v53-account-backed-dedup.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v54-failed-repair-pause.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v54-failed-repair-pause'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='a0a64c7f9e07bb07a96f72412606fd0427f04bf9cf30f2ee0dd069f55649f025'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v55_created_file_refresh_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v54-failed-repair-pause.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v55-created-file-refresh.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v55-created-file-refresh'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='99af33cbe57a34bc83e24b67d6c2985f0fe7dcc02bfd8739d150147381089e50'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v56_series_search_title_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v55-created-file-refresh.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v56-series-search-title.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v56-series-search-title'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='b3a08932ed1c0ead2b451f58358a4bd8b0383d50a1607aa18f2f9de25da3824d'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v57_retry_remove_continuation_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v56-series-search-title.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v57-retry-remove-continuation.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v57-retry-remove-continuation'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'retry_queue.py'}
    assert current['reviewed_source_changes']==[{'path':'retry_queue.py','old_sha256':pins(before)['retry_queue.py'],'new_sha256':pins(current)['retry_queue.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='d6144a396589eea242a93491338259f57440f17de502af948cec19b2ffa02e05'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v58_episode_search_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v57-retry-remove-continuation.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v58-episode-search.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v58-episode-search'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'cleanup.py'}
    assert current['reviewed_source_changes']==[{'path':'cleanup.py','old_sha256':pins(before)['cleanup.py'],'new_sha256':pins(current)['cleanup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='1de1a3e63b7adad0bab43c29b2c2a43103c8b3d25d981fc6cc82ad275093fe52'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v59_watchdog_history_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v58-episode-search.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v59-watchdog-history.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v59-watchdog-history'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'watchdog.py'}
    assert current['reviewed_source_changes']==[{'path':'watchdog.py','old_sha256':pins(before)['watchdog.py'],'new_sha256':pins(current)['watchdog.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='a01967c2184671c9d51f77804fb34488e6b8065add7696a2e97f7d54ac963bac'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v60_wanted_recheck_mutex_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v59-watchdog-history.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v60-wanted-recheck-mutex.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v60-wanted-recheck-mutex'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'upgrader.py'}
    assert current['reviewed_source_changes']==[{'path':'upgrader.py','old_sha256':pins(before)['upgrader.py'],'new_sha256':pins(current)['upgrader.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='185a4e698c090896cf55f89cbd61567e08d6ca96ae8baa7e865084e08061002c'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v61_sync_utc_clock_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v60-wanted-recheck-mutex.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v61-sync-utc-clock.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v61-sync-utc-clock'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'zilean_index.py'}
    assert current['reviewed_source_changes']==[{'path':'zilean_index.py','old_sha256':pins(before)['zilean_index.py'],'new_sha256':pins(current)['zilean_index.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='baa4d83781ec564f5238f213fcd6bca1a4055cda03ac2f3cc6dd11add6f80c39'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v62_backup_overlap_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v61-sync-utc-clock.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v62-backup-overlap.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v62-backup-overlap'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'backup.py'}
    assert current['reviewed_source_changes']==[{'path':'backup.py','old_sha256':pins(before)['backup.py'],'new_sha256':pins(current)['backup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({('backup.py', 'run', 'dst.unlink'): 1})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({('backup.py', 'run', 'staged.unlink'): 1})
    assert current['private_review_sha256']=='ad7aeb9781227b82c52d60613de1e361c428ccd3ace81ea265e5be9b55d91e8a'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v63_upgrade_scan_lock_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v62-backup-overlap.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v63-upgrade-scan-lock.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v63-upgrade-scan-lock'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'upgrader.py'}
    assert current['reviewed_source_changes']==[{'path':'upgrader.py','old_sha256':pins(before)['upgrader.py'],'new_sha256':pins(current)['upgrader.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='2adf1ef64a60a3728376821f27ac85ce91e67bde6d7c86dcb94b40f61c75342c'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v64_wanted_row_recheck_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v63-upgrade-scan-lock.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v64-wanted-row-recheck.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v64-wanted-row-recheck'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'upgrader.py'}
    assert current['reviewed_source_changes']==[{'path':'upgrader.py','old_sha256':pins(before)['upgrader.py'],'new_sha256':pins(current)['upgrader.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({})
    assert current['private_review_sha256']=='d6f5ceb3904ad5e6ac7a1ae106154904f4f66aef07b6ff65ce9aebd301572817'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v65_backup_publish_inventory_transition():
    from collections import Counter
    parent=INVENTORY.with_name('destination-path-inventory-v64-wanted-row-recheck.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.with_name('destination-path-inventory-v65-backup-publish.json').read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v65-backup-publish'
    assert not current['added_audited_paths'] and not current['removed_audited_paths']
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'backup.py'}
    assert current['reviewed_source_changes']==[{'path':'backup.py','old_sha256':pins(before)['backup.py'],'new_sha256':pins(current)['backup.py']}]
    calls=lambda cs:Counter((x['path'],x['function'],x['call']) for x in cs)
    assert calls(before['static_sink_calls'])-calls(current['static_sink_calls'])==Counter({})
    assert calls(current['static_sink_calls'])-calls(before['static_sink_calls'])==Counter({('backup.py', 'run', 'stale.unlink'): 1, ('backup.py', 'run', 'os.rename'): 1})
    assert current['private_review_sha256']=='4a5bcffdbba0603037bb1c081954bb5c1cdfd25e062fbd5f98ca9d5c7bc67662'
    assert current['runtime_completeness']==before['runtime_completeness']=='UNPROVED'
    assert current['source_search_is_completeness_proof'] is False
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])


def test_v66_repins_only_the_login_hook():
    parent=INVENTORY.with_name('destination-path-inventory-v65-backup-publish.json')
    before=json.loads(parent.read_bytes()); current=json.loads(INVENTORY.read_bytes())
    assert current['parent_inventory_sha256']==hashlib.sha256(parent.read_bytes()).hexdigest()
    assert current['snapshot_revision']=='v66-plain-request-lines'
    assert current['added_audited_paths']==[] and current['removed_audited_paths']==[]
    pins=lambda inv:{x['path']:x['sha256'] for x in inv['audited_python_files']}
    assert {p for p in pins(current) if pins(before).get(p)!=pins(current)[p]}=={'auth.py'}
    assert set(pins(current))-set(pins(before))==set(current['added_audited_paths']) and set(pins(before))<=set(pins(current))
    assert current['reviewed_source_changes']==[{'path':p,'old_sha256':pins(before).get(p),'new_sha256':pins(current)[p]} for p in ['auth.py']]
    strip=lambda calls:sorted((x['path'],x['function'],x['call']) for x in calls)
    assert strip(current['static_sink_calls'])==strip(before['static_sink_calls'])
    assert current['private_review_sha256']=='7ad6c5177f701f5879e8d38ed957cd76d582b0791dfabf0dab67d6552b50908e'
    for key in ['omitted_runtime_domains','required_before_live_authority','runtime_completeness','source_search_is_completeness_proof','model_qualification_only']:
        assert current[key]==before[key]
    assert all(not e['runtime_fenced'] for e in current['writer_groups'])
    assert all(not e['runtime_authority_complete'] for e in current['reader_domains'])
