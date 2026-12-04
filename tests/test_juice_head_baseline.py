"""Snapshot capture, immutable costs, normal V4 supplier switch and owner boundary."""
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
import copy
import pytest
from sqlalchemy import text,select
from sqlalchemy.orm import Session
from test_purchasing_v4_controls import ready,engine,template,execute,change,profile,offer
from app.config import settings
from app.models import (OrderingCatalogIdentity,ConsignmentSaleFact,VendorSkuConfig,
    PurchasingPaymentBatch,PaymentMethod,FundingAccount,FundingReport)
from app.services import juice_head_runout_service as snapshot
from app.services import v2_order_payments_service as financing
from app.services import purchasing_sales_finance_service as sales
from app.purchasing_v4 import controls

STAMP=datetime(2026,10,27,12,tzinfo=timezone.utc)


@pytest.fixture
def baseline(ready,monkeypatch):
    e,vid,big=ready
    monkeypatch.setattr(settings,'purchasing_owner_principal_id',1)
    monkeypatch.setattr(settings,'purchasing_v3_phase1_enabled',True)
    monkeypatch.setattr(settings,'purchasing_v3_phase2_enabled',True)
    monkeypatch.setattr(settings,'purchasing_big_square_vendor_id','FIXTURE_SUPPLIER1')
    monkeypatch.setattr(settings,'purchasing_streamline_square_vendor_id','FIXTURE_SUPPLIER2')
    monkeypatch.setattr(financing,'utc_now',lambda:STAMP)
    with e.begin() as c:
        c.execute(text("SELECT setval(pg_get_serial_sequence('vendor_sku_configs','id'),(SELECT max(id) FROM vendor_sku_configs))"))
        c.execute(text("UPDATE ordering_catalog_identity SET item_name='Juice Head Salt Cool Mint' WHERE square_variation_id='FIXTURE_V1'"))
        c.execute(text("INSERT INTO stores(id,name,square_location_id,active) VALUES(3,'SR503','L3',true),(4,'Longview','L4',true)"))
        sid=c.scalar(text('SELECT supplier_id::text FROM purchasing_v4.supplier_reference WHERE legacy_vendor_id=2'))
    value=offer(vid,sid,pack=1,cost='7.00')
    execute(e,[change('SUPPLIER',sid,dict(profile('Streamline'),supplier_id=sid)),change('OFFER',vid+':'+sid,value)])
    with Session(e) as db:
        for mid in (30,31):
            db.add(PaymentMethod(id=mid,display_name='Approved card '+str(mid),category='CREDIT_CARD',
                is_active=True,created_by_principal_id=1,updated_by_principal_id=1))
        db.flush()
        for aid,vendor in ((11,1),(12,2)):
            db.add(FundingAccount(id=aid,account_type='CONSIGNMENT',vendor_id=vendor,
                display_name='Vendor '+str(vendor),created_by_principal_id=1,updated_by_principal_id=1))
        for aid in (30,31):
            db.add(FundingAccount(id=aid,account_type='CREDIT_CARD',payment_method_id=aid,
                display_name='Approved card '+str(aid),created_by_principal_id=1,updated_by_principal_id=1))
        db.flush()
        monkeypatch.setattr(settings,'purchasing_monday_payments_enabled',True)
        monkeypatch.setattr(settings,'purchasing_card1_account_id',30)
        monkeypatch.setattr(settings,'purchasing_card2_account_id',31)
        from app.services.purchasing_evidence_service import record_run
        from app.services import purchasing_payments_service as payments
        record_run(db,source='SALES',status='COMPLETE',started_at=STAMP-timedelta(minutes=1),
            completed_at=STAMP,scope=dict(start_at=(STAMP-timedelta(days=30)).isoformat(),
            end_at=STAMP.isoformat(),location_ids=['FIXTURE_LOC1','FIXTURE_LOC2','L3','L4']),
            evidence=dict(source_filter='CLOSED_AT',source_complete=True,coverage_contract=2))
        rec=payments.recommendation(db,actor_id=1,monday='2026-10-26')
        batch=payments.save(db,actor_id=1,monday='2026-10-26',amounts={r:'0' for r in payments.ROLES},
            request_key='last-accepted',token=rec['token'])
        db.commit();batch_id=batch.id
    gateway=SimpleNamespace(fetch_current_inventory_counts=lambda **kw:SimpleNamespace(counts={
        (loc,'FIXTURE_V1'):SimpleNamespace(quantity=Decimal(3),calculated_at=STAMP)
        for loc in ('FIXTURE_LOC1','FIXTURE_LOC2','L3','L4')}),
        fetch_product_metadata=lambda ids:{'FIXTURE_V1':SimpleNamespace(vendor_ids=('FIXTURE_SUPPLIER2',))})
    items={'FIXTURE_V1':dict(streamline_cost='7',offer=dict(variation_id=vid,supplier_id=sid,payload=value))}
    return e,vid,sid,gateway,items,batch_id


