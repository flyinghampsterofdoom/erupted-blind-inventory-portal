"""Review-list parity, real mutations and concurrent request qualification."""
from datetime import date
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier,Lock
from urllib.parse import urlencode
import pytest
from starlette.requests import Request
from sqlalchemy import select
from app import models as m
from app.routers import v2_scheduling as routes
from app.services import read_scope,v2_scheduling_policy_service as policy
from app.services.v2_scheduling_time_off_service import time_off_review_context
from app.services.v2_scheduling_rules_service import review_time_off_request
from test_v2_scheduling_foundation import scheduling_db
from test_v2_employee_profiles import employee_client
from timeoff_release_support import baseline_algorithms,freeze,seed_reviews


@pytest.mark.parametrize('query',[{}, {'status':'ALL','sort':'employee'}, {'status':'PENDING','sort':'submitted'}, {'employee':'alex'}])
def test_request_list_has_identical_complete_results_and_sorting(scheduling_db,monkeypatch,query):
    Sessions,actor,ids,_=scheduling_db
    with Sessions() as db:seed_reviews(db,actor,ids)
    class Templates:
        def TemplateResponse(self,name,context):return context
    monkeypatch.setattr(routes,'_visible_navigation',lambda request:[])
    request=Request(dict(type='http',method='GET',path='/v2/scheduling/time-off',query_string=urlencode(query).encode(),headers=[],app=SimpleNamespace(state=SimpleNamespace(templates=Templates()))))
    with Sessions() as db:
        with baseline_algorithms():old=routes.time_off_queue_page(request,_feature=actor,principal=actor,db=db)
        expected=freeze({k:old[k] for k in ('rows','pending_count','selected_status','sort_key')})
        new=routes.time_off_queue_page(request,_feature=actor,principal=actor,db=db)
        assert freeze({k:new[k] for k in ('rows','pending_count','selected_status','sort_key')})==expected
        assert not db.new and not db.dirty and not db.deleted and read_scope.KEY not in db.info


def test_approval_cancellation_and_schedule_change_refresh_review(scheduling_db):
    Sessions,actor,ids,_=scheduling_db
    with Sessions() as db:data=seed_reviews(db,actor,ids)
    with Sessions() as db:
        def review():return time_off_review_context(db,request_id=data['first'],analysis_date=date(2026,12,12))
        def codes(context):
            return {code for day in context.operational.date_impacts if day.request_date==date(2027,1,29)
                for position in day.positions for candidate in position.candidates if candidate.employee_id==ids['blair'] for code in candidate.constraint_codes}
        with read_scope.reuse_reads(db):
            before=review();assert 'APPROVED_TIME_OFF' not in codes(before)
            request=db.get(m.TimeOffRequest,data['second'])
            review_time_off_request(db,principal=actor,request_id=request.id,status=m.TimeOffRequestStatus.APPROVED,
                management_review_note='Qualification coverage plan acknowledged.',decision_category='qualification',analysis_date=date(2026,12,12),expected_revision=request.revision)
            approved=review();assert 'APPROVED_TIME_OFF' in codes(approved)
            expected=freeze(approved)
            with baseline_algorithms():assert freeze(review())==expected
            cancellation=m.TimeOffRequest(employee_id=ids['blair'],start_date=request.start_date,end_date=request.end_date,
                full_day=True,reason_category_id=ids['vacation'],status=m.TimeOffRequestStatus.PENDING,
                replaces_request_id=request.id,requests_cancellation=True,created_by_principal_id=actor.id,updated_by_principal_id=actor.id)
            db.add(cancellation);db.flush()
            review_time_off_request(db,principal=actor,request_id=cancellation.id,status=m.TimeOffRequestStatus.APPROVED,
                management_review_note='Qualification cancellation acknowledged.',decision_category='qualification',analysis_date=date(2026,12,12),expected_revision=cancellation.revision)
            assert request.status==m.TimeOffRequestStatus.CANCELLED
            cancelled=review();assert 'APPROVED_TIME_OFF' not in codes(cancelled)
            shift=db.get(m.ScheduleShift,data['shifts'][0]);shift.employee_id=ids['blair'];db.flush()
            changed=review();assert changed.operational.required_positions_affected < cancelled.operational.required_positions_affected
            expected=freeze(changed)
            with baseline_algorithms():assert freeze(review())==expected
            db.rollback()
            assert freeze(review())==freeze(before)
        assert read_scope.KEY not in db.info


def test_parallel_review_http_requests_do_not_share_history_or_mutable_state(employee_client,monkeypatch):
    client,current,Sessions,ids=employee_client
    with Sessions() as db:seed_reviews(db,current['principal'],ids)
    barrier=Barrier(2);lock=Lock();seen=set();observations=[];original=policy._load_longview_historical_credit_rows
    def observed(db,**kwargs):
        with lock:
            first=id(db) not in seen
            if first:seen.add(id(db))
        if first:barrier.wait(timeout=15)
        result=original(db,**kwargs)
        if first:
            with lock:observations.append((db,db.info[read_scope.KEY],result))
        return result
    monkeypatch.setattr(policy,'_load_longview_historical_credit_rows',observed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=[future.result(timeout=60) for future in [pool.submit(client.get,'/v2/scheduling/time-off') for _ in range(2)]]
    assert all(r.status_code==200 and 'Time-off review queue' in r.text for r in responses)
    assert len(observations)==2
    a,b=observations;assert a[0] is not b[0] and a[1] is not b[1] and a[2] is not b[2]
    assert a[1]['values'] is not b[1]['values'] and a[1]['results'] is not b[1]['results']
    a[2].append({'qualification_mutation':True});assert not any('qualification_mutation' in row for row in b[2])
    assert all(read_scope.KEY not in db.info for db,_,_ in observations)
