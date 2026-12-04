"""Fixed snapshot acceptance through existing PostgreSQL funding and Monday writers."""
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import copy
import pytest
from sqlalchemy import select, func, text
from sqlalchemy.orm import Session
from test_purchasing_monday_payments import monday_db, engine, receiving_db, database_template, rec, actuals, save, NOW
from app.models import (PurchasingOwnerDecision, ConsignmentSaleFact, FundingReport,
    FundingReportFactLink, FundingPayment, VendorSkuConfig, VendorVariationCost,
    PurchaseOrder, PurchaseOrderLine, OrderPayment, ConsignmentReplenishment,
    ConsignmentReturnFact, PurchasingPaymentBatch)
from app.services import juice_head_runout_service as snapshot
from app.services import purchasing_sales_finance_service as sales
from app.services import purchasing_payments_service as payments
from app.services import v2_funding_reports_service as funding
from app.services.v2_order_payments_service import initialize_new_order_if_configured as initialize_financing
from app.services.purchasing_evidence_service import BUSINESS_TIMEZONE, record_run

START=datetime(2026,10,11,tzinfo=BUSINESS_TIMEZONE).astimezone(timezone.utc)
CUTOFF=datetime(2026,10,18,tzinfo=BUSINESS_TIMEZONE).astimezone(timezone.utc)


@pytest.fixture
def configured(monday_db,request):
    with Session(monday_db) as db:
        items={}
        for old,vid,opening,qty,cost in [('BIG','X',25,10,5),('STREAM','Y',13,5,6),('ORDINARY','Z',3,4,4)]:
            f=db.scalar(select(ConsignmentSaleFact).where(ConsignmentSaleFact.square_variation_id==old))
            f.square_variation_id=vid;f.sku_snapshot=vid;f.product_name_snapshot='Juice Head '+vid
            f.quantity_sold=qty;f.unit_cost_snapshot=cost;f.extended_cogs_snapshot=qty*cost
            items[vid]=dict(product='Juice Head '+vid,sku=vid,opening_quantity=str(opening),
                remaining_quantity=str(opening),big_cost=str(cost),snapshot_at=START.isoformat())
            db.add(VendorVariationCost(vendor_id=3,square_variation_id=vid,unit_cost=3,
                effective_start_at=START,source='OWNER',created_by_principal_id=1))
        value=dict(id='snapshot-test',version=1,state='ACTIVE',snapshot_at=START.isoformat(),
            activated_at=START.isoformat(),last_cutoff=START.isoformat(),big_vendor_id=1,
            streamline_vendor_id=3,approved_by=1,card_account_id=10,
            locations=['L1','L2','L3','L4'],items=items,historical={},runs=[],cost_adjustments=[])
        if getattr(request,'param',None):value['items']['X']['big_cost']=request.param
        value['state']='PENDING'
        value=snapshot.write(db,value,actor_id=1,version=0,action='PREPARED',reason='Synthetic company snapshot fixture')
        value['state']='APPROVED'
        value=snapshot.write(db,value,actor_id=1,version=value['version'],action='APPROVED',reason='Synthetic owner approval')
        value['state']='ACTIVE'
        snapshot.write(db,value,actor_id=1,version=value['version'],action='SWITCHED',reason='Synthetic supplier switch')
        record_run(db,source='SALES',status='COMPLETE',started_at=NOW-timedelta(minutes=1),completed_at=NOW,
            scope=dict(start_at=START.isoformat(),end_at=(NOW+timedelta(seconds=1)).isoformat(),
                location_ids=['L1','L2','L3','L4']),evidence=dict(source_filter='CLOSED_AT',source_complete=True,coverage_contract=2))
        db.commit()
    return monday_db


def preview(db,cutoff=CUTOFF):
    return snapshot.preview(db,cutoff=cutoff)


def accept(db,p,key='accept-one'):
    return snapshot.accept(db,actor_id=1,version=p['version'],cutoff=p['cutoff'],
        preview_token=p['token'],request_key=key,reason='Owner reviewed exact snapshot allocation')