def prepared(baseline):
    with Session(baseline[0]) as db:
        c=snapshot.prepare(db,actor_id=1,version=0,last_pre_switch_batch_id=baseline[5],gateway=baseline[3]);db.commit();return c


def approve(db,c):
    return snapshot.approve(db,actor_id=1,version=c['version'],baseline_token=c['baseline_token'],
        inventory_verified=True,reason='Owner verified company snapshot and saved Big cost')


def activate(db,c,baseline):
    return snapshot.activate(db,actor_id=1,version=c['version'],baseline_token=c['baseline_token'],
        items=baseline[4],card_account_id=30,reason='Owner approved supplier switch',gateway=baseline[3])


def test_capture_after_last_accepted_monday_preserves_actual_quantity_only(baseline):
    c=prepared(baseline)
    assert Decimal(c['items']['FIXTURE_V1']['opening_quantity'])==12
    assert Decimal(c['items']['FIXTURE_V1']['big_cost'])==10
    assert c['last_pre_switch_batch_id']==baseline[5]
    assert Decimal(c['items']['FIXTURE_V1']['remaining_quantity'])==12
    # Fixture includes 60 open Big units: never added to the fixed snapshot.
    with Session(baseline[0]) as db:
        assert db.scalar(text('SELECT count(*) FROM funding_reports'))==2
        with pytest.raises(snapshot.RunoutError,match='last pre-switch'):
            snapshot.prepare(db,actor_id=1,version=1,last_pre_switch_batch_id=999,gateway=baseline[3])


def test_unknown_inventory_or_flex_freeze_exclusion_blocks_capture(baseline):
    with Session(baseline[0]) as db:
        unknown=SimpleNamespace(fetch_current_inventory_counts=lambda **kw:SimpleNamespace(counts={}))
        with pytest.raises(snapshot.RunoutError,match='unknown'):
            snapshot.prepare(db,actor_id=1,version=0,last_pre_switch_batch_id=baseline[5],gateway=unknown)
        identity=db.get(OrderingCatalogIdentity,'FIXTURE_V1');identity.item_name='Juice Head Flex Freeze 50k'
        db.flush()
        assert not snapshot.eligible(identity)
        with pytest.raises(snapshot.RunoutError,match='No eligible'):
            snapshot.prepare(db,actor_id=1,version=0,last_pre_switch_batch_id=baseline[5],gateway=baseline[3])


def test_approval_is_immutable_and_switch_applies_current_streamline_prices(baseline):
    c=prepared(baseline)
    with Session(baseline[0]) as db:
        approved=approve(db,c)
        with pytest.raises(snapshot.RunoutError,match='immutable'):
            snapshot.prepare(db,actor_id=1,version=approved['version'],last_pre_switch_batch_id=baseline[5],gateway=baseline[3])
        active=activate(db,approved,baseline);db.commit()
        assert active['items']==c['items']
        assert active['state']=='ACTIVE'
        assert active['card_account_id']==30
        assignment=controls.live(controls.heads(db.connection(),{('ASSIGNMENT',baseline[1])})[('ASSIGNMENT',baseline[1])])
        assert assignment['supplier_id']==baseline[2]
        old=db.scalar(select(VendorSkuConfig).where(VendorSkuConfig.vendor_id==1))
        new=db.scalar(select(VendorSkuConfig).where(VendorSkuConfig.vendor_id==2))
        assert old.unit_cost==10 and not old.is_default_vendor
        assert new.unit_cost==7 and new.is_default_vendor
        assert db.scalar(text("SELECT is_consignment FROM vendor_variation_assignments WHERE square_variation_id='FIXTURE_V1' AND effective_end_at IS NULL")) is False
        assert db.scalar(text('SELECT count(*) FROM funding_reports'))==2


def test_square_supplier_must_be_verified_without_any_catalog_write(baseline):
    c=prepared(baseline)
    with Session(baseline[0]) as db:
        c=approve(db,c);db.commit()
        remote=SimpleNamespace(fetch_product_metadata=lambda ids:{'FIXTURE_V1':SimpleNamespace(vendor_ids=('FIXTURE_SUPPLIER1',))})
        with pytest.raises(snapshot.RunoutError,match='external Square'):
            snapshot.activate(db,actor_id=1,version=c['version'],baseline_token=c['baseline_token'],
                items=baseline[4],card_account_id=30,reason='Test',gateway=remote)
        db.rollback()
        assert snapshot.configuration(db)['state']=='APPROVED'


