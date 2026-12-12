"""Anonymized scheduling shape loader for the isolated latency regression."""
import json
from pathlib import Path
from datetime import date, datetime, time
from decimal import Decimal
from sqlalchemy import select, update, DateTime, Date, Time, Numeric, create_engine, text
import pytest
import test_v2_scheduling_foundation as foundation
from app import models as m

def load_board_shape(db, actor):
    data=json.loads((Path(__file__).parent/'fixtures/scheduling_board_shape.json').read_text())
    for employee in db.scalars(select(m.Employee)):
        employee.active=False; employee.scheduling_active=False
    for store in db.scalars(select(m.Store)):
        store.active=False
    db.flush()
    pending=[]
    for name,rows in data.items():
        if name.startswith('_'):continue
        table=m.Base.metadata.tables[name]
        for raw in sorted(rows,key=lambda r:r.get('id',0)):
            row=dict(raw)
            for column in table.c:
                key=column.name
                if key.endswith('_principal_id') and (key in row or not column.nullable):
                    row[key]=actor.id if row.get(key) is not None or not column.nullable else None
                if key=='id' or key not in row or row[key] is None:continue
                if isinstance(column.type,DateTime):row[key]=datetime.fromisoformat(row[key])
                elif isinstance(column.type,Date):row[key]=date.fromisoformat(row[key])
                elif isinstance(column.type,Time):row[key]=time.fromisoformat(row[key])
                elif isinstance(column.type,Numeric):row[key]=Decimal(row[key])
            if name=='schedule_periods' and row.get('historical_locked_at'):
                row.update(historical_locked_by_principal_id=actor.id,historical_reason='Synthetic historical attestation')
            if name=='special_store_rotation_states':row['queue_position']=row['employee_id']
            if name=='scheduling_eligibility_periods':row['legacy_unknown_start']=row.get('start_date') is None
            if name=='employees':
                row.update(full_name=f'Worker {row["id"]}',normalized_name=f'worker {row["id"]}',visible_to_leads=True)
            if name=='stores':
                row.update(name=f'Store {row["id"]}',square_location_id=f'LOCAL-{row["id"]}')
            if name=='time_off_requests':row['reason_category_id']=db.scalar(select(m.TimeOffReasonCategory.id).limit(1))
            if name=='store_special_hours':row['event_name']='Synthetic exception'
            for key in ('source_shift_id','supersedes_schedule_period_id'):
                if row.get(key):
                    pending.append((table,row['id'],key,row[key]));row[key]=None
            db.execute(table.insert().values(**row))
    for table,id_,key,value in pending:
        db.execute(update(table).where(table.c.id==id_).values(**{key:value}))
    db.commit()
    week=date.fromisoformat(data['_meta']['week'])
    per=db.scalar(select(m.SchedulePeriod).where(m.SchedulePeriod.week_start_date==week,
        m.SchedulePeriod.status==m.SchedulePeriodStatus.PUBLISHED))
    stores=tuple(db.scalars(select(m.Store.id).where(m.Store.active.is_(True)).order_by(m.Store.id)))
    return per,stores

@pytest.fixture
def scheduling_db(monkeypatch):
    """Owned disposable PostgreSQL only; this suite does not qualify migrations."""
    def create_synthetic(url):
        engine=create_engine(url)
        try:
            with engine.begin() as connection:
                connection.execute(text('CREATE EXTENSION IF NOT EXISTS citext'))
                m.Base.metadata.create_all(connection)
        finally:
            engine.dispose()
    monkeypatch.setattr(foundation,'upgrade_database',create_synthetic)
    yield from foundation.scheduling_db.__wrapped__()


@pytest.fixture(autouse=True)
def fixed_board_clock(scheduling_clock):
    scheduling_clock(date(2026,12,12),
        'app.services.v2_scheduling_board_service',
        'app.services.v2_scheduling_coverage_service',
        'app.services.v2_scheduling_policy_service',
        'app.services.v2_scheduling_lead_duty_service',
        'app.services.v2_scheduling_attendance_service',
        'app.services.v2_scheduling_exception_service',
        'app.services.v2_scheduling_history_service',
        'app.services.scheduling_training_service')