def add_sale(db,vid,qty,stamp):
    f=ConsignmentSaleFact(square_order_id=uuid4().hex,square_line_item_uid='line',
        square_variation_id=vid,square_location_id='L1',store_id=1,
        business_date=stamp.astimezone(BUSINESS_TIMEZONE).date(),transacted_at=stamp,
        quantity_sold=qty,gross_sales_amount=10,discount_amount=0,tax_amount=0,net_sales_amount=10,
        currency='USD',product_name_snapshot='Juice Head '+vid,sku_snapshot=vid,
        attribution_status='NON_CONSIGNMENT',attribution_source='SQUARE',source_synchronized_at=NOW)
    db.add(f);db.flush();return f


def test_required_xyz_acceptance_and_no_duplicate_or_fake_payment(configured):
    with Session(configured) as db:
        p=preview(db)
        assert p['errors']==[]
        assert p['totals']=={'BIG':'92.00','CREDIT_CARD_POOL':'3.00'}
        assert p['remaining']=={'X':'15.000','Y':'8.000','Z':'0'}
        assert sum(Decimal(r['quantity']) for r in p['rows'] if r['category']=='BIG')==18
        assert sum(Decimal(r['quantity']) for r in p['rows'] if r['category']=='CREDIT_CARD_POOL')==1
        assert snapshot.configuration(db)['items']['X']['remaining_quantity']=='25'
        assert db.scalar(select(func.count()).select_from(FundingReport))==0
        monday=rec(db)
        assert actuals(monday)==dict(big='92.00',streamline='0.00',card1='1.00',card2='2.00')
        assert not [r for r in monday['facts'] if r['category']=='streamline']
        c=accept(db,p);db.commit()
        assert {k:Decimal(i['remaining_quantity']) for k,i in c['items'].items()}==dict(X=15,Y=8,Z=0)
        assert db.scalar(select(func.count()).select_from(FundingPayment))==0
        reports=list(db.scalars(select(FundingReport)))
        assert len(reports)==2
        big=next(r for r in reports if r.vendor_id==1)
        assert funding.report_position(db,report_id=big.id)['remaining_amount']==92
        assert sum(db.scalars(select(FundingReportFactLink.allocated_quantity)))==19
        assert snapshot.configuration(db)['items']['X']['big_cost']=='5'
        assert accept(db,p).get('version')==c['version'] # lost acknowledgement retry
        db.commit()
        nextp=preview(db)
        assert nextp['rows']==[] and nextp['eligible_units']=='0'
        assert len(list(db.scalars(select(FundingReport))))==2
        assert snapshot.status(db)['unpaid_big_obligation']=='92.00'


def test_interval_cutoffs_are_contiguous_and_not_weekly(configured):
    with Session(configured) as db:
        first=preview(db,datetime(2026,10,13,tzinfo=timezone.utc));c=accept(db,first);db.commit()
        f=add_sale(db,'X',3,datetime(2026,10,14,tzinfo=timezone.utc));db.commit()
        second=preview(db,datetime(2026,10,15,13,20,tzinfo=timezone.utc))
        assert second['start']==first['cutoff']
        assert [r['fact_id'] for r in second['rows']]==[f.id]
        assert second['totals']['BIG']=='15.00'
        c=accept(db,second,'accept-two');db.commit()
        assert Decimal(c['items']['X']['remaining_quantity'])==12
        with pytest.raises(snapshot.RunoutError,match='Cutoff'):preview(db,datetime(2026,10,14,tzinfo=timezone.utc))


@pytest.mark.parametrize('configured',['5.25'],indirect=True)
def test_cost_is_independent_of_mutable_catalog_and_future_streamline_cost(configured):
    with Session(configured) as db:
        db.add(VendorSkuConfig(vendor_id=3,sku='X-NEW',square_variation_id='X',unit_cost=Decimal('3.80'),active=True,is_default_vendor=True))
        db.commit()
        p=preview(db)
        assert sum(Decimal(r['cogs']) for r in p['rows'] if r['variation_id']=='X')==Decimal('52.50')
        c=accept(db,p);db.commit()
        assert Decimal(c['items']['X']['remaining_quantity'])==15
        assert Decimal(c['items']['X']['big_cost'])*15==Decimal('78.75')
        assert snapshot.status(db)['unpaid_big_obligation']=='94.50'


