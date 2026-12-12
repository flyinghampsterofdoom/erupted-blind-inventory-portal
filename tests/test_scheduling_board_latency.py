"""Isolated four-store board profiling; never opens an operational database."""
import cProfile
import io
import json
import pstats
from time import perf_counter
from collections import Counter
import pytest
from sqlalchemy import event
from app import models as m
from app.auth import Principal, Role
from app.services.v2_scheduling_board_service import serialize_week_board
from test_scheduling_swap_performance import representative, WEEK
import test_v2_scheduling_foundation as foundation

from board_latency_support import scheduling_db, fixed_board_clock

@pytest.mark.parametrize('published', [False, True], ids=['draft', 'published'])
def test_board_profile(scheduling_db, published):
    Session, actor, ids, engine = scheduling_db
    with Session() as db:
        per, rows, stores = representative(db, actor, ids, published=published)
        pid = per.id
    principal = Principal(actor.id, actor.username, Role.ADMIN, None, True)
    sql = Counter()
    def count(conn,cursor,statement,parameters,context,many):
        sql['queries'] += 1
        sql[statement.split()[0]] += 1
    event.listen(engine, 'before_cursor_execute', count)
    profile = cProfile.Profile()
    try:
        with Session() as db:
            started = perf_counter()
            profile.enable()
            board = serialize_week_board(db, week_start=WEEK,
                selected_store_ids=stores, all_authorized_store_ids=stores,
                permission_flags={}, principal=principal, schedule_period_id=pid)
            profile.disable()
            elapsed = (perf_counter()-started)*1000
        assert len(board['shifts']) == 28
        stream = io.StringIO()
        pstats.Stats(profile,stream=stream).strip_dirs().sort_stats('cumulative').print_stats(35)
        print(json.dumps({'operation':'board_get_baseline','published':published,
            'elapsed_ms':elapsed,'sql':dict(sql),'employees':117,'periods':50,'shifts':1312}))
        print(stream.getvalue())
    finally:
        event.remove(engine, 'before_cursor_execute', count)