def test_approved_but_unpriced_streamline_offer_cannot_activate(baseline):
    c=prepared(baseline)
    with Session(baseline[0]) as db:c=approve(db,c);db.commit()
    current=baseline[4]['FIXTURE_V1']['offer']
    payload=dict(current['payload'],expected_unit_cost=None)
    execute(baseline[0],[change('OFFER',current['variation_id']+':'+current['supplier_id'],payload,1)])
    with Session(baseline[0]) as db:
        with pytest.raises(snapshot.RunoutError,match='approved Streamline'):activate(db,c,baseline)
        db.rollback()
        assert snapshot.configuration(db)['items']['FIXTURE_V1']['big_cost']=='10.0000'


def test_unfinalized_historical_cost_and_attribution_do_not_change_on_switch(baseline):
    c=prepared(baseline)
    with Session(baseline[0]) as db:
        before=sales.calculate(db,start_date=date(2026,10,26),end_date=date(2026,10,26))
        approved=approve(db,c);activate(db,approved,baseline);db.commit()
        db.execute(text("UPDATE vendor_sku_configs SET unit_cost=999 WHERE vendor_id=1"));db.commit()
        # Shared report projection for existing historical transactions is exact.
        after=sales.calculate(db,start_date=date(2026,10,26),end_date=date(2026,10,26))
        assert after['rows']==before['rows']
        assert after['totals']==before['totals']
        assert snapshot.configuration(db)['items']['FIXTURE_V1']['big_cost']=='10.0000'


def test_owner_screen_csrf_capability_and_approval_required(baseline):
    from fastapi import FastAPI,Request,HTTPException
    from fastapi.testclient import TestClient
    from app.security.csrf import install_csrf_cookie_middleware
    from app.purchasing_v4.juice_head_transition_app import register,PAGE
    def owner(request:Request):
        if request.headers.get('X-Test-Owner')!='1':raise HTTPException(403,'Owner required')
        return 1
    app=FastAPI();install_csrf_cookie_middleware(app);register(app,baseline[0],owner,configuration_enabled=True)
    with TestClient(app) as client:
        assert client.get(PAGE).status_code==403
        headers={'X-Test-Owner':'1'}
        assert client.get(PAGE,headers=headers).status_code==200
        assert client.post(PAGE+'/prepare',headers=headers,json=dict(version=0,last_pre_switch_batch_id=baseline[5])).status_code==403
        assert client.get(PAGE+'/data',headers=headers).json()['candidates']['FIXTURE_V1']['offer']
        assert client.post(PAGE+'/activate',headers={**headers,'X-CSRF-Token':client.cookies['csrf_token']},
            json=dict(version=0,baseline_token='none',items={},card_account_id=30,reason='Premature')).status_code==409
    paused=FastAPI();install_csrf_cookie_middleware(paused);register(paused,baseline[0],owner,configuration_enabled=False)
    with TestClient(paused) as client:
        client.get(PAGE,headers=headers)
        assert client.post(PAGE+'/approve',headers={**headers,'X-CSRF-Token':client.cookies['csrf_token']},json=dict(version=0)).status_code==503


def test_historical_report_preview_token_and_saved_finalized_cost_survive_switch(baseline):
    from app.services import purchasing_sales_reports_service as reports
    c=prepared(baseline)
    with Session(baseline[0]) as db:
        account=db.get(FundingAccount,11)
        before=reports.snapshot(db,account=account,start_date=date(2026,10,26),end_date=date(2026,10,26),store_ids=[])
        old=FundingReport(account_id=11,vendor_id=1,report_number='old-finalized',
            account_name_snapshot='Big Wholesale',account_type_snapshot='CONSIGNMENT',
            sales_start_date=date(2026,10,26),sales_end_date=date(2026,10,26),
            status='FINALIZED',calculated_cogs=20,created_by_principal_id=1,
            finalized_snapshot={'saved_big_cost':'10.0000','payment_history':'preserve'})
        db.add(old);db.flush();old_id=old.id
        c=approve(db,c);activate(db,c,baseline);db.commit()
        after=reports.snapshot(db,account=account,start_date=date(2026,10,26),end_date=date(2026,10,26),store_ids=[])
        assert after['token']==before['token']
        assert db.get(FundingReport,old_id).calculated_cogs==20
        assert db.get(FundingReport,old_id).finalized_snapshot=={'saved_big_cost':'10.0000','payment_history':'preserve'}