def test_approved_cost_adjustment_is_audited_and_does_not_rewrite_accepted_runs(configured):
    from app.models import AuditLog
    with Session(configured) as db:
        p=preview(db);accept(db,p);db.commit()
        before=[copy.deepcopy(r.finalized_snapshot) for r in db.scalars(select(FundingReport))]
        c=snapshot.configuration(db)
        c=snapshot.adjust_cost(db,actor_id=1,version=c['version'],variation_id='X',unit_cost='5.25',reason='Owner approved agreed cost correction')
        db.commit()
        assert c['items']['X']['big_cost']=='5'
        assert len(c['cost_adjustments'])==1
        assert before==[r.finalized_snapshot for r in db.scalars(select(FundingReport))]
        assert db.scalar(select(AuditLog.id).where(AuditLog.action=='JUICE_RUNOUT_COST_ADJUSTMENT'))


def test_payment_save_requires_acceptance_then_pays_existing_obligation_only(configured):
    with Session(configured) as db:
        r=rec(db)
        with pytest.raises(payments.Conflict,match='Accept'):save(db,r,key='before-accept')
        db.rollback()
        p=preview(db);accept(db,p);db.commit()
        r=rec(db);batch=save(db,r,key='actual-payments');db.commit()
        big_reports=[r for r in db.scalars(select(FundingReport)) if r.vendor_id==1]
        assert sum(r.calculated_cogs for r in big_reports)==92
        assert snapshot.status(db)['unpaid_big_obligation']=='0.00'
        assert db.scalar(select(func.count()).select_from(FundingPayment))==3
        assert save(db,r,key='actual-payments').id==batch.id


def test_zero_sales_acceptance_creates_no_obligation(configured):
    with Session(configured) as db:
        p=preview(db);accept(db,p);db.commit()
        count=db.scalar(select(func.count()).select_from(FundingReport))
        p=preview(db,NOW)
        assert p['rows']==[]
        c=accept(db,p,'empty-run');db.commit()
        assert c['last_cutoff']==NOW.isoformat()
        assert db.scalar(select(func.count()).select_from(FundingReport))==count
        assert db.scalar(select(func.count()).select_from(FundingPayment))==0


def test_completion_is_automatic_and_future_card_sales_need_no_runout_acceptance(configured):
    with Session(configured) as db:
        add_sale(db,'X',15,datetime(2026,10,16,tzinfo=timezone.utc))
        add_sale(db,'Y',8,datetime(2026,10,16,tzinfo=timezone.utc));db.commit()
        c=accept(db,preview(db));db.commit()
        assert c['state']=='COMPLETE'
        assert snapshot.status(db)['unpaid_big_obligation']=='215.00'
        f=add_sale(db,'X',2,datetime(2026,10,18,15,tzinfo=timezone.utc));db.commit()
        assert preview(db,NOW)['rows']==[]
        basis=sales.calculate(db,start_date=date(2026,10,18),end_date=date(2026,10,18))
        row=next(r for r in basis['rows'] if r['fact_id']==f.id)
        assert row['category']=='CREDIT_CARD_POOL' and Decimal(row['cogs'])==6 and not row.get('snapshot_id')
        assert snapshot.status(db)['unpaid_big_obligation']=='215.00'


@pytest.mark.parametrize('kind',['late','edit'])
def test_unusual_source_changes_are_flagged_for_manual_review(configured,kind):
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        if kind=='late':add_sale(db,'X',1,datetime(2026,10,15,tzinfo=timezone.utc))
        else:
            f=db.scalar(select(ConsignmentSaleFact).where(ConsignmentSaleFact.square_variation_id=='X'))
            f.quantity_sold=11
        db.commit()
        p=preview(db,NOW)
        assert any('manual review' in e for e in p['errors'])
        with pytest.raises(snapshot.RunoutError,match='manual review'):accept(db,p,'changed')
        assert Decimal(snapshot.configuration(db)['items']['X']['remaining_quantity'])==15


