"""Real disposable PostgreSQL and HTTP coverage; no external provider calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
from threading import Event
from uuid import uuid4
import json
import pytest
from fastapi import FastAPI,Request,HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from app.security.csrf import install_csrf_cookie_middleware
from app.purchasing_v4 import controls
from app.purchasing_v4 import emergency_store as stock, emergency_read as read
from app.purchasing_v4.emergency_app import register,API,PAGE
from app.purchasing_v4.schema import migrate_worksheets
from app.purchasing_v4.reconciliation import public_fingerprints
from test_purchasing_v4_controls import ready,engine,template,configure,change,execute
from test_purchasing_v4_postgres import pytestmark,reading

NS='synthetic-fixture-source'


@pytest.fixture
def prepared(ready):
    engine,vid,supplier=configure(ready)
    with engine.begin() as c:
        migrate_worksheets(c)
        stock.install(c)
        stock.install(c)
        g=controls.heads(c,{('GLOBAL','global')})[('GLOBAL','global')]
        controls.apply(c,actor_id=1,command_id=str(uuid4()),reason='Synthetic monitor qualification',
            changes=[change('GLOBAL','global',dict(g['payload'],status='OWNER_APPROVED',
                forecast_method='calendar_average',max_source_age_seconds=129600),g['version'])])
    return engine,vid,supplier


def fake(c,*,source_namespace,as_of,progress):
    config=controls.approved_configuration(c)
    refs=list(c.execute(text('SELECT variation_id::text FROM purchasing_v4.variation_reference ORDER BY variation_id')).scalars())
    rows=[]
    for i,vid in enumerate(refs):
        store=dict(store_id='1',name='Fixture One',required=True,qoh=4,movement={str(n):n for n in (14,28,42,56)},
                   daily=2,days=2 if i==0 else 20,pending_po=60,emergency=i==0,critical=i==0,
                   status='Emergency' if i==0 else 'Adequate',issues=[],observed_at=as_of.isoformat())
        rows.append(dict(key=vid,variation_id=vid,square_variation_id='FIXTURE_V1' if i==0 else 'FIXTURE_V2',
            product='Fixture Product',variant=str(i),sku='SAME',vendor='Fixture supplier',vendor_id='fixture',
            barcodes=['000123'],qoh=4,movement=store['movement'],daily=2,days=store['days'],pending_po=60,
            emergency=i==0,critical=i==0,status=store['status'],issues=[],stores=[store],no_reorder=False,
            urgency_days=store['days'],configuration_digest=config.content_digest))
    progress(len(rows),len(rows))
    return rows,dict(configuration_digest=config.content_digest,oldest_inventory=as_of.isoformat(),max_source_age_seconds=129600)


def publish(prepared,evaluator=fake):
    e,_,_=prepared
    return stock.run(e,source_namespace=NS,actor_id=1,evaluator=evaluator)


def test_minimal_installation_and_success_preserve_business_tables(prepared):
    e,_,_=prepared
    with reading(e) as c:
        before=public_fingerprints(c)
    assert publish(prepared)['status']=='SUCCEEDED'
    with reading(e) as c:
        assert public_fingerprints(c)==before
        assert read.page(c)['total']==1
        assert read.page(c,status='all')['total']==2
    assert stock.status(e)['last_success'] is not None


@pytest.mark.parametrize('stage',['extraction','publication'])
def test_failure_preserves_previous_results_and_useful_status(prepared,stage):
    e,_,_=prepared;publish(prepared)
    with e.connect() as c:
        prior=c.execute(text('SELECT product_key,payload FROM purchasing_v4.emergency_result ORDER BY product_key')).all()
    def fail(*args,**kwargs):
        if stage=='publication':
            rows,evidence=fake(*args,**kwargs)
            return rows+[rows[0]],evidence
        raise RuntimeError('synthetic failed extraction')
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(RuntimeError if stage=='extraction' else IntegrityError):
        publish(prepared,fail)
    with e.connect() as c:
        assert c.execute(text('SELECT product_key,payload FROM purchasing_v4.emergency_result ORDER BY product_key')).all()==prior
    state=stock.status(e)
    assert state['status']=='FAILED' and state['last_success'] and 'previous results retained' in state['error']


def test_manual_concurrency_and_crash_recovery_use_database_lock(prepared):
    e,_,_=prepared;entered=Event();release=Event()
    def slow(c,**kw):
        entered.set();assert release.wait(10)
        return fake(c,**kw)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(publish,prepared,slow)
        try:
            assert entered.wait(10)
            assert stock.status(e)['status']=='RUNNING'
            with pytest.raises(controls.Conflict,match='already running'):
                publish(prepared)
        finally:
            release.set()
        assert future.result()['status']=='SUCCEEDED'
    with e.begin() as c:
        c.execute(text("UPDATE purchasing_v4.emergency_run SET status='RUNNING'"))
    assert stock.status(e)['status']=='INTERRUPTED'
    assert publish(prepared)['status']=='SUCCEEDED'


def test_ignore_requires_expiration_expires_and_restores_without_purchasing_changes(prepared):
    e,vid,_=prepared;publish(prepared)
    with e.begin() as c:
        active=read.page(c)['rows'][0]['variation_id']
        before=c.execute(text('SELECT count(*) FROM purchasing_v4.control_command')).scalar_one()
        with pytest.raises(controls.InvalidPolicy,match='expiration'):
            stock.suppress(c,actor_id=1,items=[dict(variation_id=active,version=0)],mode='TEMPORARY')
        stock.suppress(c,actor_id=1,items=[dict(variation_id=active,version=0)],mode='TEMPORARY',
            expires_at=(datetime.now(timezone.utc)+timedelta(days=7)).isoformat())
        assert read.page(c)['total']==0 and read.page(c,status='ignored')['total']==1
        assert c.execute(text('SELECT count(*) FROM purchasing_v4.control_command')).scalar_one()==before
    with e.begin() as c:
        c.execute(text("UPDATE purchasing_v4.emergency_ignore SET expires_at=now()-interval '1 second'"))
        assert read.page(c)['total']==1 and read.page(c,status='ignored')['total']==0
        stock.suppress(c,actor_id=1,items=[dict(variation_id=active,version=1)],mode='INDEFINITE')
        assert read.page(c)['total']==0
        stock.suppress(c,actor_id=1,items=[dict(variation_id=active,version=2)],mode='RESTORE')
        assert read.page(c)['total']==1


def test_authoritative_exclusion_preserves_coverage_and_drafts_and_reactivation_is_immediate(prepared):
    e,_,_=prepared;publish(prepared)
    with e.begin() as c:
        vid=read.page(c)['rows'][0]['variation_id']
        controls.apply(c,actor_id=1,command_id=str(uuid4()),reason='Synthetic coverage',
            changes=[change('PRODUCT',vid,dict(variation_id=vid,no_reorder=False,coverage=dict(reorder_weeks='3',target_weeks='6')))])
        from app.purchasing_v4 import worksheets
        c.exec_driver_sql("UPDATE public.stores SET name=CASE id WHEN 1 THEN 'Andresen' ELSE 'HWY 99' END; INSERT INTO public.stores(id,name,square_location_id,active) VALUES (3,'SR 503','FIXTURE_LOC3',true),(4,'Longview','FIXTURE_LOC4',true)")
        worksheets.create(c,actor_id=1,command_id=str(uuid4()),title='Protected synthetic draft',
                          rows=worksheets.catalog_rows(c,[vid],NS))
        drafts=list(c.execute(text('SELECT id,version,state FROM purchasing_v4.worksheet')).all())
        draft_rows=list(c.execute(text('SELECT id,original,working FROM purchasing_v4.worksheet_row')).all())
        stock.purchasing_status(c,actor_id=1,items=[dict(variation_id=vid,version=1)],
            command_id=str(uuid4()),no_reorder=True)
        assert read.page(c)['total']==0 and read.page(c,status='no_reorder')['total']==1
        h=controls.heads(c,{('PRODUCT',vid)})[('PRODUCT',vid)]
        assert h['payload']['coverage']==dict(reorder_weeks='3',target_weeks='6')
        stock.purchasing_status(c,actor_id=1,items=[dict(variation_id=vid,version=2)],
            command_id=str(uuid4()),no_reorder=False)
        assert read.page(c)['total']==1
        assert list(c.execute(text('SELECT id,version,state FROM purchasing_v4.worksheet')).all())==drafts
        assert c.scalar(text("SELECT count(*) FROM purchasing_v4.control_revision WHERE kind='PRODUCT'"))==3
        assert list(c.execute(text('SELECT id,original,working FROM purchasing_v4.worksheet_row')).all())==draft_rows


def test_exact_identifier_ambiguity_search_filters_and_company_totals(prepared):
    e,_,_=prepared;publish(prepared)
    with e.connect() as c:
        exact=read.page(c,search='000123',status='all')
        assert exact['total']==2 and exact['ambiguous_identifier']
        assert read.page(c,search='SAME',vendor='not-assigned',status='all')['total']==0
        assert read.page(c,search='fixture product',status='all')['total']==2
        filtered=read.page(c,store='1')['rows'][0]
        assert filtered['qoh']==4
        assert read.page(c,store='2')['total']==0
        assert read.page(c,search='%',status='all')['total']==0


def test_bulk_limit_and_stale_version_fail_atomically(prepared):
    e,vid,_=prepared
    with e.begin() as c:
        with pytest.raises(controls.InvalidPolicy,match='100'):
            stock.suppress(c,actor_id=1,items=[dict(variation_id=str(uuid4()),version=0) for _ in range(101)],mode='INDEFINITE')
        with pytest.raises(controls.Conflict):
            stock.suppress(c,actor_id=1,items=[dict(variation_id=vid,version=7)],mode='INDEFINITE')
        assert c.scalar(text('SELECT count(*) FROM purchasing_v4.emergency_ignore'))==0


def test_stale_saved_results_move_to_data_issues(prepared):
    e,_,_=prepared;publish(prepared)
    with e.begin() as c:
        c.execute(text("UPDATE purchasing_v4.emergency_run SET published_at=now()-interval '2 days'"))
        assert read.page(c)['total']==0
        assert read.page(c,status='issues')['total']==2


def test_preferences_are_independent_and_versioned(prepared):
    e,_,_=prepared
    with e.begin() as c:
        read.save_preferences(c,1,{'widths':{'product':300},'status':'issues'},0)
        assert read.preferences(c,1)['value']['widths']['product']==300
        assert not c.scalar(text("SELECT EXISTS(SELECT 1 FROM purchasing_v4.worksheet_preference WHERE workspace='desktop')"))
        with pytest.raises(controls.Conflict):
            read.save_preferences(c,1,{},0)


def test_scheduled_runner_rejects_business_write_authority(prepared):
    e,_,_=prepared
    with pytest.raises(PermissionError,match='restricted login'):
        stock.run(e,source_namespace=NS,trigger='SCHEDULED')


def client_for(e):
    app=FastAPI();install_csrf_cookie_middleware(app)
    def owner(request:Request):
        if request.headers.get('x-fixture-owner')!='yes':
            raise HTTPException(403,'Owner only')
        return 1
    register(app,e,owner,source_namespace=NS)
    return TestClient(app)


def test_http_is_owner_only_csrf_protected_and_serves_dense_worksheet(prepared):
    e,_,_=prepared;publish(prepared)
    with client_for(e) as client:
        for path in (PAGE,API+'/status',API+'/rows',API+'/preferences',API+'/assets/app.js'):
            assert client.get(path).status_code==403
        owner={'x-fixture-owner':'yes'}
        page=client.get(PAGE,headers=owner)
        assert page.status_code==200 and 'Run Emergency Stock Check' in page.text
        assert 'Active Emergencies' in page.text and 'Data Issues' in page.text
        assert client.get(API+'/rows',headers=owner).json()['total']==1
        assert client.post(API+'/ignore',json={},headers=owner).status_code==403
        csrf=dict(owner,**{'X-CSRF-Token':client.cookies['csrf_token']})
        assert client.post(API+'/ignore',json={'mode':'TEMPORARY','items':[]},headers=csrf).status_code==422


def test_shared_evidence_loader_handles_manual_products_and_read_horizon(prepared):
    e,_,_=prepared
    with reading(e) as c:
        before=public_fingerprints(c)
        result,evidence=stock.compute(c,source_namespace=NS,as_of=datetime(2026,10,27,12,tzinfo=timezone.utc))
        assert len(result)==2 and all('issues' in r for r in result)
        assert evidence['source_queries']<30
        assert public_fingerprints(c)==before


def test_replayed_purchasing_command_cannot_repeat_or_reverse_a_later_decision(prepared):
    e,_,_=prepared;publish(prepared)
    with e.begin() as c:
        vid=read.page(c)['rows'][0]['variation_id'];command=str(uuid4())
        items=[dict(variation_id=vid,version=0)]
        stock.purchasing_status(c,actor_id=1,items=items,command_id=command,no_reorder=True)
        stock.purchasing_status(c,actor_id=1,items=[dict(variation_id=vid,version=1)],command_id=str(uuid4()),no_reorder=False)
        assert stock.purchasing_status(c,actor_id=1,items=items,command_id=command,no_reorder=True)['replayed']
        assert read.page(c)['total']==1
        with pytest.raises(controls.Conflict):
            stock.purchasing_status(c,actor_id=1,items=items,command_id=command,no_reorder=False)


def test_changed_configuration_invalidates_saved_coverage_until_recalculated(prepared):
    e,_,_=prepared;publish(prepared)
    with e.begin() as c:
        g=controls.heads(c,{('GLOBAL','global')})[('GLOBAL','global')]
        controls.apply(c,actor_id=1,command_id=str(uuid4()),reason='Synthetic revised settings',
            changes=[change('GLOBAL','global',dict(g['payload'],lookback_days=84),g['version'])])
        assert read.page(c)['total']==0
        assert read.page(c,status='issues')['total']==2


def test_restricted_scheduled_login_can_only_publish_monitor_outputs(prepared):
    from sqlalchemy import create_engine
    e,_,_=prepared;role='fixture_emergency_worker_'+uuid4().hex[:10]
    worker=None
    try:
        with e.begin() as c:
            c.exec_driver_sql("CREATE ROLE "+role+" LOGIN PASSWORD 'fixture_monitor_only'")
            c.exec_driver_sql('GRANT USAGE ON SCHEMA public,purchasing_v4 TO '+role)
            c.exec_driver_sql('GRANT SELECT ON ALL TABLES IN SCHEMA public,purchasing_v4 TO '+role)
            c.exec_driver_sql('GRANT UPDATE ON purchasing_v4.emergency_run TO '+role)
            c.exec_driver_sql('GRANT INSERT,DELETE ON purchasing_v4.emergency_result TO '+role)
        worker=create_engine(e.url.set(username=role,password='fixture_monitor_only'))
        from app.purchasing_v4.emergency_target import MonitoringTarget,attach
        with e.connect() as c:
            schema=c.scalar(text('SELECT version_num FROM public.alembic_version'))
        attach(worker,MonitoringTarget(e.url.database,e.url.host,role,schema))
        result=stock.run(worker,source_namespace=NS,trigger='SCHEDULED',evaluator=fake)
        assert result['status']=='SUCCEEDED'
        state=stock.status(e)
        assert state['trigger']=='SCHEDULED' and state['actor_id'] is None
    finally:
        if worker is not None:
            worker.dispose()
        with e.begin() as c:
            c.exec_driver_sql('DROP OWNED BY '+role)
            c.exec_driver_sql('DROP ROLE '+role)


def test_production_sized_shared_reader_and_estimator(prepared,tmp_path):
    from pathlib import Path
    from time import perf_counter
    from app.purchasing_v4.storage import apply_plan
    from test_purchasing_v4_postgres import get_plan,AS_OF
    e,_,_=prepared
    with e.begin() as c:
        c.exec_driver_sql("""INSERT INTO public.stores(id,name,square_location_id,active)
          VALUES (3,'Synthetic Three','FIXTURE_LOC3',true),(4,'Synthetic Four','FIXTURE_LOC4',true);
          INSERT INTO public.ordering_catalog_identity(square_variation_id,square_item_id,sku,item_name,variation_name,last_seen_at)
          SELECT 'BENCH_'||n,'BENCH_ITEM_'||n,'BENCH_SKU_'||n,'Synthetic benchmark product','Variant', '2026-10-27T10:00Z'
          FROM generate_series(1,1320) n;""")
    plan=get_plan(e)
    with e.begin() as c:
        apply_plan(c,plan)
        g=controls.heads(c,{('GLOBAL','global')})[('GLOBAL','global')]
        controls.apply(c,actor_id=1,command_id=str(uuid4()),reason='126-day synthetic benchmark',
            changes=[change('GLOBAL','global',dict(g['payload'],lookback_days=126),g['version'])])
        c.exec_driver_sql("""UPDATE public.purchasing_history_coverage SET start_at='2026-06-01T07:00Z';
          INSERT INTO public.purchasing_history_coverage(source,location_id,start_at,through_at,verified_at)
          SELECT source,location_id,'2026-06-01T07:00Z','2026-10-27T12:00Z','2026-10-27T12:00Z'
          FROM (VALUES ('SALES'),('MOVEMENTS')) x(source)
          CROSS JOIN (VALUES ('FIXTURE_LOC2'),('FIXTURE_LOC3'),('FIXTURE_LOC4')) y(location_id)
          ON CONFLICT(source,location_id) DO NOTHING;
          UPDATE public.ordering_inventory_refresh_runs SET expected_variation_count=1322,active_store_count=4,
            expected_pair_count=5288,covered_pair_count=5288,missing_pair_count=0;
          INSERT INTO public.ordering_current_inventory(square_variation_id,store_id,square_location_id,
             counted_quantity,source_calculated_at,refreshed_at,freshness_state,refresh_run_id)
          SELECT c.square_variation_id,s.id,s.square_location_id,10,'2026-10-27T11:00Z','2026-10-27T11:55Z','FRESH',1
          FROM public.ordering_catalog_identity c CROSS JOIN public.stores s WHERE s.active
          ON CONFLICT(square_variation_id,store_id) DO UPDATE SET counted_quantity=10;""")
    with reading(e) as c:
        before=public_fingerprints(c);began=perf_counter()
        result,evidence=stock.compute(c,source_namespace=NS,as_of=AS_OF)
        seconds=perf_counter()-began
        assert len(result)==1322 and sum(len(r['stores']) for r in result)==5288
        assert evidence['source_queries']<=300
        assert any(r['daily'] is not None for r in result)
        assert public_fingerprints(c)==before
    artifact=dict(synthetic=True,products=1322,storePairs=5288,historyDays=126,
                  evaluationSeconds=round(seconds,3),sourceQueries=evidence['source_queries'],
                  historyBatchMaximum=100,publicTablesUnchanged=True)
    directory=tmp_path
    (directory/'performance.json').write_text(json.dumps(artifact,indent=2))
    print(json.dumps(artifact))



def test_movement_read_horizon_does_not_change_approved_velocity_window(prepared):
    from app.purchasing_v4.calculation_source import load_snapshot
    from app.purchasing_v4.calculation import estimate
    from app.purchasing_v4.emergency import movement
    from test_purchasing_v4_calculation import configuration
    from test_purchasing_v4_postgres import AS_OF,AGE
    e,vid,_=prepared
    with e.begin() as c:
        c.execute(text("UPDATE public.ordering_current_inventory SET counted_quantity=100"))
    config=configuration(lookback_days=20,recent_days=10,forecast_method='calendar_average')
    with reading(e) as c:
        source=load_snapshot(c,config,as_of=AS_OF,max_age=AGE,source_namespace=NS,minimum_history_days=56)
        row=next(r for r in source.rows if r.variation_id==vid and r.store_id=='1')
        forecast=estimate(row,config.global_parameters,as_of=AS_OF)
        assert forecast.weekly_units is not None
        assert float(forecast.weekly_units/7)==0.1
        assert movement(row.history,AS_OF.astimezone(__import__('zoneinfo').ZoneInfo('America/Los_Angeles')).date(),14)==2
        assert movement(row.history,AS_OF.astimezone(__import__('zoneinfo').ZoneInfo('America/Los_Angeles')).date(),56) is None



@pytest.mark.parametrize('configuration_enabled',[False,True])
def test_integrated_v4_uses_real_owner_boundary_and_preserves_paused_controls(prepared,monkeypatch,configuration_enabled):
    from types import SimpleNamespace
    from app import main,db
    from app.config import settings
    from app.auth import get_current_principal,Role
    from app.purchasing_v4.integration_app import create_app,Capabilities
    from app.purchasing_v4.production_target import OwnerInspectionTarget
    e,_,_=prepared
    with e.begin() as c:
        c.execute(text("INSERT INTO public.principals(id,username,password_hash,role,active) VALUES (3,'another-synthetic-admin','not-login-capable','ADMIN',true)"))
    application=FastAPI();install_csrf_cookie_middleware(application)
    @application.get('/')
    def root(request:Request,db=None):
        return {'legacy':'retained'}
    monkeypatch.setattr(main,'app',application)
    monkeypatch.setattr(db,'engine',e)
    monkeypatch.setattr(settings,'purchasing_owner_principal_id',1)
    def principal(request:Request):
        value=request.headers.get('x-synthetic-principal')
        if value not in ('1','3'):
            raise HTTPException(401,'Sign in required')
        return SimpleNamespace(id=int(value),role=Role.ADMIN,active=True)
    application.dependency_overrides[get_current_principal]=principal
    target=OwnerInspectionTarget(e.url.database,e.url.host,1,e.url.username)
    app=create_app(e.url.render_as_string(hide_password=False),source_namespace=NS,
        owner_principal_id=1,target=target,
        capabilities=Capabilities(workspace=True,generation=configuration_enabled,configuration=configuration_enabled))
    try:
        with TestClient(app) as client:
            assert client.get(PAGE).status_code==401
            assert client.get(PAGE,headers={'x-synthetic-principal':'3'}).status_code==403
            assert client.get(API+'/rows',headers={'x-synthetic-principal':'3'}).status_code==403
            headers={'x-synthetic-principal':'1'}
            assert client.get(PAGE,headers=headers).status_code==200
            assert 'emergency-stock/assets/nav.js' in client.get('/purchasing-v4',headers=headers).text
            assert client.get(API+'/rows',headers=headers).json()['can_change_purchasing'] is configuration_enabled
            headers['X-CSRF-Token']=client.cookies['csrf_token']
            result=client.post(API+'/purchasing-status',json={},headers=headers)
            assert result.status_code==(422 if configuration_enabled else 503)
    finally:
        app.state.purchasing_v4.state.engine.dispose()



def test_completion_between_status_read_and_lock_probe_is_not_an_interruption(prepared):
    from sqlalchemy import event
    e,_,_=prepared;publish(prepared)
    with e.begin() as c:
        c.execute(text("UPDATE purchasing_v4.emergency_run SET status='RUNNING'"))
    switched=[False]
    def completed(connection,cursor,statement,parameters,context,executemany):
        if 'pg_try_advisory_lock' in statement and not switched[0]:
            switched[0]=True
            with e.begin() as writer:
                writer.execute(text("UPDATE purchasing_v4.emergency_run SET status='SUCCEEDED'"))
    event.listen(e,'before_cursor_execute',completed)
    try:
        assert stock.status(e)['status']=='SUCCEEDED'
    finally:
        event.remove(e,'before_cursor_execute',completed)


def test_old_calculation_results_require_new_manual_check(prepared):
    e,_,_=prepared;publish(prepared)
    with e.begin() as c:
        c.execute(text("UPDATE purchasing_v4.emergency_run SET evidence=evidence-'algorithm_version'"))
        result=read.page(c,status='all')
        assert result['calculation_changed']
        assert result['rows'] and all(r['stale'] for r in result['rows'])
        assert all('CALCULATION_CHANGED' in r['issues'] for r in result['rows'])
        assert read.page(c)['total']==0