def test_future_legacy_price_guard_uses_approved_streamline_offer(baseline):
    c=prepared(baseline)
    with Session(baseline[0]) as db:
        c=approve(db,c);activate(db,c,baseline);db.commit()
        line=SimpleNamespace(variation_id='FIXTURE_V1',unit_cost=Decimal('7'))
        snapshot.assert_purchase_prices(db,[line],2)
        line.unit_cost=Decimal('10')
        with pytest.raises(snapshot.RunoutError,match='approved Streamline purchasing price'):
            snapshot.assert_purchase_prices(db,[line],2)


def test_release_exact_25_units_at_525_survive_supplier_offer_and_default_cost_changes(baseline,monkeypatch):
    from app.services.purchasing_evidence_service import record_run
    e,vid,sid,_,items,batch_id=baseline
    approved_offer=dict(items['FIXTURE_V1']['offer']['payload'],expected_unit_cost='3.80')
    execute(e,[change('OFFER',vid+':'+sid,approved_offer,1)])
    items={'FIXTURE_V1':dict(streamline_cost='3.80',offer=dict(variation_id=vid,supplier_id=sid,payload=approved_offer))}
    locations=['FIXTURE_LOC1','FIXTURE_LOC2','L3','L4']
    gateway=SimpleNamespace(
        fetch_current_inventory_counts=lambda **kw:SimpleNamespace(counts={
            (loc,'FIXTURE_V1'):SimpleNamespace(quantity=Decimal(qty),calculated_at=STAMP)
            for loc,qty in zip(locations,[6,6,6,7])}),
        fetch_product_metadata=lambda ids:{'FIXTURE_V1':SimpleNamespace(vendor_ids=('FIXTURE_SUPPLIER2',))})
    with Session(e) as db:
        db.execute(text('UPDATE vendor_sku_configs SET unit_cost=5.25 WHERE vendor_id=1'));db.commit()
        c=snapshot.prepare(db,actor_id=1,version=0,last_pre_switch_batch_id=batch_id,gateway=gateway)
        assert Decimal(c['items']['FIXTURE_V1']['opening_quantity'])==25
        c=approve(db,c)
        c=snapshot.activate(db,actor_id=1,version=c['version'],baseline_token=c['baseline_token'],
            items=items,card_account_id=30,reason='Approved real supplier switch sequence',gateway=gateway)
        db.commit()
        end=STAMP+timedelta(days=1);monkeypatch.setattr(financing,'utc_now',lambda:end)
        db.execute(text('UPDATE vendor_sku_configs SET unit_cost=999 WHERE vendor_id=1'))
        db.add(ConsignmentSaleFact(id=9001,square_order_id='after-streamline-switch',square_line_item_uid='line',
            square_variation_id='FIXTURE_V1',square_location_id=locations[0],store_id=1,
            transacted_at=STAMP+timedelta(seconds=1),business_date=STAMP.date(),quantity_sold=10,
            gross_sales_amount=100,discount_amount=0,tax_amount=0,net_sales_amount=100,currency='USD',
            product_name_snapshot='Juice Head Salt Cool Mint',sku_snapshot='SAME',
            unit_cost_snapshot=Decimal('3.80'),extended_cogs_snapshot=38,
            attribution_status='NON_CONSIGNMENT',attribution_source='SQUARE',source_synchronized_at=end))
        record_run(db,source='SALES',status='COMPLETE',started_at=end-timedelta(seconds=1),completed_at=end,
            scope=dict(start_at=STAMP.isoformat(),end_at=end.isoformat(),location_ids=locations),
            evidence=dict(source_filter='CLOSED_AT',source_complete=True,coverage_contract=2))
        db.commit()
        p=snapshot.preview(db,cutoff=end)
        assert p['errors']==[] and p['totals']['BIG']=='52.50'
        c=snapshot.accept(db,actor_id=1,version=p['version'],cutoff=p['cutoff'],
            preview_token=p['token'],request_key='exact-25-at-525',reason='Owner accepts ten eligible units')
        db.commit()
        assert Decimal(c['items']['FIXTURE_V1']['remaining_quantity'])==15
        assert Decimal(c['items']['FIXTURE_V1']['big_cost'])==Decimal('5.25')
        assert Decimal(snapshot.status(db)['remaining_inventory_value'])==Decimal('78.75')
        assert Decimal(snapshot.status(db)['unpaid_big_obligation'])==Decimal('52.50')
