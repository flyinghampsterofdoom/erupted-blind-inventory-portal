
from datetime import timedelta
from decimal import Decimal
import pytest
from sqlalchemy import select,func
from sqlalchemy.orm import Session
from test_juice_head_runout import configured,preview,accept,add_sale,START,CUTOFF
from test_purchasing_monday_payments import engine,receiving_db,database_template,monday_db,rec,save,NOW
from app.models import (FundingAccount,FundingPayment,FundingReport,ConsignmentReplenishment,
    PurchaseOrder,PurchaseOrderLine,VendorPaymentClassification,ConsignmentSaleFact,
    PurchasingPaymentBatchEntry,PaymentMethod)
from app.services import juice_head_runout_service as snapshot
from app.services import purchasing_sales_finance_service as sales
from app.services import purchasing_payments_service as payments
from app.services import v2_funding_reports_service as funding
from app.services import v2_order_payments_service as financing
from app.services.purchasing_classification_service import ClassificationContext

def ordinary_streamline(db,stamp=START+timedelta(days=1)):
    fact=add_sale(db,'OTHER-STREAMLINE',2,stamp)
    fact.product_name_snapshot='Other Streamline product'
    fact.vendor_id_snapshot=3
    fact.is_consignment_snapshot=True
    fact.attribution_status='ATTRIBUTED'
    fact.unit_cost_snapshot=7
    fact.extended_cogs_snapshot=14
    db.flush()
    return fact

def test_all_streamline_sales_join_card_pool_without_changing_big(configured):
    with Session(configured) as db:
        fact=ordinary_streamline(db);db.commit()
        basis=sales.calculate(db,start_date=START.date(),end_date=CUTOFF.date())
        rows=[row for row in basis['rows'] if row['fact_id']==fact.id]
        assert len(rows)==1 and rows[0]['category']=='CREDIT_CARD_POOL'
        assert rows[0]['gross_cogs']=='14.00'
        assert basis['totals']['BIG']=='92.00'
        assert basis['totals']['STREAMLINE']=='0.00'
        assert basis['totals']['CREDIT_CARD_POOL']=='17.00'

def test_before_cutover_streamline_classification_is_preserved(configured):
    with Session(configured) as db:
        fact=ordinary_streamline(db,START-timedelta(seconds=1));db.commit()
        context=ClassificationContext(db)
        assert context.classify(fact.square_variation_id,fact.transacted_at,fact=fact).category=='STREAMLINE'
        assert context.classify(fact.square_variation_id,START,fact=fact).category=='CREDIT_CARD_POOL'

def test_inactive_streamline_account_does_not_block_new_monday_save(configured):
    with Session(configured) as db:
        archived=db.get(FundingAccount,12);archived.is_active=False
        ordinary_streamline(db);db.commit()
        accept(db,preview(db));db.commit()
        r=rec(db)
        row=next(row for row in r['rows'] if row['role']=='streamline')
        assert row['retired'] and not row['payment_allowed'] and row['recommended']=='0.00'
        assert row['account_id']==12 and r['streamline_retired']
        assert not [f for f in r['facts'] if f['category']=='streamline']
        batch=save(db,r,key='all-streamline-retired');db.commit()
        entries=list(db.scalars(select(PurchasingPaymentBatchEntry).where(PurchasingPaymentBatchEntry.batch_id==batch.id)))
        assert len(entries)==4
        old=next(e for e in entries if e.role=='streamline')
        assert old.actual==0 and old.payment_id is None and old.account_id==12
        assert not list(db.scalars(select(FundingPayment).where(FundingPayment.account_id==12)))
        assert snapshot.status(db)['unpaid_big_obligation']=='0.00'
        assert save(db,r,key='all-streamline-retired').id==batch.id

def test_retired_streamline_cannot_receive_a_new_monday_payment(configured):
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        r=rec(db)
        values={row['role']:row['recommended'] or '0' for row in r['rows']}
        values['streamline']='1.00'
        with pytest.raises(ValueError,match='archived Monday amount must be zero'):
            save(db,r,key='retired-positive',values=values)
        db.rollback()
        assert db.scalar(select(func.count()).select_from(FundingPayment))==0

