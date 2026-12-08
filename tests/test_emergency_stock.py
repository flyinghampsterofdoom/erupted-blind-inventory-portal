"""Emergency-only operational coverage contracts; source quantities remain unchanged."""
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



def test_missing_stock_keeps_partial_coverage_and_available_demand():
    missing=replace(source(store='2'),on_hand=QuantityEvidence(EvidenceState.UNKNOWN,None,'fixture','MISSING'))
    result=evaluate(source(hand=2),missing)
    assert result['days']==1 and result['daily']==4
    assert result['coverage_daily']==2 and result['coverage_qoh']==2
    assert result['qoh']==2 and not result['qoh_complete']
    assert result['stores'][1]['effective_qoh'] is None
    assert result['stores'][1]['action']=='Count or verify stock at this store'
    assert 'PARTIAL_COMPANY_COVERAGE' in result['issues']


def test_negative_stock_is_clamped_per_store_without_mutating_recorded_quantity():
    negative=source(hand=-1)
    result=evaluate(negative,source(hand=100,store='2'))
    assert result['qoh']==99 and result['effective_qoh']==100 and result['days']==25
    assert 'NEGATIVE_QOH' in result['issues']
    assert result['stores'][0]['qoh']==-1
    assert result['stores'][0]['effective_qoh']==0 and result['stores'][0]['days']==0
    assert result['stores'][0]['status']=='Out of stock'
    assert result['emergency'] and result['critical']
    assert negative.on_hand.value==-1


def test_noncarrying_and_unknown_carrying_are_distinct():
    absent=replace(source(store='2'),on_hand=QuantityEvidence(EvidenceState.UNKNOWN,None,'fixture','NO_OBSERVATION'))
    result=evaluate(source(hand=2),absent,required={'1':True,'2':False})
    assert result['days']==1 and not result['issues']
    uncertain=evaluate(source(hand=2),absent,required={'1':True,'2':None})
    assert uncertain['days']==1 and 'STORE_CARRYING_SCOPE_UNKNOWN' in uncertain['issues']
    unknown=evaluate(source(hand=0),required={'1':None})
    assert not unknown['emergency'] and unknown['days'] is None
    assert unknown['action']=='Confirm store listings'


def test_recorded_zero_sales_are_not_replaced_by_estimates():
    result=evaluate(source(sold=0,manual=True),source(hand=2,store='2'))
    assert result['daily']==2 and result['days']==6
    assert result['stores'][0]['daily']==0
    assert result['stores'][0]['velocity_basis']['method']=='calendar_sales'
    zero=evaluate(source(hand=0,sold=0))
    assert zero['days']==0 and zero['daily']==0 and zero['emergency']
    assert evaluate(source(hand=10,sold=0))['status']=='No Observed Sales'


def test_sales_do_not_require_proven_stock_history():
    a=source()
    a=replace(a,history=tuple(replace(d,availability=Availability.UNKNOWN) for d in a.history))
    result=evaluate(a)
    assert result['daily']==2 and result['days']==5
    assert result['velocity_basis']['confidence']=='observed'


def test_missing_sales_days_use_known_days_denominator():
    a=source()
    result=evaluate(replace(a,history=a.history[:5]))
    assert result['daily']==2 and result['days']==5
    basis=result['stores'][0]['velocity_basis']
    assert basis['sample_days']==5 and basis['missing_days']==51
    assert basis['method']=='limited_sales'
    assert 'LIMITED_SALES_HISTORY' in result['issues']


def test_no_sales_history_uses_explicit_par_then_level_estimate():
    a=replace(source(manual=True),history=())
    result=evaluate(a)
    assert result['daily']==3/28
    assert result['stores'][0]['velocity_basis']['method']=='manual_par'
    assert result['velocity_basis']['confidence']=='estimated'
    level=evaluate(replace(a,manual=ManualRule('manual',0,20)))
    assert level['daily']==20/56
    assert level['stores'][0]['velocity_basis']['method']=='manual_level'
    assert a.manual==ManualRule('manual',3,20)


def test_peer_estimate_uses_median_positive_observed_same_variation_rates():
    a=replace(source(),history=())
    result=evaluate(a,source(sold=4,store='2'),source(sold=8,store='3'))
    store=result['stores'][0]
    assert store['daily']==6 and store['days']==10/6
    assert store['velocity_basis']['method']=='peer_stores'
    assert store['velocity_basis']['peer_store_ids']==['2','3']
    assert 'PEER_STORE_VELOCITY_ESTIMATE' in store['issues']


def test_inferred_peers_are_never_recursively_used():
    a=replace(source(),history=())
    b=replace(source(store='2',manual=True),history=())
    result=evaluate(a,b)
    assert result['stores'][0]['daily'] is None
    assert result['stores'][0]['action']=='Review PAR/LEVEL to establish a demand baseline'
    assert result['stores'][1]['daily']==3/28


def test_stock_only_still_returns_an_action_and_recognizes_stockout():
    a=replace(source(),history=())
    result=evaluate(a)
    assert result['daily'] is None and result['days'] is None
    assert result['status']=='Set demand baseline'
    empty=evaluate(replace(a,on_hand=known(0)))
    assert empty['days']==0 and empty['emergency']
    assert empty['stores'][0]['action']=='Review replenishment: out of stock'


def test_supplier_warnings_do_not_block_coverage():
    result=evaluate(replace(source(),identity_issues=('UNRESOLVED_OWNER_DEFAULT_SUPPLIER',)))
    assert result['days']==5 and result['emergency']
    assert 'UNRESOLVED_OWNER_DEFAULT_SUPPLIER' in result['issues']


def test_mixed_variations_and_duplicate_stores_are_rejected():
    with pytest.raises(ValueError):
        evaluate(source(),source())
    with pytest.raises(ValueError):
        evaluate(source(),replace(source(store='2'),variation_id=str(uuid4())))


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


def test_future_sales_observations_do_not_enter_the_rate():
    a=source()
    future=replace(a.history[0],sales=replace(known(200),observed_at=ASOF+timedelta(days=1)))
    result=evaluate(replace(a,history=(future,)+a.history[1:]))
    assert result['daily']==2
    assert result['stores'][0]['velocity_basis']['sample_days']==55
    assert result['stores'][0]['velocity_basis']['method']=='limited_sales'


def test_short_listing_history_is_marked_limited_even_when_complete():
    a=replace(source(),eligible_from=CUTOFF-timedelta(days=5))
    result=evaluate(a)
    assert result['daily']==2
    assert result['stores'][0]['velocity_basis']['sample_days']==5
    assert result['velocity_basis']['confidence']=='limited'

def test_confirmed_noncarrying_stores_require_no_missing_evidence_action():
    result=evaluate(source(hand=0,sold=0),required={'1':False})
    assert result['status']=='Not carried' and result['action']=='No monitoring needed'
    assert not result['issues'] and not result['emergency']


def test_unresolved_category_scope_remains_a_warning_without_blocking_sales():
    result=evaluate(replace(source(),policy_issues=('UNRESOLVED_CATEGORY_OVERRIDE_SCOPE',)))
    assert result['days']==5 and result['emergency']
    assert 'UNRESOLVED_CATEGORY_OVERRIDE_SCOPE' in result['issues']