@pytest.mark.parametrize('shape', ['original', 'revision_history', 'future_published', 'future_draft', 'empty'])
def test_complete_request_profile(scheduling_db, monkeypatch, shape, caplog, tmp_path):
    from fastapi.testclient import TestClient
    from fastapi import Request
    from app.main import app
    from app.config import settings
    from app.db import get_db
    from app.security import sessions
    from app.services import v2_square_data_service as square
    from app.services import v2_scheduling_coverage_service as coverage
    from app.services import v2_scheduling_policy_service as policy
    from contextvars import ContextVar
    from functools import wraps
    from threading import Lock
    from sqlalchemy.orm import sessionmaker
    from app.performance import PerformanceSession, instrument_engine
    Session, actor, ids, engine = scheduling_db
    instrument_engine(engine)
    Session = sessionmaker(bind=engine, class_=PerformanceSession,
        expire_on_commit=False, autoflush=False)
    with Session() as db:
        db.get(m.Principal, actor.id).role = m.PrincipalRole.ADMIN
        if shape == 'original':
            per, rows, stores = representative(db, actor, ids, published=True)
            request_week=WEEK
        else:
            from board_latency_support import load_board_shape
            per, stores=load_board_shape(db,actor)
            request_week=per.week_start_date
            from datetime import timedelta
            from sqlalchemy import select
            if shape.startswith('future_'):
                request_week+=timedelta(days=7)
                per=db.scalar(select(m.SchedulePeriod).where(m.SchedulePeriod.week_start_date==request_week,m.SchedulePeriod.status==m.SchedulePeriodStatus.PUBLISHED))
                if shape=='future_draft':
                    per.status=m.SchedulePeriodStatus.DRAFT
                    per.published_at=None
            elif shape=='empty':
                request_week+=timedelta(weeks=18)
        token = sessions.create_web_session(db, actor.id, None, 'local-profile')
        db.commit()
    monkeypatch.setattr(sessions, 'SessionLocal', Session)
    monkeypatch.setattr(square, 'SessionLocal', Session)
    def database(request: Request):
        with Session() as db:
            db.info['permission_override_maps'] = getattr(request.state, 'permission_override_maps', None)
            yield db
    app.dependency_overrides[get_db] = database
    monkeypatch.setattr(settings, 'v2_enabled_features', 'staff_scheduling_v2')
    monkeypatch.setattr(settings, 'v2_principal_features', '')
    monkeypatch.setattr(settings, 'session_cookie_secure', False)
    monkeypatch.setattr(settings, 'performance_metrics_enabled', True)
    monkeypatch.setattr(settings, 'performance_sample_rate', 1.)
    stack = ContextVar('profile_stack', default=())
    measurements = {}
    cache_samples=[]
    guard = Lock()
    def wrap(obj, name, label):
        original = getattr(obj,name)
        @wraps(original)
        def measured(*args,**kwargs):
            begin=perf_counter()
            if label=='assignment_eligibility':
                state=args[0].info.get('_operation_read_scope')
                if state:cache_samples.append({'results':len(state['results']),'values':len(state['values']),'rows':state['rows'],'facts':sum(k[0]=='effective_assignment_facts' for k in state['values'] if isinstance(k,tuple))})
            parent=stack.get()
            item={'label':label,'children':0.}
            token_=stack.set(parent+(item,))
            try:return original(*args,**kwargs)
            finally:
                ms=(perf_counter()-begin)*1000
                stack.reset(token_)
                if parent:parent[-1]['children'] += ms
                with guard:
                    row=measurements.setdefault(label,{'calls':0,'inclusive_ms':0.,'self_ms':0.})
                    row['calls']+=1;row['inclusive_ms']+=ms;row['self_ms']+=ms-item['children']
        monkeypatch.setattr(obj,name,measured)
    from app.routers import v2_scheduling as routes
    from app.services import v2_scheduling_prebeta_service as prebeta
    for obj,name,label in [
        (sessions,'load_session_from_token','authentication'),
        (sessions,'effective_permission_flags','permissions'),
        (sessions,'square_data_status','square_banner'),
        (routes,'resolve_request_store_scope','store_scope'),
        (routes,'serialize_week_board','board_serialization'),
        (coverage,'evaluate_schedule_warnings','warnings'),
        (policy,'evaluate_assignment','assignment_eligibility'),
        (policy,'_load_effective_assignment_facts','effective_assignment_facts'),
        (policy,'weekly_longview_travelers','traveler_validation'),
        (prebeta,'publication_status','publication_status'),
        (app.state.templates,'TemplateResponse','template_render'),
    ]:wrap(obj,name,label)
    sql=[]
    def before(conn,cursor,statement,parameters,context,many):
        context._board_profile_start=perf_counter()
    def after(conn,cursor,statement,parameters,context,many):
        sql.append({'ms':(perf_counter()-context._board_profile_start)*1000,
            'stage':stack.get()[-1]['label'] if stack.get() else 'other',
            'statement':' '.join(statement.split())})
    event.listen(engine,'before_cursor_execute',before)
    event.listen(engine,'after_cursor_execute',after)
    try:
        client=TestClient(app,follow_redirects=False)
        client.cookies.set(settings.session_cookie_name,token)
        records=[]
        for run in range(30 if shape=='revision_history' else 1):
            measurements.clear();cache_samples.clear();sql.clear()
            started=perf_counter()
            response=client.get('/v2/scheduling/week',params={'start':str(request_week)})
            elapsed=(perf_counter()-started)*1000
            assert response.status_code==200,response.text[:300]
            assert 'Schedule Board' in response.text
            if shape not in ('original','empty'):
                assert len(sql)<2500
                assert measurements['effective_assignment_facts']['calls']==1
                assert elapsed<3000
            duplicates=Counter(row['statement'] for row in sql)
            telemetry=[json.loads(r.message) for r in caplog.records if r.name=='erupted.performance' and 'request_performance' in r.message]
            metrics=next(r for r in reversed(telemetry) if r.get('route')=='/v2/scheduling/week')
            assert metrics['scheduling_route_calls']==1
            assert metrics['scheduling_board_calls']==1
            assert metrics['permission_resolution_calls']==1
            assert metrics['square_banner_calls']==1
            assert metrics['sql_count']>0
            sql_by_stage={}
            for row in sql:
                item=sql_by_stage.setdefault(row['stage'],{'queries':0,'ms':0.})
                item['queries']+=1;item['ms']+=row['ms']
            record={'operation':'full_board_http_profile','shape':shape,'run':run,'http_ms':elapsed,
                'sql_ms':sum(r['ms'] for r in sql),'sql_count':len(sql),
                'stages':measurements,'sql_by_stage':sql_by_stage,'request_telemetry':metrics,'cache_samples':cache_samples[::10]+cache_samples[-1:],'top_queries':[(q[:100],n) for q,n in duplicates.most_common(8)]}
            from pathlib import Path
            evidence=tmp_path;evidence.mkdir(parents=True,exist_ok=True)
            (evidence/('profile-'+shape+'-'+str(run)+'.json')).write_text(json.dumps(record,indent=2,default=str))
            records.append(json.loads(json.dumps(record,default=str)))
            print(json.dumps(record,default=str))
        from statistics import median
        from math import ceil
        def distribution(field):
            values=sorted(row[field] for row in records)
            return {'median':median(values),'p95_nearest_rank':values[ceil(.95*len(values))-1]}
        summary={'shape':shape,'samples':len(records),'http_ms':distribution('http_ms'),
            'warning_ms':{'median':median(r['stages'].get('warnings',{}).get('inclusive_ms',0) for r in records)},
            'sql_counts':[r['sql_count'] for r in records],
            'assignment_history_builds':[r['stages'].get('effective_assignment_facts',{}).get('calls',0) for r in records],
            'scope':'local in-process ASGI; no production measurement'}
        (tmp_path/('performance-summary-'+shape+'.json')).write_text(json.dumps(summary,indent=2))
        print(json.dumps({'performance_summary':summary}))
    finally:
        app.dependency_overrides.pop(get_db,None)
        event.remove(engine,'before_cursor_execute',before)
        event.remove(engine,'after_cursor_execute',after)
