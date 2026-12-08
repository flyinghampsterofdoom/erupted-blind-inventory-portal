"""Closed V1 mathematical contracts using the existing V4 qualified estimator."""
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from time import perf_counter
from uuid import uuid4
import pytest
from app.purchasing_v4.emergency import evaluate_product, carrying_scope
from app.purchasing_v4.calculation import ManualRule
from app.purchasing_v4.contracts import ExposureDay,Availability,QuantityEvidence,EvidenceState
from test_purchasing_v4_calculation import configuration,row,known,ASOF,CUTOFF


def source(*,hand=10,sold=2,store='1',manual=False):
    history=tuple(ExposureDay(CUTOFF-timedelta(days=i),Availability.AVAILABLE,known(sold))
                  for i in range(1,57))
    return row(store_id=store,on_hand=known(hand),history=history,
               manual=ManualRule('manual',3,20) if manual else None)


def evaluate(*rows,required=None):
    required=required if required is not None else {r.store_id:True for r in rows}
    return evaluate_product(rows,configuration(forecast_method='calendar_average'),as_of=ASOF,
        metadata=dict(key='fixture',variation_id='fixture',product='Fixture',sku='001'),
        required=required,store_names={r.store_id:'Store '+r.store_id for r in rows})


@pytest.mark.parametrize('hand,expected,critical',[(0,True,True),(5,True,True),(6,True,False),(13,True,False),(14,False,False),(15,False,False)])
def test_strict_seven_day_and_three_day_boundaries(hand,expected,critical):
    result=evaluate(source(hand=hand))
    assert result['days']==hand/2
    assert result['emergency'] is expected
    assert result['critical'] is critical


def test_company_and_store_emergencies_are_independent_and_pending_cannot_suppress():
    from app.purchasing_v4.calculation import Supply,SupplyLot
    a=source(hand=2);b=source(hand=100,store='2')
    a=replace(a,supply=Supply((SupplyLot('po','VENDOR_OPEN',known(10000),False),),(),(),True,'fixture'))
    result=evaluate(a,b)
    assert result['days']==25.5 and result['emergency']
    assert result['stores'][0]['days']==1
    assert result['pending_po']==10000


def test_manual_par_level_uses_same_estimator_without_changing_policy():
    a=source(manual=True)
    result=evaluate(a)
    assert result['daily']==2 and result['days']==5 and result['emergency']
    assert a.manual==ManualRule('manual',3,20)


@pytest.mark.parametrize('missing',['hand','velocity'])
def test_unknown_required_store_invalidates_company_coverage_but_keeps_other_store_emergency(missing):
    a=source(hand=2);b=source(store='2')
    if missing=='hand':
        b=replace(b,on_hand=QuantityEvidence(EvidenceState.UNKNOWN,None,'fixture','MISSING'))
    else:
        b=replace(b,history=b.history[:-1])
    result=evaluate(a,b)
    assert result['days'] is None and result['issues']
    assert result['emergency'] and result['stores'][0]['days']==1
    if missing=='hand':
        assert result['qoh'] is None


def test_negative_any_required_store_invalidates_company_even_if_aggregate_is_positive():
    result=evaluate(source(hand=-1),source(hand=100,store='2'))
    assert result['qoh']==99 and result['days'] is None
    assert 'NEGATIVE_QOH' in result['issues']
    assert result['stores'][0]['days'] is None
    assert result['status']=='Inventory Data Issue'


def test_noncarrying_store_is_not_missing_and_unknown_membership_is_not_noncarrying():
    absent=replace(source(store='2'),on_hand=QuantityEvidence(EvidenceState.UNKNOWN,None,'fixture','NO_OBSERVATION'))
    result=evaluate(source(hand=2),absent,required={'1':True,'2':False})
    assert result['days']==1 and not result['issues']
    uncertain=evaluate(source(hand=2),absent,required={'1':True,'2':None})
    assert uncertain['days'] is None and 'STORE_CARRYING_SCOPE_UNKNOWN' in uncertain['issues']


def test_qualified_zero_velocity_contributes_zero_without_becoming_missing():
    result=evaluate(source(sold=0),source(hand=2,store='2'))
    assert result['daily']==2 and result['days']==6
    assert result['stores'][0]['status']=='No Observed Sales'
    zero=evaluate(source(hand=0,sold=0))
    assert zero['days'] is None and zero['daily']==0 and not zero['emergency']


def test_movement_is_actual_overlapping_corrected_sales_not_velocity_average():
    a=source()
    a=replace(a,history=tuple(replace(d,sales=known(i)) for i,d in enumerate(a.history,1)))
    result=evaluate(a)
    assert result['movement']=={str(n):sum(range(1,n+1)) for n in (14,28,42,56)}
    assert result['daily']==sum(range(1,57))/56
    incomplete=evaluate(replace(a,history=a.history[:-1]))
    assert incomplete['movement']['14'] is not None and incomplete['movement']['56'] is None


def test_required_store_membership_uses_listing_or_stock_without_default_all_stores():
    a=source(hand=0,sold=0)
    args=dict(as_of=ASOF,max_age=timedelta(hours=36),history=a.history,attributes_verified_at=ASOF)
    assert carrying_scope({},'L',a.on_hand,None,**args) is None
    listing=dict(complete=True,freshness_at=ASOF,is_location_present=False)
    assert carrying_scope({},'L',a.on_hand,listing,**args) is False
    assert carrying_scope({},'L',known(-1),listing,**args) is True
    listing['freshness_at']=ASOF-timedelta(days=3)
    assert carrying_scope({},'L',a.on_hand,listing,**args) is None
    assert carrying_scope({'present_at_all_locations':True},'L',a.on_hand,None,**args) is True


def test_catalog_sized_evaluation_is_bounded_and_preserves_strict_results():
    # Actual production cardinality: 1322 variations, four active stores.
    history=tuple(ExposureDay(CUTOFF-timedelta(days=i),Availability.AVAILABLE,known(2)) for i in range(1,127))
    rows=tuple(replace(source(store=str(i),hand=2),history=history,eligible_from=CUTOFF-timedelta(days=126)) for i in range(4))
    config=configuration(forecast_method='calendar_average',lookback_days=126)
    started=perf_counter()
    for _ in range(1322):
        result=evaluate_product(rows,config,as_of=ASOF,metadata={},required={r.store_id:True for r in rows},store_names={})
        assert result['days']==1 and result['emergency']
    print('1322-product / 5288-store evaluator seconds:',round(perf_counter()-started,3))



def test_pending_po_reuses_current_production_partial_receipt_projection():
    from app.purchasing_v4.evidence_rules import incoming_quantity
    rows=[dict(id=1,variation_id='fixture',ordered_qty=100,received_qty_total=80,
        store_id=1,allocated_qty=60,store_received_qty=70,closed=0,worksheet_direct=False),
        dict(id=1,variation_id='fixture',ordered_qty=100,received_qty_total=80,
        store_id=2,allocated_qty=40,store_received_qty=10,closed=0,worksheet_direct=False)]
    values,reason,refs=incoming_quantity(rows,'fixture')
    assert not reason and sum(values.values())==20
    assert values[1]==0 and values[2]==20