@pytest.mark.parametrize('items',[['OTHER-STREAMLINE'],['X','OTHER-STREAMLINE']])
def test_every_new_streamline_order_uses_selected_card_even_with_old_default(configured,items):
    with Session(configured) as db:
        db.get(FundingAccount,12).is_active=False
        po=PurchaseOrder(vendor_id=3,status='IN_TRANSIT',created_at=NOW,ordered_at=NOW,created_by_principal_id=1)
        db.add(po);db.flush()
        for vid in items:
            db.add(PurchaseOrderLine(purchase_order_id=po.id,variation_id=vid,sku=vid,
                item_name=vid,variation_name='Default',ordered_qty=1,unit_cost=3,in_transit_qty=1))
        db.flush()
        snapshot.assert_supplier(db,items,3)
        old=VendorPaymentClassification(vendor_id=3,payment_method_id=1,payment_category='CONSIGNMENT',
            payment_method_label_snapshot='Old consignment',is_consignment=True,effective_date=START.date(),
            is_current=False,created_by_principal_id=1)
        payment=financing.initialize_order_payment(db,order=po,classification=old,actor_id=1,event_note='All Streamline on card')
        assert payment.payment_category_snapshot=='CREDIT_CARD'
        assert payment.payment_method_id==db.get(FundingAccount,10).payment_method_id
        assert payment.financial_treatment=='INVOICE'
        assert db.scalar(select(func.count()).select_from(ConsignmentReplenishment))==0
        with pytest.raises(snapshot.RunoutError,match='approved credit-card'):
            snapshot.assert_order_finance(db,po,3,db.get(PaymentMethod,20))

def test_preexisting_streamline_order_financing_is_not_reclassified(configured):
    with Session(configured) as db:
        po=PurchaseOrder(vendor_id=3,status='IN_TRANSIT',created_at=START-timedelta(days=5),
            ordered_at=START-timedelta(days=4),created_by_principal_id=1)
        db.add(po);db.flush()
        db.add(PurchaseOrderLine(purchase_order_id=po.id,variation_id='OTHER-STREAMLINE',
            item_name='Other Streamline',variation_name='Default',ordered_qty=1,unit_cost=3))
        db.flush()
        c=VendorPaymentClassification(vendor_id=3,payment_method_id=1,payment_category='CONSIGNMENT',
            payment_method_label_snapshot='Historical',is_consignment=True,effective_date=(START-timedelta(days=10)).date(),
            is_current=False,created_by_principal_id=1)
        assert snapshot.card_classification(db,po,c) is c

def test_streamline_cannot_create_a_second_postcutover_consignment_statement(configured):
    with Session(configured) as db:
        ordinary_streamline(db);db.commit()
        with pytest.raises(snapshot.RunoutError,match='Post-switch Streamline'):
            snapshot.assert_legacy_period(db,3,START.date(),CUTOFF.date())

def test_paid_big_allocations_stay_paid_and_remaining_units_still_run_out(configured):
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        save(db,rec(db),key='paid-big-baseline');db.commit()
        paid=list(db.scalars(select(FundingReport).where(FundingReport.vendor_id==1)))
        assert paid and all(funding.report_position(db,report_id=r.id)['remaining_amount']==0 for r in paid)
        assert next(r for r in rec(db)['rows'] if r['role']=='big')['recommended']=='0.00'
        assert Decimal(snapshot.configuration(db)['items']['X']['remaining_quantity'])==15
        add_sale(db,'X',2,CUTOFF+timedelta(hours=1));db.commit()
        p=preview(db,NOW)
        assert p['totals']['BIG']=='10.00'
        accept(db,p,'new-big-sale');db.commit()
        assert snapshot.status(db)['unpaid_big_obligation']=='10.00'
        assert next(r for r in rec(db)['rows'] if r['role']=='big')['recommended']=='10.00'
        assert Decimal(snapshot.configuration(db)['items']['X']['remaining_quantity'])==13
        assert all(funding.report_position(db,report_id=r.id)['remaining_amount']==0 for r in paid)