def test_stale_preview_or_request_collision_cannot_double_accept(configured):
    with Session(configured) as db:
        p=preview(db);accept(db,p);db.commit()
        with pytest.raises(snapshot.RunoutError,match='different run'):
            accept(db,preview(db,NOW),'accept-one')
        db.rollback()
        with pytest.raises(snapshot.RunoutError,match='changed'):accept(db,p,'another-key')


def test_concurrent_acceptance_creates_one_big_obligation(configured):
    with Session(configured) as db:p=preview(db)
    def worker(key):
        with Session(configured) as db:
            try:accept(db,p,key);db.commit();return True
            except snapshot.RunoutError:db.rollback();return False
    with ThreadPoolExecutor(max_workers=2) as pool:result=list(pool.map(worker,['a','b']))
    assert sum(result)==1
    with Session(configured) as db:
        assert db.scalar(select(func.count()).select_from(FundingReport))==2
        assert Decimal(snapshot.configuration(db)['items']['X']['remaining_quantity'])==15


def test_accepted_reports_cannot_be_voided_deleted_or_claimed_twice(configured):
    from app.services import purchasing_sales_reports_service as reports
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        r=db.scalar(select(FundingReport).where(FundingReport.vendor_id==1))
        with pytest.raises(snapshot.RunoutError,match='immutable'):funding.void_report(db,report_id=r.id,actor_id=1,reason='No')
        with pytest.raises(snapshot.RunoutError,match='immutable'):funding.delete_report(db,account_id=r.account_id,report_id=r.id,expected_token='x',actor_id=1)
        basis=sales.calculate(db,start_date=date(2026,10,11),end_date=date(2026,10,17))
        for category in ('BIG','CREDIT_CARD_POOL'):
            with pytest.raises(snapshot.RunoutError,match='second report'):
                reports.assert_sources_unclaimed(db,data=dict(rows=[r for r in basis['rows'] if r['category']==category]))


def test_company_filters_do_not_create_store_local_balances(configured):
    with Session(configured) as db:
        f=add_sale(db,'Z',2,datetime(2026,10,15,tzinfo=timezone.utc));f.store_id=4;f.square_location_id='L4';db.commit()
        basis=sales.calculate(db,start_date=date(2026,10,11),end_date=date(2026,10,17),store_ids=[4])
        assert [(r['category'],r['quantity']) for r in basis['rows'] if r['fact_id']==f.id]==[('CREDIT_CARD_POOL','2.000')]


def test_future_streamline_financing_is_card_and_no_big_replenishment_offset(configured,monkeypatch):
    from app.models import VendorPaymentClassification
    from app.services import v2_order_payments_service as finance
    with Session(configured) as db:
        po=PurchaseOrder(vendor_id=3,status='IN_TRANSIT',created_at=NOW,ordered_at=NOW,
            created_by_principal_id=1,submitted_by_principal_id=1)
        db.add(po);db.flush()
        db.add(PurchaseOrderLine(purchase_order_id=po.id,variation_id='X',sku='X',
            item_name='Juice Head X',variation_name='Default',ordered_qty=3,unit_cost=3,in_transit_qty=3))
        db.flush()
        classification=VendorPaymentClassification(vendor_id=3,payment_method_id=1,
            payment_category='CONSIGNMENT',is_consignment=True,effective_date=START.date(),
            payment_method_label_snapshot='old',is_current=False,created_by_principal_id=1)
        payment=finance.initialize_order_payment(db,order=po,classification=classification,
            actor_id=1,event_note='New Streamline purchase')
        db.flush()
        assert payment.vendor_id==3 and payment.payment_category_snapshot=='CREDIT_CARD'
        assert payment.financial_treatment=='INVOICE'
        assert db.scalar(select(func.count()).select_from(ConsignmentReplenishment))==0
        with pytest.raises(snapshot.RunoutError,match='credit-card'):snapshot.assert_order_finance(db,po,1,db.get(__import__('app.models',fromlist=['PaymentMethod']).PaymentMethod,1))
        with pytest.raises(snapshot.RunoutError,match='Streamline exclusively'):snapshot.assert_supplier(db,['X'],1)


