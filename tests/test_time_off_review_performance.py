"""History reuse must preserve isolation, invalidation, cutoffs and budgets."""
from datetime import date, time
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from app.models import Store
from app.services import read_scope, v2_scheduling_policy_service as policy


def facts(db,store_id=1,day=date(2026,12,13),clock=None):
    return policy._longview_historical_credit_rows(db,store_id=store_id,before_date=day,through_time=clock)


def test_history_reused_per_cutoff_and_store_without_mutable_leakage(monkeypatch):
    engine=create_engine('sqlite://');calls=[]
    def load(db,**values):calls.append(values);return [{'credited_employee_ids':[7]}]
    monkeypatch.setattr(policy,'_load_longview_historical_credit_rows',load)
    with Session(engine) as first,Session(engine) as concurrent:
        with read_scope.reuse_reads(first):
            facts(first)[0]['credited_employee_ids'].append(99)
            assert facts(first)[0]['credited_employee_ids']==[7] and len(calls)==1
            facts(first,clock=time(10));facts(first,clock=time(11))
            facts(first,store_id=2);facts(first,day=date(2026,12,14))
            assert len(calls)==5
            with read_scope.reuse_reads(concurrent):
                assert facts(concurrent)[0]['credited_employee_ids']==[7] and len(calls)==6
            assert read_scope.KEY not in concurrent.info
        assert read_scope.KEY not in first.info
        with read_scope.reuse_reads(first):facts(first)
        assert len(calls)==7
        facts(first);facts(first)
        assert len(calls)==9
    engine.dispose()


def test_history_invalidates_dirty_flush_bulk_write_commit_and_rollback(monkeypatch):
    engine=create_engine('sqlite://');Store.__table__.create(engine)
    def load(db,**values):return [{'name':db.scalar(select(Store.name).where(Store.id==1))}]
    monkeypatch.setattr(policy,'_load_longview_historical_credit_rows',load)
    def name(db):return facts(db)[0]['name']
    with Session(engine,expire_on_commit=False) as db:
        db.add(Store(id=1,name='Original',active=True));db.commit()
        with read_scope.reuse_reads(db):
            assert name(db)=='Original'
            db.get(Store,1).name='Dirty';assert name(db)=='Dirty'
            db.flush();assert name(db)=='Dirty'
            db.rollback();assert name(db)=='Original'
            db.execute(update(Store).where(Store.id==1).values(name='Bulk'))
            assert name(db)=='Bulk'
            db.commit();assert name(db)=='Bulk'
            db.get(Store,1).name='Final';db.flush();assert name(db)=='Final'
            db.rollback();assert name(db)=='Bulk'
    engine.dispose()


def test_history_respects_original_row_budget(monkeypatch):
    engine=create_engine('sqlite://');calls=[]
    monkeypatch.setattr(read_scope,'MAX_ROWS',1)
    def load(*a,**kw):calls.append(1);return [{'id':1},{'id':2}]
    monkeypatch.setattr(policy,'_load_longview_historical_credit_rows',load)
    with Session(engine) as db,read_scope.reuse_reads(db):
        for _ in range(2):assert len(facts(db))==2
        assert len(calls)==2 and db.info[read_scope.KEY]['rows']==0
    engine.dispose()


def test_generation_cache_remains_independent_and_defensive(monkeypatch):
    engine=create_engine('sqlite://');calls=[]
    def load(*a,**kw):calls.append(1);return [{'credited_employee_ids':[7]}]
    monkeypatch.setattr(policy,'_load_longview_historical_credit_rows',load)
    with Session(engine) as db:
        db.info['generation_historical_facts']={}
        for _ in range(2):
            result=facts(db);assert result[0]['credited_employee_ids']==[7]
            result[0]['credited_employee_ids'].append(99)
        assert len(calls)==1 and read_scope.KEY not in db.info
    engine.dispose()