def test_fresh_square_coverage_allows_cutoff_now_without_72_hour_delay(configured):
    with Session(configured) as db:
        p=preview(db,NOW)
        assert p['errors']==[]
        assert p['cutoff']==NOW.isoformat()
        accept(db,p,'fresh-square-through-now');db.commit()
        assert snapshot.configuration(db)['last_cutoff']==NOW.isoformat()


def test_streamline_cutover_is_activation_not_an_earlier_big_count(configured):
    with Session(configured) as db:
        fact=ordinary_streamline(db,START+timedelta(hours=12));db.commit()
        context=ClassificationContext(db)
        context.streamline_transition['activated_at']=(START+timedelta(days=1)).isoformat()
        assert context.classify(fact.square_variation_id,fact.transacted_at,fact=fact).category=='STREAMLINE'
        assert context.classify(fact.square_variation_id,START+timedelta(days=1),fact=fact).category=='CREDIT_CARD_POOL'


def test_missing_canonical_setting_does_not_reclassify_an_unrelated_owner_decision(configured,monkeypatch):
    from types import SimpleNamespace
    from app.config import settings
    with Session(configured) as db:
        fact=ordinary_streamline(db);fact.vendor_id_snapshot=4;db.commit()
        context=ClassificationContext(db)
        context.authorities[fact.square_variation_id]=SimpleNamespace(square_vendor_ids=[None])
        monkeypatch.setattr(settings,'purchasing_streamline_square_vendor_id',None)
        monkeypatch.setattr(context,'owner_event',lambda vid,stamp:{'category':'BIG'})
        assert context.classify(fact.square_variation_id,fact.transacted_at,fact=fact).category=='BIG'


def test_prospective_financing_uses_card_without_a_streamline_consignment_default(configured):
    from app.services import purchasing_attention_service as attention
    with Session(configured) as db:
        db.get(FundingAccount,12).is_active=False
        account,problem=attention.financing_choice(db,'OTHER-STREAMLINE',('V3',),{'streamline'},prospective=True)
        assert problem is None and account.id==10
        assert 12 not in {a.id for a in attention.valid_accounts(db)}

def test_legacy_purchasing_cannot_select_streamline_consignment_after_cutover(configured):
    from app.services import purchasing_session_service as sessions
    from app.models import VendorSkuConfig,PurchasingSessionGroup
    from test_purchasing_phase2 import generate,line
    with Session(configured) as db:
        db.add(VendorSkuConfig(vendor_id=3,sku='VAR1-STREAM',square_variation_id='VAR1',
            unit_cost=3,active=True,is_default_vendor=False))
        session=generate(db)
        row=line(db,session)
        sessions.update_line(db,session_id=session.id,line_id=row.id,actor_id=1,supplier_id=3)
        with pytest.raises(ValueError,match='approved credit card'):
            sessions.set_account(db,session_id=session.id,supplier_id=3,actor_id=1,account_id=12)
        sessions.set_account(db,session_id=session.id,supplier_id=3,actor_id=1,account_id=10)
        group=db.scalar(select(PurchasingSessionGroup).where(
            PurchasingSessionGroup.session_id==session.id,PurchasingSessionGroup.supplier_id==3))
        assert group.intended_account_id==10


def test_a_recorded_pre_cutover_classification_request_can_still_be_acknowledged(configured,monkeypatch):
    from datetime import datetime,timezone
    from app.services import purchasing_classification_service as classification
    from app.models import AuditLog
    with Session(configured) as db:
        fact=ordinary_streamline(db);db.commit()
        request=dict(actor_id=1,variation_id=fact.square_variation_id,category='STREAMLINE',
            scope='FORWARD',start_date=str(datetime.now(snapshot.BUSINESS_TIMEZONE).date()),
            reason='Previously approved supplier classification',version=0,request_key='pre-cutover-owner-retry')
        with monkeypatch.context() as before:
            before.setattr(snapshot,'streamline_credit_active',lambda *args,**kwargs:False)
            original=classification.save_classification(db,**request);db.commit()
        assert classification.save_classification(db,**request)==original
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.action=='SKU_FINANCING_CLASSIFIED'))==1