def test_missing_cost_and_unknown_source_coverage_block_acceptance(configured):
    with Session(configured) as db:
        db.execute(text("DELETE FROM vendor_variation_costs WHERE square_variation_id='Z'"));db.commit()
        p=preview(db)
        assert any('accounting cost' in e for e in p['errors'])
        with pytest.raises(snapshot.RunoutError):accept(db,p)


def test_return_is_disclosed_without_automatically_restoring_big_units(configured):
    with Session(configured) as db:
        p=preview(db);accept(db,p);db.commit()
        f=db.scalar(select(ConsignmentSaleFact).where(ConsignmentSaleFact.square_variation_id=='X'))
        db.add(ConsignmentReturnFact(square_return_order_id='refund',square_return_uid='refund',
            square_return_line_uid='line',square_variation_id='X',square_location_id='L1',store_id=1,
            returned_at=datetime(2026,10,16,tzinfo=timezone.utc),business_date=date(2026,10,16),
            quantity_returned=1,currency='USD',refund_amount=10,product_name_snapshot='Juice Head X',
            sku_snapshot='X',original_sale_fact_id=f.id,attribution_status='ATTRIBUTED',
            source_synchronized_at=NOW,unit_cost_snapshot=5,extended_cogs_reversal=5))
        db.commit()
        basis=sales.calculate(db,start_date=date(2026,10,11),end_date=date(2026,10,17),include_returns=True)
        assert any('manual review' in e.get('reason','') for e in basis['excluded'])
        assert Decimal(snapshot.configuration(db)['items']['X']['remaining_quantity'])==15


def test_http_monday_acceptance_is_owner_csrf_and_not_a_payment(configured):
    from test_purchasing_ui import app_client
    from app.routers import management
    from app.auth import Principal as Actor,Role
    with Session(configured) as db:
        client,app=app_client(db);client.headers['x-forwarded-for']='127.0.0.1'
        url='/management/purchasing/payments/juice-snapshot'
        page=client.get('/management/purchasing/payments?monday=2026-10-19')
        assert page.status_code==200 and 'Accept allocation' in page.text
        state=client.get(url+'?cutoff='+CUTOFF.isoformat().replace('+','%2B')).json()
        p=state['preview']
        payload=dict(version=p['version'],cutoff=p['cutoff'],preview_token=p['token'],
            request_key='http-accept',reason='Owner accepted exact XYZ allocation')
        assert client.post(url+'/accept',json=payload).status_code==403
        r=client.post(url+'/accept',json=payload,headers={'X-CSRF-Token':'test'})
        assert r.status_code==200,r.text
        assert client.post(url+'/accept',json=payload,headers={'X-CSRF-Token':'test'}).json()['version']==r.json()['version']
        assert db.scalar(select(func.count()).select_from(FundingPayment))==0
        from app.routers import v2_funding_reports
        app.include_router(v2_funding_reports.router)
        app.dependency_overrides[v2_funding_reports.feature_access]=lambda:Actor(1,'owner',Role.ADMIN,None,True)
        app.dependency_overrides[v2_funding_reports.owner_access]=lambda:Actor(1,'owner',Role.ADMIN,None,True)
        for report in db.scalars(select(FundingReport)):
            detail=client.get(f'/v2/funding-accounts/{report.account_id}/reports/{report.id}')
            assert detail.status_code==200,detail.text
            assert 'Accepted Juice Head snapshot allocation' in detail.text
            assert 'Void this report' not in detail.text
        app.dependency_overrides[management.ordering_access]=lambda:Actor(2,'other',Role.ADMIN,None,True)
        assert client.get(url).status_code==403


