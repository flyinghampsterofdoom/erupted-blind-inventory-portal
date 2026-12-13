"""Fresh-process service/RSS measurement on the owned synthetic database only."""
from pathlib import Path
import sys,json,time,resource,platform,hashlib,importlib,os
from concurrent.futures import ThreadPoolExecutor
from datetime import date,datetime,time as clock,timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import create_engine,select,func
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from app import models as m
from app.auth import Principal,Role
from app.performance import PerformanceSession,current,instrument_engine
from app.services import read_scope,v2_scheduling_policy_service as policy
from app.services.v2_scheduling_board_service import serialize_week_board
from app.services.v2_scheduling_time_off_service import time_off_review_context
from app.services.access_control_service import effective_permission_flags
from timeoff_release_support import baseline_algorithms,freeze


def main():
    config=json.loads(sys.argv[1]);url=make_url(config['database_url'])
    admin=make_url(os.environ['TEST_POSTGRES_ADMIN_URL'])
    assert url.host==admin.host=='127.0.0.1' and url.port==admin.port and url.port in (5432,55486)
    assert url.username==admin.username and url.password==admin.password and url.database.startswith('erupted_scheduling_')
    instant=datetime(2026,12,12,12,tzinfo=ZoneInfo('America/Los_Angeles'))
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls,tz=None):return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
    for name in ('v2_scheduling_board_service','v2_scheduling_coverage_service','v2_scheduling_policy_service',
                 'v2_scheduling_lead_duty_service','v2_scheduling_attendance_service','v2_scheduling_exception_service',
                 'v2_scheduling_history_service','scheduling_training_service'):
        setattr(importlib.import_module('app.services.'+name),'datetime',FrozenDateTime)
    engine=create_engine(config['database_url']);instrument_engine(engine)
    Sessions=sessionmaker(class_=PerformanceSession,expire_on_commit=False)
    actor=Principal(config['principal_id'],'qualification',Role.ADMIN,None,True)
    def operation(kind):
        sample=dict(sql_count=0,sql_ms=0.,connection_ms=0.,event_loop_lag_max_ms=0.,correlation_id='isolated-release-benchmark',historical_credit_builds=0)
        token=current.set(sample);began=time.perf_counter()
        try:
            with engine.connect().execution_options(isolation_level='REPEATABLE READ') as c:
                with c.begin():
                    c.exec_driver_sql('SET TRANSACTION READ ONLY')
                    with Sessions(bind=c) as db:
                        if kind=='board':
                            payload=serialize_week_board(db,week_start=date.fromisoformat(config['week']),selected_store_ids=tuple(config['stores']),
                                all_authorized_store_ids=tuple(config['stores']),permission_flags=effective_permission_flags(db,principal=actor),
                                principal=actor,schedule_period_id=config['period_id'],historical_admin=True,removal_admin=True)
                        else:
                            with read_scope.reuse_reads(db):
                                requests=list(db.scalars(select(m.TimeOffRequest).where(m.TimeOffRequest.status==m.TimeOffRequestStatus.PENDING).order_by(m.TimeOffRequest.start_date,m.TimeOffRequest.created_at,m.TimeOffRequest.id)))
                                payload=[time_off_review_context(db,request_id=r.id,analysis_date=date(2026,12,12)) for r in requests]
                        service=time.perf_counter()-began
                        serialized=json.dumps(freeze(payload),sort_keys=True,default=str).encode()
                        assert not db.new and not db.dirty and not db.deleted and read_scope.KEY not in db.info
            sample.pop('event_loop_lag_max_ms');sample.pop('correlation_id')
            return dict(kind=kind,service_seconds=service,serialization_and_cleanup_seconds=time.perf_counter()-began-service,
                total_seconds=time.perf_counter()-began,full_result_sha256=hashlib.sha256(serialized).hexdigest(),metrics=sample)
        finally:current.reset(token)
    def run():
        original=policy._load_longview_historical_credit_rows
        def counted(*a,**kw):
            sample=current.get()
            if sample is not None:sample['historical_credit_builds']+=1
            return original(*a,**kw)
        policy._load_longview_historical_credit_rows=counted
        began=time.perf_counter();workload=config['workload']
        if workload in ('board','review'):operations=[operation(workload)]
        elif workload=='both_serial':operations=[operation('board'),operation('review')]
        else:
            assert workload=='both_concurrent'
            with ThreadPoolExecutor(max_workers=2) as pool:operations=[f.result(timeout=180) for f in [pool.submit(operation,'board'),pool.submit(operation,'review')]]
        elapsed=time.perf_counter()-began
        lifetime_rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*(1 if platform.system()=='Darwin' else 1024)
        # Linux preserves lifetime resource usage across exec. Its pre-exec
        # high-water can belong to the pytest parent, not this executable image.
        if platform.system()=='Linux':
            fields=Path('/proc/self/status').read_text().splitlines()
            rss=int(next(line.split()[1] for line in fields if line.startswith('VmHWM:')))*1024
            memory_source='/proc/self/status VmHWM (current executable image)'
        else:
            rss=lifetime_rss
            memory_source='getrusage RUSAGE_SELF (bytes on Darwin)'

        print('TIMEOFF_BENCHMARK '+json.dumps(dict(mode=config['mode'],workload=workload,wall_seconds=elapsed,
            fresh_process_peak_rss_bytes=rss,process_lifetime_peak_rss_bytes=lifetime_rss,memory_measurement_source=memory_source,operations=operations,board_optimization_present=True,process_isolation=True,owned_synthetic_database=True)),flush=True)
    try:
        if config['mode']=='baseline':
            with baseline_algorithms():run()
        else:run()
    finally:engine.dispose()

if __name__=='__main__':main()
