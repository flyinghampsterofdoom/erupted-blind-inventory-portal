"""Pinned pre-correction algorithms, used only as qualification references."""
from contextlib import contextmanager
from pathlib import Path
from datetime import date, time
from decimal import Decimal
import dataclasses,enum,importlib,json
from sqlalchemy import inspect
import test_v2_scheduling_foundation as foundation
from app import models as m
from app.services.v2_scheduling_rules_service import upsert_employee_profile,create_coverage_requirement
from app.services.v2_scheduling_service import create_draft_period,create_shift


def freeze(value):
    if dataclasses.is_dataclass(value):return {f.name:freeze(getattr(value,f.name)) for f in dataclasses.fields(value)}
    if isinstance(value,dict):return {str(k):freeze(v) for k,v in value.items()}
    if isinstance(value,(tuple,list)):return [freeze(v) for v in value]
    if isinstance(value,enum.Enum):return value.value
    state=inspect(value,raiseerr=False)
    if state is not None and hasattr(state,'mapper'):return {a.key:freeze(getattr(value,a.key)) for a in state.mapper.column_attrs}
    return value


@contextmanager
def baseline_algorithms():
    reference=json.loads((Path(__file__).parent/'fixtures/timeoff_review_baseline.json').read_text())
    assert reference['revision']=='0a0534b60fb63836d17eff80aace14099e9351e6'
    saved=[]
    try:
        for name,record in reference['modules'].items():
            module=importlib.import_module('app.services.'+name)
            for name,source in record['functions'].items():
                saved.append((module,name,getattr(module,name)))
                exec(compile(source,'<pinned review baseline>','exec'),module.__dict__)
        yield
    finally:
        for module,name,function in reversed(saved):setattr(module,name,function)


def seed_reviews(db,actor,ids):
    charlie=foundation._extra_employee(db,'Charlie Three')
    for eid in (ids['alex'],ids['blair'],charlie.id):
        upsert_employee_profile(db,principal=actor,employee_id=eid,home_store_id=ids['north'],
            target_weekly_hours=Decimal('40'),week_a_workdays_mask=foundation.weekdays_to_mask((1,3,5,6)),
            week_b_workdays_mask=foundation.weekdays_to_mask((1,3,5,6)),allowed_store_ids=(ids['north'],ids['south']))
    create_coverage_requirement(db,principal=actor,store_id=ids['north'],day_of_week=5,
        start_time=time(9),end_time=time(17),minimum_employee_count=1,allowed_store_ids=(ids['north'],ids['south']))
    period=create_draft_period(db,principal=actor,week_start=date(2027,1,24))
    created=[]
    for day in (date(2027,1,29),date(2027,1,30)):
        result=create_shift(db,principal=actor,schedule_period_id=period.id,expected_version=period.version,
            values=foundation._shift(ids['alex'],ids['north'],day),allowed_store_ids=(ids['north'],ids['south']))
        created.append(result.shift_id)
    first=foundation._pending_request(db,actor,ids,employee_id=ids['alex'],start_date=date(2027,1,29),end_date=date(2027,1,31))
    second=foundation._pending_request(db,actor,ids,employee_id=ids['blair'],start_date=date(2027,1,29))
    third=foundation._pending_request(db,actor,ids,employee_id=charlie.id,start_date=date(2027,2,2))
    db.commit()
    return dict(first=first.id,second=second.id,third=third.id,charlie=charlie.id,shifts=created)