def test_cumulative_cents_value_big_units_at_snapshot_cost(configured):
    with Session(configured) as db:
        f=db.scalar(select(ConsignmentSaleFact).where(ConsignmentSaleFact.square_variation_id=='X'))
        f.quantity_sold=1
        add_sale(db,'X',1,datetime(2026,10,14,tzinfo=timezone.utc))
        add_sale(db,'X',1,datetime(2026,10,15,tzinfo=timezone.utc))
        config=snapshot.configuration(db)
        snapshot.adjust_cost(db,actor_id=1,version=config['version'],variation_id='X',unit_cost='5.2550',reason='Owner approves explicit future cost');db.commit()
        p=preview(db)
        assert sum(Decimal(r['cogs']) for r in p['rows'] if r['variation_id']=='X')==Decimal('15.77')


def test_all_streamline_products_share_card_financing(configured):
    from app.models import VendorPaymentClassification
    with Session(configured) as db:
        po=PurchaseOrder(vendor_id=3,status='IN_TRANSIT',created_at=NOW,created_by_principal_id=1)
        db.add(po);db.flush()
        db.add(PurchaseOrderLine(purchase_order_id=po.id,variation_id='NOT-JUICE',
            item_name='Other product',variation_name='Default',ordered_qty=1,unit_cost=5))
        db.flush()
        c=VendorPaymentClassification(vendor_id=3,payment_method_id=1,payment_category='CONSIGNMENT',
            payment_method_label_snapshot='Old consignment',is_consignment=True,effective_date=START.date(),
            is_current=False,created_by_principal_id=1)
        result=snapshot.card_classification(db,po,c)
        assert result.payment_category=='CREDIT_CARD' and not result.is_consignment
        snapshot.assert_supplier(db,['X','NOT-JUICE'],3)


def test_payment_correction_preserves_accepted_quantities_and_original_costs(configured):
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        r=rec(db);batch=save(db,r,key='original-actual');db.commit()
        counts=db.scalar(select(func.count()).select_from(FundingReportFactLink))
        corrected=save(db,r,key='corrected-actual',corrects=batch.id,
            values=dict(big='80.00',streamline='0',card1='0',card2='0'));db.commit()
        assert corrected.supersedes_id==batch.id
        assert snapshot.status(db)['unpaid_big_obligation']=='12.00'
        assert db.scalar(select(func.count()).select_from(FundingReportFactLink))==counts
        assert Decimal(snapshot.configuration(db)['items']['X']['remaining_quantity'])==15


def test_payment_token_does_not_expire_only_because_preview_clock_advanced(configured,monkeypatch):
    from app.services import v2_order_payments_service as finance
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        r=rec(db)
        monkeypatch.setattr(finance,'utc_now',lambda:NOW+timedelta(microseconds=100))
        assert rec(db)['token']==r['token']


def test_old_draft_placed_after_switch_uses_approved_card_not_stale_big_default(configured,monkeypatch):
    from app.services import v2_order_payments_service as finance
    with Session(configured) as db:
        po=PurchaseOrder(vendor_id=3,status='IN_TRANSIT',created_at=START-timedelta(days=10),
            ordered_at=NOW,created_by_principal_id=1)
        db.add(po);db.flush()
        db.add(PurchaseOrderLine(purchase_order_id=po.id,variation_id='X',item_name='Juice Head X',
            variation_name='Default',ordered_qty=3,unit_cost=3,in_transit_qty=3));db.flush()
        assert snapshot.managed_order(db,po)['card_account_id']==10
        # Exercise the real initializer, not the purchase-preparation fixture guard.
        from types import SimpleNamespace
        monkeypatch.setattr('app.services.purchasing_session_service.purchasing_order_context',
            lambda db,order_id:SimpleNamespace(intended_account_id=11))
        payment=initialize_financing(db,order=po,actor_id=1)
        assert payment.vendor_id==3
        assert payment.payment_method_id==db.get(__import__('app.models',fromlist=['FundingAccount']).FundingAccount,10).payment_method_id
        assert payment.financial_treatment=='INVOICE'
        assert db.scalar(select(func.count()).select_from(ConsignmentReplenishment))==0
