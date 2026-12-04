"""Owner purchasing sessions: evidence, decisions and idempotent draft conversion.

This service never calls a Square inventory writer or initializes accounting.
Quantity calculations belong exclusively to purchase_order_math_service.
"""
from __future__ import annotations
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
from uuid import uuid4

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.config import settings
from app.services.purchasing_metadata_cache import revision_metadata
from app.models import (PurchasingSession, PurchasingSessionRevision, PurchasingSessionLine, PurchasingSessionGroup,
    Vendor, VendorSkuConfig, Store, FundingAccount, PurchaseOrder, PurchaseOrderLine, PurchaseOrderStoreAllocation,
    PurchaseOrderReceiptAllocation, PurchaseOrderReceiptLine, PurchaseOrderReceipt, OrderingProductLifecycle,
    PurchaseOrderStatus, PurchaseOrderConfidenceState, ParLevelSource)
from app.services.purchase_order_admin_service import authorize_purchasing_owner
from app.services.purchasing_inventory_service import purchasing_store_locations, load_incoming_supply
from app.services.purchasing_evidence_service import BUSINESS_TIMEZONE, quantity as parse_quantity
from app.services.purchase_order_math_service import DemandEvidence, forecast_demand, purchase_multiple, ENGINE_VERSION, qualified_availability
from app.services.v2_ordering_square_gateway import SquareOrderingReadGateway
from app.services.audit_service import log_audit
from app.services.manual_ordering_service import purchase_cost


def now(): return datetime.now(timezone.utc)


def authorize(db, actor_id):
    if not settings.purchasing_v3_phase2_enabled:
        raise PermissionError('Purchasing Phase 2 is not enabled')
    authorize_purchasing_owner(db,actor_id)


def policy(values=None):
    values=values or {}
    result={'reorder_weeks':int(values.get('reorder_weeks',5)), 'target_weeks':int(values.get('target_weeks',10)),
        'history_days':int(values.get('history_days',84))}
    if not 1<=result['reorder_weeks']<result['target_weeks']<=52:
        raise ValueError('Choose 1 <= reorder weeks < target weeks <= 52')
    if not 28<=result['history_days']<=180:
        raise ValueError('History must be between 28 and 180 days')
    return result


def _key(key):
    if not key or len(str(key))>128:raise ValueError('A stable request identity is required')
    return str(key)


def _audit(db, actor, action, **data):
    log_audit(db,actor_principal_id=actor,action='PURCHASING_'+action,session_id=None,ip=None,metadata=data)


def _session(db, session_id, actor_id, *, lock=True, active=False):
    authorize(db,actor_id)
    stmt=select(PurchasingSession).where(PurchasingSession.id==session_id, PurchasingSession.owner_id==actor_id)
    if lock:stmt=stmt.with_for_update()
    row=db.scalar(stmt.execution_options(populate_existing=True))
    if not row:raise LookupError('Purchasing session not found')
    if active and row.status!='ACTIVE':raise ValueError('This session is complete; generate fresh recommendations')
    return row


def _cost_context(db, variations):
    configured={}
    for row in db.scalars(select(VendorSkuConfig).where(VendorSkuConfig.active.is_(True),
        VendorSkuConfig.square_variation_id.in_(variations)).order_by(VendorSkuConfig.id)).all():
        configured.setdefault((row.square_variation_id,row.vendor_id),[]).append(row)
    history={}
    query=select(PurchaseOrder.vendor_id,PurchaseOrderLine).join(PurchaseOrderLine,
        PurchaseOrderLine.purchase_order_id==PurchaseOrder.id).where(PurchaseOrderLine.variation_id.in_(variations),
        PurchaseOrderLine.unit_cost.is_not(None),PurchaseOrder.status.in_((PurchaseOrderStatus.IN_TRANSIT,
            PurchaseOrderStatus.RECEIVED_SPLIT_PENDING,PurchaseOrderStatus.SENT_TO_STORES,PurchaseOrderStatus.COMPLETED))).distinct(
        PurchaseOrder.vendor_id,PurchaseOrderLine.variation_id).order_by(PurchaseOrder.vendor_id,
        PurchaseOrderLine.variation_id,PurchaseOrder.created_at.desc(),PurchaseOrderLine.id.desc())
    for vendor,row in db.execute(query):history[(row.variation_id,vendor)]=row
    return configured,history


def _cost(db, variation_id, supplier_id, *, configured=None, historical=None):
    from app.services.purchasing_attention_service import cost_choice
    costs=(configured.get((variation_id,supplier_id),[]) if configured is not None else db.scalars(select(VendorSkuConfig).where(VendorSkuConfig.square_variation_id==variation_id,
        VendorSkuConfig.vendor_id==supplier_id, VendorSkuConfig.active.is_(True)).order_by(VendorSkuConfig.id)).all()) if supplier_id else []
    if supplier_id:
        current_cost, problem=cost_choice(db,variation_id,supplier_id,{'source':'configured','rows':sorted([(m.id,str(m.unit_cost) if m.unit_cost is not None else None) for m in costs])})
        if current_cost is not None:
            multiples={max(int(m.pack_size or 1),1) for m in costs} or {1}
            if len(multiples)>1:return None,'AMBIGUOUS',1
            return current_cost,'CONFIGURED',next(iter(multiples))
        if problem:return None,'AMBIGUOUS',1
    try:
        values={(purchase_cost(row.unit_cost),max(int(row.pack_size or 1),1)) for row in costs if row.unit_cost is not None}
    except ValueError:
        return None,'INVALID',1
    if len(values)==1:
        chosen=next(row for row in costs if row.unit_cost is not None)
        return chosen.unit_cost, 'CONFIGURED', max(int(chosen.pack_size or 1),1)
    if len(values)>1:return None,'AMBIGUOUS',1
    # A historical cost is a visible provisional value requiring owner review.
    prior=(historical.get((variation_id,supplier_id)) if historical is not None else db.scalar(select(PurchaseOrderLine).join(PurchaseOrder,PurchaseOrder.id==PurchaseOrderLine.purchase_order_id).where(
        PurchaseOrderLine.variation_id==variation_id, PurchaseOrder.vendor_id==supplier_id,
        PurchaseOrderLine.unit_cost.is_not(None), PurchaseOrder.status.in_((PurchaseOrderStatus.IN_TRANSIT,
            PurchaseOrderStatus.RECEIVED_SPLIT_PENDING,PurchaseOrderStatus.SENT_TO_STORES,PurchaseOrderStatus.COMPLETED))).order_by(PurchaseOrder.created_at.desc(),PurchaseOrderLine.id.desc()).limit(1))) if supplier_id else None
    multiple=max(int(costs[0].pack_size or 1),1) if costs else 1
    if prior:
        try:return purchase_cost(prior.unit_cost),'HISTORICAL_REVIEW',multiple
        except ValueError:return None,'INVALID',multiple
    return None,'UNKNOWN',multiple


def _history_context(db):
    rows=db.execute(select(PurchaseOrder,PurchaseOrderReceiptAllocation,PurchaseOrderReceipt).join(
        PurchaseOrderLine,PurchaseOrderLine.purchase_order_id==PurchaseOrder.id).join(
        PurchaseOrderReceiptAllocation,PurchaseOrderReceiptAllocation.purchase_order_line_id==PurchaseOrderLine.id).join(
        PurchaseOrderReceiptLine,PurchaseOrderReceiptLine.id==PurchaseOrderReceiptAllocation.receipt_line_id).join(
        PurchaseOrderReceipt,PurchaseOrderReceipt.id==PurchaseOrderReceiptLine.receipt_id).where(
        PurchaseOrderReceiptAllocation.event_kind=='DELIVERY')).all()
    corrections={}
    for original,delta in db.execute(select(PurchaseOrderReceiptAllocation.original_allocation_id,
        func.sum(PurchaseOrderReceiptAllocation.quantity_delta)).where(
        PurchaseOrderReceiptAllocation.event_kind=='CORRECTION').group_by(PurchaseOrderReceiptAllocation.original_allocation_id)):
        corrections[original]=delta
    rows=[(po,event,receipt) for po,event,receipt in rows if event.quantity_delta+corrections.get(event.id,0)>0]
    last_receipts={}
    for po,event,receipt in rows:
        stamp=receipt.received_at or event.created_at
        last_receipts[(event.square_variation_id,event.store_id)]=max(stamp,last_receipts.get((event.square_variation_id,event.store_id),stamp))
    # Require at least three separate POs, not three store splits of one PO.
    qualifying={}
    for po,event,receipt in rows:
        if po.ordered_at:
            days=((receipt.received_at or event.created_at)-po.ordered_at).total_seconds()/86400
            if 0<=days<=180:
                items=qualifying.setdefault(po.vendor_id,{})
                items[po.id]=min(days,items.get(po.id,days))
    return {vendor:int(round(median(items.values()))) for vendor,items in qualifying.items() if len(items)>=3},last_receipts


from app.services.purchasing_attention_service import snapshot_decisions


@snapshot_decisions
def collect_evidence(db, settings_, *, gateway=None, as_of=None):
    """Read fresh catalog, four-store counts and bounded sales; no writes to Square."""
    from app.services.purchasing_history_service import DatabaseHistoryGateway
    as_of=as_of or now();gateway=gateway or DatabaseHistoryGateway(db)
    locations,issues=purchasing_store_locations(db)
    stores={str(s.id):s.name for s in db.scalars(select(Store).where(Store.id.in_(locations))).all()}
    catalog=gateway.fetch_active_catalog()
    from app.services.purchasing_item_type_service import classify
    has_categories=any(getattr(p,'category_ids',()) or getattr(p,'reporting_category_id','') for p in catalog.values())
    try:
        category_names=gateway.fetch_category_names() if has_categories and hasattr(gateway,'fetch_category_names') else getattr(gateway,'category_names',{})
    except (ValueError,RuntimeError,OSError):
        category_names={}  # Category labels must not block purchasing evidence collection.
    from app.services.purchasing_product_policy_service import no_replenishment,reward_marker
    ineligible={vid for vid,p in catalog.items() if reward_marker(vid) or no_replenishment(vid,product=p,names=category_names)}
    eligible={vid:p for vid,p in catalog.items() if vid not in ineligible}
    remote=gateway.fetch(location_by_store=locations,variation_ids=sorted(eligible),as_of=as_of,
        history_days=settings_['history_days'],catalog=eligible,include_today=True)
    from app.services.purchasing_attention_service import facts,financing_choice
    _, financing_lots, _, _, _ = facts(db,gateway=type('CatalogSnapshot',(),{'fetch_active_catalog':lambda self:catalog})())
    vendor_candidates={}
    for vendor in db.scalars(select(Vendor).where(Vendor.active.is_(True))).all():
        vendor_candidates.setdefault(vendor.square_vendor_id,[]).append(vendor)
    vendors={key:values[0] for key,values in vendor_candidates.items() if key and len(values)==1}
    lifecycle={r.square_variation_id:r.status for r in db.scalars(select(OrderingProductLifecycle).where(
        OrderingProductLifecycle.square_variation_id.in_(catalog))).all()}
    incoming={};unknown=set()
    for row in load_incoming_supply(db,store_ids=list(locations)):
        key=(row.store_id,row.variation_id)
        if row.quantity is None:unknown.add(key)
        else:incoming[key]=incoming.get(key,0)+row.quantity
    configured,historical=_cost_context(db,list(catalog))
    leads,receipts=_history_context(db)
    output={};end=as_of.astimezone(BUSINESS_TIMEZONE).date()-timedelta(days=1)
    from app.services.purchasing_classification_service import ClassificationContext
    sales_classification=ClassificationContext(db)
    for vid,product in catalog.items():
        if vid in ineligible:
            output[vid]={'variation_id':vid,'sku':product.sku,'item_name':product.item_name,'variation_name':product.variation_name,
                'canonical_vendor_id':None,'square_vendor_ids':list(product.vendor_ids),'inventory_item_type':classify(product,category_names),
                'owner_financing_account_id':None,'cogs_classification':sales_classification.classify(vid,as_of).category,
                'lifecycle':'NO_FUTURE_REORDER','product_created_at':product.created_at.isoformat() if product.created_at else None,
                'supplier_lead_time_days':None,'unit_cost':None,'cost_source':'NOT_REQUIRED_NO_REPLENISHMENT','multiple':1,
                'stores':{},'forecasts':{},'review':[],'quantity':0,'revision':None,
                'purchasing_policy':'Loyalty reward marker' if reward_marker(vid) else 'Owner: entire Kratom category has no future replenishment'}
            continue
        ids=tuple(product.vendor_ids)
        canonical=vendors.get(ids[0]) if len(ids)==1 else None
        owner_account,owner_problem=financing_choice(db,vid,ids,{r['role'] for r in financing_lots.get(vid,[])},prospective=True)
        # Sales financing overrides never change the purchasing supplier.
        owner_supplier=None
        if owner_supplier and not owner_problem:canonical=owner_supplier
        store_evidence={};forecasts={};review=[]
        for sid,location in locations.items():
            source=remote.by_store_variation.get((sid,vid))
            sources={x.source:x for x in source.required_sources} if source else {}
            sales_source=sources.get('sales');inventory_source=sources.get('inventory');stockout_source=sources.get('stockout_history')
            sales_complete=bool(sales_source and sales_source.available and sales_source.complete)
            sales_by_day={row.day:row.quantity for row in source.daily_sales} if source else {}
            days=[end-timedelta(days=n) for n in range(settings_['history_days']-1,-1,-1)]
            daily=tuple(sales_by_day.get(day,Decimal(0)) for day in days)
            hand=source.current_on_hand if source and source.inventory_valid else None
            stockout_reliable=bool(stockout_source and stockout_source.available and stockout_source.complete
                and getattr(source,'current_day_inventory_delta',None) is not None)
            availability=qualified_availability(days,sales_by_day,
                {row.day:row.quantity for row in source.daily_inventory_deltas} if source else {},hand,
                getattr(source,'current_day_inventory_delta',None),reliable=stockout_reliable)
            age=max(0,(end-product.created_at.astimezone(BUSINESS_TIMEZONE).date()).days+1) if product.created_at else None
            lead=leads.get(canonical.id) if canonical else None
            forecast=forecast_demand(DemandEvidence(daily,hand, incoming.get((sid,vid),0) if (sid,vid) not in unknown else None,
                sales_complete=sales_complete, availability=tuple(availability),
                lifecycle=lifecycle.get(vid,'ACTIVE'),product_age_days=age,lead_time_days=lead,
                reorder_weeks=settings_['reorder_weeks'],target_weeks=settings_['target_weeks']))
            forecasts[str(sid)]=_json_forecast(forecast)
            if forecast.quantity is None:review.append(f"{stores[str(sid)]}: {', '.join(forecast.reasons)}")
            receipt=receipts.get((vid,sid))
            store_evidence[str(sid)]={'location_id':location,'current_inventory':str(hand) if hand is not None else None,
                'incoming':incoming.get((sid,vid),0) if (sid,vid) not in unknown else None,
                'sales_complete':sales_complete,'stockout_evidence_reliable':stockout_reliable,
                'sales':{day.isoformat():str(value) for day,value in sales_by_day.items() if value},
                'availability':list(availability),'last_known_receipt_at':receipt.isoformat() if receipt else None,
                'inventory_age_days':None, 'sources':[{'source':x.source,'available':x.available,'complete':x.complete,
                    'observed_at':x.observed_at.isoformat() if x.observed_at else None,'detail':x.detail} for x in sources.values()]}
        if not canonical:review.append('Canonical Square vendor needs review')
        review.extend(issues)
        cost,cost_source,multiple=_cost(db,vid,canonical.id if canonical else None,configured=configured,historical=historical)
        if cost_source!='CONFIGURED':review.append('Purchase cost needs review')
        output[vid]={'variation_id':vid,'sku':product.sku,'item_name':product.item_name,'variation_name':product.variation_name,
            'canonical_vendor_id':canonical.id if canonical else None,'square_vendor_ids':list(ids),
            'inventory_item_type':classify(product,category_names),
            'owner_financing_account_id':owner_account.id if owner_account and not owner_problem else None,
            'cogs_classification':sales_classification.classify(vid,as_of,vendor_ids=ids).category,
            'lifecycle':lifecycle.get(vid,'ACTIVE'),'product_created_at':product.created_at.isoformat() if product.created_at else None,
            'supplier_lead_time_days':leads.get(canonical.id) if canonical else None,
            'unit_cost':str(cost) if cost is not None else None,'cost_source':cost_source,'multiple':multiple,
            'stores':store_evidence,'forecasts':forecasts,'review':review,
            'quantity':sum(f['quantity'] or 0 for f in forecasts.values()),'revision':None}
    return {'observed_at':as_of.isoformat(),'source':'LIVE_SQUARE','engine_version':ENGINE_VERSION,
        'stores':stores,'location_by_store':{str(k):v for k,v in locations.items()},'mapping_issues':list(issues),
        'sales_start':(end-timedelta(days=settings_['history_days']-1)).isoformat(),'sales_end':end.isoformat(),
        'products':output}


def _json_forecast(forecast):
    return {key:str(value) if isinstance(value,Decimal) else list(value) if isinstance(value,tuple) else value for key,value in asdict(forecast).items()}


def _allocation(total, forecast, stores):
    from app.services.purchase_order_math_service import allocate_purchase
    weights={int(sid):int(row.get('raw_need') or 0) for sid,row in forecast.get('forecasts',{}).items()}
    return {str(k):v for k,v in allocate_purchase(total,weights or {int(sid):0 for sid in stores}).items()}


def _groups(db, session):
    return db.scalars(select(PurchasingSessionGroup).where(PurchasingSessionGroup.session_id==session.id)
        .execution_options(populate_existing=True)).all()


def _group(db, session, supplier, *, reopen=False, cache=None):
    if cache is not None and supplier in cache:return cache[supplier]
    vendor=db.get(Vendor,supplier)
    if not vendor or not vendor.active:raise ValueError('Select an active purchasing supplier')
    group=db.scalar(select(PurchasingSessionGroup).where(PurchasingSessionGroup.session_id==session.id,
        PurchasingSessionGroup.supplier_id==supplier).execution_options(populate_existing=True))
    if not group:
        group=PurchasingSessionGroup(session_id=session.id,supplier_id=supplier,status='OPEN');db.add(group);db.flush()
    elif reopen and group.status=='DISCARDED':group.status='OPEN'
    if cache is not None:cache[supplier]=group
    return group


def _lines(db, session):
    return db.scalars(select(PurchasingSessionLine).where(PurchasingSessionLine.session_id==session.id)
        .execution_options(populate_existing=True)).all()


def _complete(db, session):
    db.flush();groups=_groups(db,session)
    unassigned=db.scalar(select(PurchasingSessionLine.id).where(PurchasingSessionLine.session_id==session.id,
        PurchasingSessionLine.removed.is_(False),PurchasingSessionLine.supplier_id.is_(None)).limit(1))
    # Empty proposals remain available for catalog additions; actual groups
    # complete only by explicit conversion/discard, never by hiding a product.
    session.status='COMPLETE' if groups and all(g.status!='OPEN' for g in groups) and unassigned is None else 'ACTIVE'
    session.updated_at=now();session.version+=1;db.flush()


def _insert_line(db, session, product, stores, *, manual=False, selected_supplier=None, context=None):
    canonical=product['canonical_vendor_id'];supplier=selected_supplier or canonical;quantity=purchase_multiple(product['quantity'],product['multiple'])
    group=_group(db,session,supplier,cache=context['groups'] if context is not None else None) if supplier else None
    if group and not product.get('owner_financing_account_id'):
        from app.services.v2_order_payments_service import prospective_vendor_account
        from app.models import PurchasingProductAuthority, PurchasingOwnerDecision
        # New purchase defaults never change existing lot financing. Explicit
        # SKU decisions (including unresolved ones) and cash exceptions win.
        authority=context['authorities'].get(product['variation_id']) if context is not None else db.get(PurchasingProductAuthority,product['variation_id'])
        account=None
        has_owner_decision=product['variation_id'] in context['owner_financing'] if context is not None else db.get(PurchasingOwnerDecision,('FINANCING',product['variation_id']))
        if not (authority and authority.cash_payment_method_id is not None) and not has_owner_decision:
            if context is not None:
                if supplier not in context['defaults']:context['defaults'][supplier]=prospective_vendor_account(db,supplier)
                account=context['defaults'][supplier]
            else:account=prospective_vendor_account(db,supplier)
        if account: product={**product,'owner_financing_account_id':account.id}
    if group and product.get('owner_financing_account_id') and group.intended_account_id is None:group.intended_account_id=product['owner_financing_account_id']
    line=PurchasingSessionLine(session_id=session.id,variation_id=product['variation_id'],canonical_vendor_id=canonical,
        supplier_id=supplier,accepted=product,quantity=quantity,allocations=_allocation(quantity,product,stores),
        unit_cost=Decimal(product['unit_cost']) if product['unit_cost'] is not None else None,cost_source=product['cost_source'],
        decisions={'manual_added':manual,'quantity_override':False,'supplier_override':False,'allocation_override':False,**({'intended_account_id':product['owner_financing_account_id']} if product.get('owner_financing_account_id') else {})},
        removed=bool(group and group.status=='DISCARDED'))
    db.add(line);db.flush();return line


def _needs_session_line(product, evidence):
    # A missing cost or vendor for a product with confirmed zero need is not
    # an actionable purchasing uncertainty. It remains searchable in the catalog.
    return product['lifecycle']=='ACTIVE' and (product['quantity']>0 or
        any(row['quantity'] is None for row in product['forecasts'].values()) or
        not product['forecasts'] or bool(evidence.get('mapping_issues')))


def generate(db, *, actor_id, request_key, settings_=None, gateway=None):
    authorize(db,actor_id);request_key=_key(request_key);settings_=policy(settings_)
    existing=db.scalar(select(PurchasingSession).where(PurchasingSession.request_key==request_key))
    if existing:
        if existing.owner_id!=actor_id or existing.settings!=settings_:raise ValueError('Request identity conflicts with another generation')
        return existing
    evidence=collect_evidence(db,settings_,gateway=gateway)
    session=PurchasingSession(owner_id=actor_id,request_key=request_key,settings=settings_,revision=1,status='ACTIVE')
    from sqlalchemy.exc import IntegrityError
    try:
        with db.begin_nested():
            db.add(session);db.flush()
    except IntegrityError:
        existing=db.scalar(select(PurchasingSession).where(PurchasingSession.request_key==request_key))
        if not existing or existing.owner_id!=actor_id or existing.settings!=settings_:raise
        return existing
    from app.models import PurchasingProductAuthority, PurchasingOwnerDecision
    context={'groups':{},'defaults':{},'authorities':{a.square_variation_id:a for a in db.scalars(select(PurchasingProductAuthority))},
        'owner_financing':set(db.scalars(select(PurchasingOwnerDecision.subject_key).where(PurchasingOwnerDecision.kind=='FINANCING')))}
    for product in evidence['products'].values():
        if _needs_session_line(product,evidence):
            product={**product,'revision':1};_insert_line(db,session,product,evidence['stores'],context=context)
    db.add(PurchasingSessionRevision(session_id=session.id,number=1,request_key=request_key,
        settings=settings_,evidence=evidence,created_by=actor_id));db.flush()
    _audit(db,actor_id,'GENERATED',purchasing_session_id=session.id,settings=settings_,mapping_issues=evidence['mapping_issues'])
    _complete(db,session);return session


def refresh(db, *, session_id, actor_id, request_key, gateway=None):
    session=_session(db,session_id,actor_id,lock=False,active=True);request_key=_key(request_key)
    prior=db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.request_key==request_key))
    if prior:
        if prior.session_id!=session.id:raise ValueError('Refresh identity belongs to another session')
        return session
    evidence=collect_evidence(db,session.settings,gateway=gateway)
    session=_session(db,session_id,actor_id,active=True);number=session.revision+1
    # Recheck after locking: duplicate refresh requests cannot create revisions.
    prior=db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.request_key==request_key))
    if prior:
        if prior.session_id!=session.id:raise ValueError('Refresh identity belongs to another session')
        return session
    by_id={line.variation_id:line for line in _lines(db,session)}
    groups={g.supplier_id:g for g in _groups(db,session)}
    for vid,product in evidence['products'].items():
        product={**product,'revision':number}
        line=by_id.get(vid)
        if line and committed_order(line,groups.get(line.supplier_id)):continue
        if line:
            reviewed=_reviewed(line,session);basis=_review_basis(line)
            line.proposed=product
            decisions=dict(line.decisions or {})
            if reviewed and basis==_review_basis(line):
                decisions.update(review_revision=number,review_basis=basis)
            else:
                decisions.pop('review_revision',None);decisions.pop('review_basis',None)
            line.decisions=decisions
        elif _needs_session_line(product,evidence):
            if not(groups.get(product['canonical_vendor_id']) and groups[product['canonical_vendor_id']].status=='CONVERTED'):
                _insert_line(db,session,product,evidence['stores'])
    for vid,line in by_id.items():
        if vid not in evidence['products'] and not committed_order(line,groups.get(line.supplier_id)):
            line.proposed={**line.accepted,'revision':number,'lifecycle':'UNAVAILABLE','review':['Product no longer verified in the active catalog'],'quantity':0}
    db.add(PurchasingSessionRevision(session_id=session.id,number=number,request_key=request_key,
        settings=session.settings,evidence=evidence,created_by=actor_id));session.revision=number;db.flush()
    _audit(db,actor_id,'REFRESHED',purchasing_session_id=session.id,revision=number)
    _complete(db,session);return session


def _editable_line(db, session, line_id):
    line=db.scalar(select(PurchasingSessionLine).where(PurchasingSessionLine.id==line_id,
        PurchasingSessionLine.session_id==session.id).execution_options(populate_existing=True))
    if not line:raise LookupError('Session product not found')
    group=db.scalar(select(PurchasingSessionGroup).where(PurchasingSessionGroup.session_id==session.id,
        PurchasingSessionGroup.supplier_id==line.supplier_id).execution_options(populate_existing=True)) if line.supplier_id else None
    if committed_order(line,group):raise ValueError('This product already has a PO; edit it in the PO editor')
    return line


def _review_basis(line, current=None):
    import hashlib,json
    current=current or line.proposed or line.accepted
    payload={'review':current.get('review',[]),'lifecycle':current.get('lifecycle'),
        'evidence_cost':str(Decimal(current['unit_cost']).normalize()) if current.get('unit_cost') is not None else None,
        'evidence_cost_source':current.get('cost_source'),'evidence_vendor':current.get('canonical_vendor_id'),
        'forecasts':current.get('forecasts',{}),
        'stores':{sid:{k:v.get(k) for k in ('current_inventory','incoming','sales_complete','stockout_evidence_reliable')}
            for sid,v in current.get('stores',{}).items()},
        'supplier_id':line.supplier_id,'quantity':line.quantity,'allocations':line.allocations,
        'cost':str(line.unit_cost.normalize()) if line.unit_cost is not None else None,'cost_source':line.cost_source}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _reviewed(line,session):
    decisions=line.decisions or {}
    if decisions.get('review_basis'):return decisions['review_basis']==_review_basis(line)
    return decisions.get('review_revision')==session.revision


def update_line(db, *, session_id, line_id, actor_id, quantity=None, supplier_id=None, allocations=None,
        accept_proposal=False, acknowledge=None, cost=None, expected_version=None, _context=None):
    if _context is None:
        session=_session(db,session_id,actor_id,active=True);line=_editable_line(db,session,line_id)
    else:
        session=_context['session'];line=_context['lines'].get(line_id)
        if not line:raise LookupError('Session product not found')
        old_group=_context['groups'].get(line.supplier_id)
        if committed_order(line,old_group):raise ValueError('This product already has a PO; edit it in the PO editor')
    prior_reviewed=_reviewed(line,session)
    prior_basis=_review_basis(line)
    if expected_version is not None and expected_version!=session.version:raise ValueError('This session changed; reload before saving')
    before={'quantity':line.quantity,'supplier_id':line.supplier_id,'allocations':line.allocations,
        'unit_cost':str(line.unit_cost) if line.unit_cost is not None else None,'cost_source':line.cost_source}
    revision=_context['revision'] if _context else db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.session_id==session.id,
        PurchasingSessionRevision.number==session.revision))
    product=line.proposed if accept_proposal and line.proposed else line.accepted
    current=line.proposed or line.accepted
    if current.get('lifecycle')!='ACTIVE':raise ValueError('This product is not eligible for purchasing')
    supplier_id=int(supplier_id or line.supplier_id or 0)
    group=_group(db,session,supplier_id,reopen=True,cache=_context['groups'] if _context else None)
    if group.status!='OPEN':raise ValueError('The selected supplier group already has a PO')
    current_cost,cost_source,multiple=_cost(db,line.variation_id,supplier_id,
        configured=_context['configured'] if _context else None,historical=_context['historical'] if _context else None)
    if cost is not None and str(cost).strip():
        if current_cost is not None and cost_source=='CONFIGURED' and purchase_cost(cost)!=current_cost:
            raise ValueError('Configured cost cannot be replaced through this session')
        current_cost=purchase_cost(cost);cost_source='OWNER_CONFIRMED' if cost_source!='CONFIGURED' else cost_source
    if cost is None and current_cost is None and before['supplier_id']!=supplier_id:
        current_cost=line.unit_cost;cost_source='TRANSFERRED_UNCONFIRMED'
    if cost is None and current_cost is None and line.cost_source in ('OWNER_CONFIRMED','TRANSFERRED_UNCONFIRMED') and line.supplier_id==supplier_id:
        current_cost=line.unit_cost;cost_source=line.cost_source
    decisions=dict(line.decisions or {})
    if before['supplier_id'] != supplier_id:
        # Retain the owner's financing decision when a product leaves its group.
        # A destination group's different account must be explicitly reconfirmed.
        previous_group=_group(db,session,before['supplier_id'],cache=_context['groups'] if _context else None) if before['supplier_id'] else None
        prior_account=previous_group.intended_account_id if previous_group else None
        if 'intended_account_id' not in decisions and prior_account is not None:
            decisions['intended_account_id']=prior_account
    if accept_proposal:
        line.accepted=current;line.proposed=None;line.canonical_vendor_id=current.get('canonical_vendor_id')
        quantity=purchase_multiple(current['quantity'],multiple)
        allocations=_allocation(quantity,current,revision.evidence['stores'])
        decisions.update(quantity_override=False,allocation_override=False)
    elif quantity is None:
        # Moving or confirming a selected product never recalculates its quantity.
        # Pack rounding applies only to an explicitly accepted recommendation.
        quantity=line.quantity
    else:
        if type(quantity) is not int or not 0<=quantity<=1000000:raise ValueError('Quantity must be a whole number between 0 and 1000000')
        decisions['quantity_override']=True
    if allocations is not None:
        allocations={str(k):int(v) for k,v in allocations.items()}
        if set(allocations)-set(revision.evidence['stores']) or any(v<0 for v in allocations.values()) or sum(allocations.values())!=quantity:
            raise ValueError('Store allocations must sum to the purchasing quantity')
        decisions['allocation_override']=not accept_proposal
    elif quantity!=line.quantity:
        if decisions.get('allocation_override'):
            raise ValueError('Redistribute the manually edited allocations to match the new total')
        allocations=_allocation(quantity,product,revision.evidence['stores'])
    else:allocations=dict(line.allocations)
    line.supplier_id=supplier_id;line.quantity=quantity;line.allocations=allocations
    line.unit_cost=current_cost;line.cost_source=cost_source
    decisions['supplier_override']=supplier_id!=line.canonical_vendor_id
    line.decisions=decisions
    basis=_review_basis(line)
    if acknowledge is True:
        if line.unit_cost is None:raise ValueError('Enter a purchase cost before confirming this product')
        decisions.update(review_revision=session.revision,review_basis=basis)
    elif acknowledge is False or (prior_reviewed and prior_basis!=basis):
        decisions.pop('review_revision',None);decisions.pop('review_basis',None)
    elif prior_reviewed:
        decisions.update(review_revision=session.revision,review_basis=basis)
    line.decisions=dict(decisions);line.updated_at=now()
    if not _context:db.flush()
    # Supplier switches remove an empty old group without leaving a hidden
    # open group that would prevent completion. Removed products still retain undo.
    if not _context and before['supplier_id'] and before['supplier_id']!=supplier_id:
        old=_group(db,session,before['supplier_id'])
        if old.status=='OPEN' and not db.scalar(select(PurchasingSessionLine.id).where(
            PurchasingSessionLine.session_id==session.id,PurchasingSessionLine.supplier_id==old.supplier_id).limit(1)):
            old.status='DISCARDED'
    _audit(db,actor_id,'LINE_UPDATED',purchasing_session_id=session.id,line_id=line.id,before=before,
        after={'quantity':quantity,'supplier_id':supplier_id,'allocations':allocations,
            'intended_account_id':decisions.get('intended_account_id'),
            'unit_cost':str(current_cost) if current_cost is not None else None,'cost_source':cost_source},accepted_refresh=accept_proposal)
    if not _context:_complete(db,session)
    return line


def remove_line(db, *, session_id, line_id, actor_id, undo=False):
    session=_session(db,session_id,actor_id,active=True);line=_editable_line(db,session,line_id)
    line.removed=not undo
    if undo and line.supplier_id:_group(db,session,line.supplier_id,reopen=True)
    _audit(db,actor_id,'LINE_RESTORED' if undo else 'LINE_REMOVED',purchasing_session_id=session.id,line_id=line.id)
    db.flush();_complete(db,session);return line


def add_product(db, *, session_id, actor_id, variation_id, quantity, supplier_id, cost=None):
    session=_session(db,session_id,actor_id,active=True)
    revision=db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.session_id==session.id,
        PurchasingSessionRevision.number==session.revision))
    product=revision.evidence['products'].get(variation_id)
    if not product or product['lifecycle']!='ACTIVE':raise ValueError('Select a product from the complete active catalog')
    if type(quantity) is not int or not 1<=quantity<=1000000:raise ValueError('Enter a positive whole quantity')
    existing=db.scalar(select(PurchasingSessionLine).where(PurchasingSessionLine.session_id==session.id,
        PurchasingSessionLine.variation_id==variation_id))
    if existing:
        if not existing.removed:raise ValueError('This product is already in this session')
        line=_editable_line(db,session,existing.id);line.removed=False;db.flush()
    else:
        line=_insert_line(db,session,{**product,'revision':session.revision},revision.evidence['stores'],manual=True,selected_supplier=supplier_id)
    return update_line(db,session_id=session.id,line_id=line.id,actor_id=actor_id,quantity=quantity,
        supplier_id=supplier_id,acknowledge=True,cost=cost)


def discard_group(db, *, session_id, supplier_id, actor_id):
    session=_session(db,session_id,actor_id,active=True);group=_group(db,session,supplier_id)
    if group.status=='CONVERTED':raise ValueError('A converted group cannot be discarded')
    group.status='DISCARDED'
    for line in _lines(db,session):
        if line.supplier_id==supplier_id and not committed_order(line,group):
            line.removed=True;line.decisions={**line.decisions,'group_discarded':True}
    _audit(db,actor_id,'GROUP_DISCARDED',purchasing_session_id=session.id,supplier_id=supplier_id)
    db.flush();_complete(db,session);return group


def set_account(db, *, session_id, supplier_id, actor_id, account_id):
    session=_session(db,session_id,actor_id);group=_group(db,session,supplier_id)
    if group.status=='DISCARDED':raise ValueError('The vendor group was discarded')
    if group.purchase_order_id and db.get(PurchaseOrder,group.purchase_order_id).status!=PurchaseOrderStatus.DRAFT:
        raise ValueError('Intended account is frozen after PO submission')
    account=db.get(FundingAccount,account_id) if account_id else None
    if account_id and (not account or not account.is_active):raise ValueError('Select an active intended account')
    from app.services.juice_head_runout_service import configuration,streamline_credit_active
    transition=configuration(db)
    if streamline_credit_active(transition) and supplier_id==transition['streamline_vendor_id'] and (
            account is None or account.id!=transition['card_account_id']):
        raise ValueError('All new Streamline purchases use the approved credit card')
    prior_account_id=group.intended_account_id
    selected=[line for line in _lines(db,session) if line.supplier_id==supplier_id and not line.removed and (group.status=='CONVERTED' or not (line.decisions or {}).get('purchase_commitment'))]
    for line in selected:
        po_id=(line.decisions or {}).get('purchase_commitment',{}).get('purchase_order_id')
        if po_id and db.get(PurchaseOrder,po_id).status!=PurchaseOrderStatus.DRAFT:
            raise ValueError('Intended account is frozen after PO submission')
    prior_line_accounts={str(line.id):(line.decisions or {}).get('intended_account_id') for line in selected}
    group.intended_account_id=account_id or None
    for line in selected:
        decisions={**(line.decisions or {}),'intended_account_id':account_id or None}
        if decisions.get('purchase_commitment'):
            decisions['purchase_commitment']={**decisions['purchase_commitment'],'intended_account_id':account_id or None}
        line.decisions=decisions
    _audit(db,actor_id,'INTENDED_ACCOUNT_SELECTED',purchasing_session_id=session.id,supplier_id=supplier_id,
        account_id=account_id,prior_account_id=prior_account_id,prior_line_accounts=prior_line_accounts)
    db.flush();_complete(db,session);return group


def committed_order(line, group=None):
    """Legacy converted groups and new per-product commitments are immutable decisions."""
    return (line.decisions or {}).get('purchase_commitment',{}).get('purchase_order_id') or (
        group.purchase_order_id if group and group.status=='CONVERTED' else None)


def purchasing_order_context(db, purchase_order_id):
    """Preserve existing account selection and history protection for every split PO."""
    from types import SimpleNamespace
    line=db.scalar(select(PurchasingSessionLine).where(
        PurchasingSessionLine.decisions['purchase_commitment']['purchase_order_id'].as_integer()==purchase_order_id).limit(1))
    if line:
        commitment=line.decisions['purchase_commitment']
        return SimpleNamespace(session_id=line.session_id,supplier_id=line.supplier_id,
            intended_account_id=commitment.get('intended_account_id'))
    return db.scalar(select(PurchasingSessionGroup).where(PurchasingSessionGroup.purchase_order_id==purchase_order_id))


def uncommitted_lines(db, session, lines, *, category=None):
    from app.services.purchasing_item_type_service import for_lines
    groups={g.supplier_id:g for g in _groups(db,session)}
    lines=[line for line in lines if not committed_order(line,groups.get(line.supplier_id))]
    if category:
        types,_=for_lines([(line.id,line.variation_id,line.supplier_id,line.accepted.get('inventory_item_type')) for line in lines])
        if category in ('missing','unavailable'):raise ValueError('Verify product categories before creating category orders')
        lines=[line for line in lines if types[line.id]['id']==category and not types[line.id].get('issue')]
    return lines


def category_order_status(db, session, *, supplier=None, groups=None):
    from app.services.purchasing_item_type_service import for_lines
    L=PurchasingSessionLine
    query=select(L.id,L.variation_id,L.supplier_id,L.accepted['inventory_item_type'].label('item_type'),L.quantity,L.decisions).where(
        L.session_id==session.id,L.removed.is_(False),L.quantity>0)
    if supplier is not None:query=query.where(L.supplier_id==supplier if supplier else L.supplier_id.is_(None))
    lines=db.execute(query).all()
    types,_=for_lines([(line.id,line.variation_id,line.supplier_id,line.item_type) for line in lines])
    groups={g.supplier_id:g for g in (groups if groups is not None else _groups(db,session))}
    result={}
    for line in lines:
        for key in ('',types[line.id]['id']):
            entry=result.setdefault(key,{'pending':0,'ordered':0,'orders':[]})
            po_id=committed_order(line,groups.get(line.supplier_id))
            entry['ordered' if po_id else 'pending']+=line.quantity
            if po_id and po_id not in entry['orders']:entry['orders'].append(po_id)
    for entry in result.values():
        entry['state']='partially ordered' if entry['ordered'] and entry['pending'] else 'fully ordered' if entry['ordered'] else 'ready'
    return result


def create_category_orders(db, *, session_id, actor_id, category, expected_version, supplier_id=None):
    """Session lock serializes category, all-types and legacy supplier actions.

    Commitments and PO drafts share the caller's transaction. A stale or repeated
    request cannot turn saved quantities into another purchasing decision.
    """
    session=_session(db,session_id,actor_id)
    if type(expected_version) is not int or session.version!=expected_version:
        raise ValueError('This draft changed. Review existing orders and reload before creating purchase orders.')
    if not isinstance(category,str):raise ValueError('Select an item type')
    selected=[line for line in _lines(db,session) if not line.removed and line.quantity>0 and (supplier_id is None or line.supplier_id==supplier_id)]
    selected=uncommitted_lines(db,session,selected,category=category)
    if not selected:raise ValueError('No uncommitted quantities in this category. Review existing orders.')
    if any(not line.supplier_id for line in selected):raise ValueError('Select a supplier for every product in this category')
    suppliers=sorted({line.supplier_id for line in selected})
    # Validate every supplier before writing any draft. Caller rolls back on failure.
    for sid in suppliers:
        review=po_review(db,session_id=session_id,supplier_id=sid,actor_id=actor_id,category=category)
        if not review['ready']:raise PurchaseReviewRequired(review)
    orders=[create_po(db,session_id=session_id,supplier_id=sid,actor_id=actor_id,category=category) for sid in suppliers]
    return {'purchase_order_ids':[po.id for po in orders],'version':session.version}


class PurchaseReviewRequired(ValueError):
    def __init__(self,review):
        self.review=review
        super().__init__(review['issues'][0] if review['issues'] else 'Review the affected products before creating a purchase order')


def po_review(db,*,session_id,supplier_id,actor_id,category=None):
    session=_session(db,session_id,actor_id,lock=False)
    group=db.scalar(select(PurchasingSessionGroup).where(PurchasingSessionGroup.session_id==session_id,PurchasingSessionGroup.supplier_id==supplier_id))
    if not group:raise LookupError('Supplier draft not found')
    lines=db.scalars(select(PurchasingSessionLine).where(PurchasingSessionLine.session_id==session_id,PurchasingSessionLine.supplier_id==supplier_id,PurchasingSessionLine.removed.is_(False),PurchasingSessionLine.quantity>0).order_by(PurchasingSessionLine.id)).all()
    lines=uncommitted_lines(db,session,lines,category=category)
    snapshot=revision_metadata(db,session)
    observed=snapshot[1]
    issues=[]
    if group.status!='OPEN' or session.status!='ACTIVE':issues.append('This supplier draft is no longer open. Open its existing purchase order.')
    if not lines:issues.append('Enter a positive purchasing quantity before finalizing.')
    if (now()-datetime.fromisoformat(observed)).total_seconds()>86400:issues.append('Refresh the source evidence using Refresh Recommendations; it is more than 24 hours old.')
    configured,historical=_cost_context(db,[line.variation_id for line in lines])
    items=[]
    for line in lines:
        current=line.proposed or line.accepted;reasons=[]
        needs_review=(bool(current.get('review')) or line.cost_source!='CONFIGURED') and not _reviewed(line,session)
        if needs_review:reasons.extend(current.get('review') or ['Confirm the selected quantity and provisional purchase cost.'])
        if line.unit_cost is None:reasons.append('Enter a purchase cost for this product.')
        if current.get('lifecycle')!='ACTIVE':reasons.append('Refresh or remove this product; it is not eligible for purchasing.')
        cost,source,_=_cost(db,line.variation_id,supplier_id,configured=configured,historical=historical)
        if source in ('AMBIGUOUS','INVALID'):reasons.append('Current purchase-cost evidence is ambiguous or invalid. Resolve the cost configuration before finalizing.')
        if source=='CONFIGURED' and cost!=line.unit_cost:reasons.append('Configured cost changed. Use current configured cost in product details, then review again.')
        if sum(line.allocations.values())!=line.quantity:reasons.append('Store allocations must sum to this order quantity.')
        if set(line.allocations)-set(snapshot[0]):reasons.append('Store allocation identity needs review; refresh source evidence.')
        retained=(line.decisions or {}).get('intended_account_id')
        if retained is not None and retained!=group.intended_account_id:reasons.append('This transferred product retains a different financing account. Confirm the supplier group’s intended payment account.')
        if reasons:
            original=line.accepted
            preview={'id':line.id,'name':original['item_name'],'sku':original.get('sku') or '',
                'variant':original.get('variation_name',''),'supplier_id':supplier_id,'quantity':line.quantity,
                'cost':str(line.unit_cost) if line.unit_cost is not None else None,'allocations':line.allocations,
                'decisions':line.decisions,'forecasts':original.get('forecasts',{}),'removed':line.removed,
                'item_type':original.get('inventory_item_type'),'needs_review':needs_review}
            items.append({'id':line.id,'name':original['item_name'],'sku':original.get('sku') or '',
                'quantity':line.quantity,'cost':preview['cost'],'allocations':line.allocations,
                'reasons':reasons,'can_confirm':needs_review and line.unit_cost is not None and current.get('lifecycle')=='ACTIVE' and source not in ('AMBIGUOUS','INVALID') and not(source=='CONFIGURED' and cost!=line.unit_cost),
                'preview':preview})
    if any('financing account' in reason for item in items for reason in item['reasons']):
        issues.append("A moved product retains a different intended financing account. Confirm this supplier group's intended account before creating its PO.")
    if items:issues.append(f"Review uncertain evidence and confirm the selected quantities for {len(items)} affected products before creating this purchase order.")
    return {'supplier_id':supplier_id,'version':session.version,'ready':not issues,'issues':issues,'items':items,
        'product_count':len(lines),'units':sum(line.quantity for line in lines),
        'cost':str(sum(line.unit_cost*line.quantity for line in lines)) if all(line.unit_cost is not None for line in lines) else None,
        'po_id':group.purchase_order_id,'stores':revision_metadata(db,session)[0]}


def create_po(db, *, session_id, supplier_id, actor_id, category=None):
    session=_session(db,session_id,actor_id);group=_group(db,session,supplier_id)
    if group.purchase_order_id:return db.get(PurchaseOrder,group.purchase_order_id)
    review=po_review(db,session_id=session_id,supplier_id=supplier_id,actor_id=actor_id,category=category)
    if not review['ready']:raise PurchaseReviewRequired(review)
    if session.status!='ACTIVE' or group.status!='OPEN':raise ValueError('This vendor group is no longer open')
    lines=uncommitted_lines(db,session,[line for line in _lines(db,session) if line.supplier_id==supplier_id and not line.removed and line.quantity>0],category=category)
    if not lines:raise ValueError('This group has no purchasing quantities')
    from app.services.juice_head_runout_service import assert_supplier
    assert_supplier(db,[line.variation_id for line in lines],supplier_id)
    from app.services.juice_head_runout_service import assert_purchase_prices
    assert_purchase_prices(db,lines,supplier_id)
    revision=db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.session_id==session.id,
        PurchasingSessionRevision.number==session.revision))
    observed=datetime.fromisoformat(revision.evidence['observed_at'])
    if (now()-observed).total_seconds()>86400:
        raise ValueError('Refresh the source evidence before creating a PO')
    for line in lines:
        retained_account=(line.decisions or {}).get('intended_account_id')
        if retained_account is not None and retained_account!=group.intended_account_id:
            raise ValueError('A moved product retains a different intended financing account. Confirm this supplier group\'s intended account before creating its PO.')
        current=line.proposed or line.accepted
        if current.get('lifecycle')!='ACTIVE':raise ValueError('Refresh or remove ineligible products before creating a PO')
        needs_review=bool(current.get('review')) or line.cost_source!='CONFIGURED'
        if needs_review and not _reviewed(line,session):
            raise ValueError('Review uncertain evidence and confirm the selected quantities before creating a PO')
        configured,source,multiple=_cost(db,line.variation_id,supplier_id)
        if line.unit_cost is None:raise ValueError('Confirm a purchase cost for every product')
        if source=='CONFIGURED' and configured!=line.unit_cost:
            raise ValueError('Configured cost changed; Update the product before creating a PO')
        if sum(line.allocations.values())!=line.quantity:raise ValueError('Store allocations must sum to the order quantity')
        if set(line.allocations)-set(revision.evidence['stores']):raise ValueError('Store allocation identity is not verified')
    po=PurchaseOrder(vendor_id=supplier_id,status=PurchaseOrderStatus.DRAFT,created_by_principal_id=actor_id,
        reorder_weeks=session.settings['reorder_weeks'],stock_up_weeks=session.settings['target_weeks'],
        history_lookback_days=session.settings['history_days'],creation_idempotency_key=f'purchase-session-{session.id}-vendor-{supplier_id}-decision-{session.version}',
        notes=f'Purchasing session {session.id}; engine {ENGINE_VERSION}. Estimates and intended account only.')
    db.add(po);db.flush()
    for line in lines:
        product=line.accepted
        pol=PurchaseOrderLine(purchase_order_id=po.id,variation_id=line.variation_id,sku=product.get('sku') or None,
            item_name=product['item_name'],variation_name=product.get('variation_name',''),unit_cost=line.unit_cost,
            suggested_qty=product['quantity'],ordered_qty=line.quantity,received_qty_total=0,in_transit_qty=0,
            confidence_score=Decimal('.8'),confidence_state=PurchaseOrderConfidenceState.NORMAL,
            par_source=ParLevelSource.DYNAMIC,removed=False)
        db.add(pol);db.flush()
        for sid,qty in line.allocations.items():
            db.add(PurchaseOrderStoreAllocation(purchase_order_line_id=pol.id,store_id=int(sid),
                expected_qty=qty,allocated_qty=qty,store_received_qty=0,variance_qty=0))
        line.decisions={**(line.decisions or {}),'purchase_commitment':{'purchase_order_id':po.id,
            'quantity':line.quantity,'allocations':dict(line.allocations),'category':category,
            'intended_account_id':group.intended_account_id}}
    db.flush()
    remaining=uncommitted_lines(db,session,[line for line in _lines(db,session) if line.supplier_id==supplier_id and not line.removed and line.quantity>0])
    if not remaining:group.purchase_order_id=po.id;group.status='CONVERTED'
    db.flush()
    _audit(db,actor_id,'PO_CREATED',purchasing_session_id=session.id,supplier_id=supplier_id,purchase_order_id=po.id,
        intended_account_id=group.intended_account_id)
    _complete(db,session);return po


def catalog_search(db, *, session_id, actor_id, query):
    session=_session(db,session_id,actor_id,lock=False)
    revision=db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.session_id==session.id,
        PurchasingSessionRevision.number==session.revision))
    tokens=str(query).casefold().split()
    if not tokens:return []
    products=[p for p in revision.evidence['products'].values() if p['lifecycle']=='ACTIVE' and all(
        token in f"{p['item_name']} {p['variation_name']} {p['sku']}".casefold() for token in tokens)]
    return sorted(products,key=lambda p:(p['item_name'],p['variation_name'],p['variation_id']))[:50]


def view_session(db, *, session_id, actor_id):
    session=_session(db,session_id,actor_id,lock=False)
    lines=_lines(db,session);groups=_groups(db,session)
    vendors={vendor.id:vendor for vendor in db.scalars(select(Vendor).where(Vendor.active.is_(True))).all()}
    accounts=db.scalars(select(FundingAccount).where(FundingAccount.is_active.is_(True)).order_by(FundingAccount.display_name)).all()
    revision=db.scalar(select(PurchasingSessionRevision).where(PurchasingSessionRevision.session_id==session.id,
        PurchasingSessionRevision.number==session.revision))
    group_by_supplier={group.supplier_id:group for group in groups}
    configured,historical=_cost_context(db,[line.variation_id for line in lines])
    ready=[];review=[];removed=[]
    for line in lines:
        current=line.proposed or line.accepted
        group=group_by_supplier.get(line.supplier_id)
        reviewed=_reviewed(line,session)
        uncertain=(bool(current.get('review')) or line.cost_source!='CONFIGURED') and not reviewed or line.unit_cost is None or not line.supplier_id
        material=bool(line.proposed and (abs(current.get('quantity',0)-line.accepted.get('quantity',0))>=max(2,line.accepted.get('quantity',0)*.1)
            or current.get('review')!=line.accepted.get('review') or current.get('unit_cost')!=line.accepted.get('unit_cost')
            or current.get('canonical_vendor_id')!=line.canonical_vendor_id))
        item={'line':line,'product':line.accepted,'current':current,'material_change':material,
            'uncertain':uncertain,'group':group,'converted':bool(committed_order(line,group)),
            'supplier_name':vendors[line.supplier_id].name if line.supplier_id in vendors else 'Choose supplier',
            'current_configured_cost':_cost(db,line.variation_id,line.supplier_id,configured=configured,historical=historical)[0] if line.supplier_id else None}
        if line.removed:removed.append(item)
        elif uncertain:review.append(item)
        else:ready.append(item)
    group_views=[]
    for group in groups:
        items=[item for item in ready if item['line'].supplier_id==group.supplier_id and item['line'].quantity>0]
        unresolved=[item for item in review if item['line'].supplier_id==group.supplier_id]
        group_views.append({'group':group,'name':vendors[group.supplier_id].name if group.supplier_id in vendors else f'Supplier {group.supplier_id}',
            'items':items,'review_count':len(unresolved),'product_count':len(items),
            'total':sum((item['line'].unit_cost*item['line'].quantity for item in items),Decimal(0)) if all(item['line'].unit_cost is not None for item in items) else None,
            'small_standalone':sum(item['line'].quantity for item in items)==1})
    return {'session':session,'groups':group_views,'review':review,'removed':removed,
        'vendors':sorted(vendors.values(),key=lambda vendor:vendor.name.casefold()),'accounts':accounts,
        'stores':revision.evidence['stores'],'evidence':revision.evidence}


def visible_inventory(db, *, session_id, actor_id, line_ids, gateway=None):
    """Read current Square counts for one visible page, without changing draft evidence."""
    session=_session(db,session_id,actor_id,lock=False)
    if not line_ids or len(line_ids)>100 or any(type(i) is not int or i<=0 for i in line_ids):
        raise ValueError('Choose 1 to 100 saved product rows')
    lines=db.scalars(select(PurchasingSessionLine).where(PurchasingSessionLine.session_id==session.id,
        PurchasingSessionLine.id.in_(line_ids))).all()
    if len(lines)!=len(set(line_ids)):raise LookupError('Saved product row not found in this session')
    stores=db.scalars(select(Store).where(Store.active.is_(True)).order_by(Store.id)).all()
    locations=[s.square_location_id for s in stores if s.square_location_id]
    mapped={str(s.id):s.square_location_id for s in stores if s.square_location_id and locations.count(s.square_location_id)==1}
    started=now();counts={};problem=None
    try:
        if mapped:
            counts=(gateway or SquareOrderingReadGateway()).fetch_current_inventory_counts(
                location_ids=list(mapped.values()),variation_ids=sorted({line.variation_id for line in lines})).counts
    except (ValueError,RuntimeError,OSError):
        problem='Square inventory is unavailable. Saved recommendations and your allocations are unchanged.'
    read_at=now();rows={}
    for line in lines:
        values={}
        for store in stores:
            location=mapped.get(str(store.id));count=counts.get((location,line.variation_id))
            hand=parse_quantity(count.quantity) if count else None
            if count and count.calculated_at and count.calculated_at>started:
                hand=None
            reason=problem or ('Store Square mapping needs review' if not location else
                'Square did not provide a valid current count' if hand is None else None)
            values[str(store.id)]={'quantity':str(hand) if hand is not None else None,
                'calculated_at':count.calculated_at.isoformat() if count and count.calculated_at else None,
                'read_at':read_at.isoformat(),'problem':reason}
        rows[str(line.id)]=values
    return {'read_at':read_at.isoformat(),'rows':rows,'problem':problem}


@snapshot_decisions
def table_workspace(db, *, session_id, actor_id, supplier=None, query='', store=None,
                    sort='need_desc', page=1, page_size=50, state='active', category=None):
    """Bounded presentation of saved decisions. Does not calculate recommendations."""
    from sqlalchemy import or_, and_, case, func
    session=_session(db,session_id,actor_id,lock=False)
    if page_size not in (20,50,100) or page<1:
        raise ValueError('Choose a valid page and page size')
    if state not in ('active','review','all','removed'):raise ValueError('Invalid product view')
    L=PurchasingSessionLine
    active_stores=db.scalars(select(Store).where(Store.active.is_(True)).order_by(Store.id)).all()
    stores=[{'id':str(row.id),'name':row.name} for row in active_stores]
    snapshot=revision_metadata(db,session)
    allocation_stores=[{'id':str(key),'name':name} for key,name in snapshot[0].items()]
    valid_store_ids={row['id'] for row in stores}
    if store and str(store) not in valid_store_ids:raise ValueError('Choose an active store')
    vendors=db.scalars(select(Vendor).where(Vendor.active.is_(True)).order_by(Vendor.name)).all()
    vendor_names={row.id:row.name for row in vendors}
    groups=_groups(db,session)
    totals={sid:(count,units,cost,missing) for sid,count,units,cost,missing in db.execute(select(
        L.supplier_id,func.count(L.id),func.sum(L.quantity),func.sum(L.unit_cost*L.quantity),
        func.sum(case((L.unit_cost.is_(None),1),else_=0))).where(
            L.session_id==session.id,L.removed.is_(False)).group_by(L.supplier_id))}
    pending_review=or_(L.unit_cost.is_(None),L.supplier_id.is_(None),and_(
        or_(func.json_array_length(func.coalesce(L.proposed['review'],L.accepted['review']))>0,L.cost_source!='CONFIGURED'),
        or_(L.decisions['review_revision'].as_integer().is_(None),L.decisions['review_revision'].as_integer()!=session.revision)))
    review_count=db.scalar(select(func.count(L.id)).where(L.session_id==session.id,L.removed.is_(False),pending_review)) or 0
    filters=[L.session_id==session.id,L.removed.is_(state=='removed')]
    if state=='active':filters.extend((L.quantity>0,~pending_review))
    if state=='review':filters.append(pending_review)
    for token in str(query).strip()[:200].casefold().split():
        filters.append(or_(*(func.lower(L.accepted[key].as_string()).contains(token,autoescape=True)
            for key in ('item_name','variation_name','sku'))))
    if store:
        need=L.accepted['forecasts'][str(store)]['raw_need'].as_integer()
        filters.append(or_(need>0,need.is_(None)))
    # A single slim projection covers category counts across ALL matching pages.
    from app.services.purchasing_item_type_service import for_lines
    category_filters=[*filters,L.supplier_id==int(supplier) if supplier and int(supplier) else L.supplier_id.is_(None)] if supplier is not None else []
    classification_rows=db.execute(select(L.id,L.variation_id,L.supplier_id,L.accepted['inventory_item_type']).where(*category_filters)).all() if supplier is not None else []
    item_types,category_issue=for_lines(classification_rows)
    categories={}
    for row_id,vid,sid,_ in classification_rows:
        item_type=item_types[row_id]
        entry=categories.setdefault(sid or 0,{}).setdefault(item_type['id'],{**item_type,'count':0})
        entry['count']+=1
    if category:
        filters.append(L.id.in_([row_id for row_id,_,_,_ in classification_rows if item_types[row_id]['id']==category]))
    matches=dict(db.execute(select(L.supplier_id,func.count(L.id)).where(*filters).group_by(L.supplier_id)).all())
    po_ids=[g.purchase_order_id for g in groups if g.purchase_order_id]
    pdf_orders={po.id:po for po in db.scalars(select(PurchaseOrder).where(PurchaseOrder.id.in_(po_ids)))} if po_ids else {}
    group_views=[]
    for group in groups:
        count,units,cost,missing=totals.get(group.supplier_id,(0,0,Decimal(0),0))
        group_views.append({'id':group.supplier_id,'name':vendor_names.get(group.supplier_id,f'Supplier {group.supplier_id}'),
            'status':group.status,'po_id':group.purchase_order_id,'account_id':group.intended_account_id,
            'product_count':count,'units':int(units or 0),'cost':str(cost or 0) if not missing else None,
            'matched_count':matches.get(group.supplier_id,0),
            'pdf_available':bool(pdf_orders.get(group.purchase_order_id) and pdf_orders[group.purchase_order_id].pdf_path),
            'po_status':pdf_orders[group.purchase_order_id].status.value if group.purchase_order_id in pdf_orders else None})
    if None in totals or None in matches:
        count,units,cost,missing=totals.get(None,(0,0,None,0))
        group_views.append({'id':0,'name':'Needs supplier','status':'OPEN','po_id':None,'account_id':None,
            'product_count':count,'units':int(units or 0),'cost':None,'matched_count':matches.get(None,0)})
    group_views.sort(key=lambda g:g['name'].casefold())
    orders={'need_desc':L.accepted['quantity'].as_integer().desc(),
        'quantity_desc':L.quantity.desc(),'quantity_asc':L.quantity.asc(),
        'cost_desc':L.unit_cost.desc().nullslast(),'cost_asc':L.unit_cost.asc().nullslast(),
        'total_cost_desc':(L.quantity*L.unit_cost).desc().nullslast(),
        'product':func.lower(L.accepted['item_name'].as_string())}
    if sort not in orders:raise ValueError('Choose a valid sort order')
    rows=[];total=0
    if supplier is not None:
        supplier=int(supplier)
        filters.append(L.supplier_id==supplier if supplier else L.supplier_id.is_(None))
        total=db.scalar(select(func.count(L.id)).where(*filters)) or 0
        pages=max(1,(total+page_size-1)//page_size);page=min(page,pages)
        lines=db.scalars(select(L).where(*filters).order_by(orders[sort],L.id).offset((page-1)*page_size).limit(page_size)).all()
        configured,historical=_cost_context(db,[line.variation_id for line in lines])
        by_supplier={g.supplier_id:g for g in groups}
        for line in lines:
            original=line.accepted;current=line.proposed or original
            group=by_supplier.get(line.supplier_id)
            reviewed=_reviewed(line,session)
            configured_cost = _cost(db,line.variation_id,line.supplier_id,configured=configured,historical=historical)[0] if line.supplier_id else None
            rows.append({'id':line.id,'variation_id':line.variation_id,'name':original['item_name'],
                'variant':original.get('variation_name',''),'sku':original.get('sku') or '',
                'item_type':item_types[line.id],
                'supplier_id':line.supplier_id or 0,'canonical_vendor_id':line.canonical_vendor_id,
                'quantity':line.quantity,'need':original['quantity'],'forecasts':original.get('forecasts',{}),
                'observations':{sid:{key:values.get(key) for key in ('current_inventory','incoming','sales_complete','stockout_evidence_reliable','last_known_receipt_at','sources')} for sid,values in original.get('stores',{}).items()},'allocations':line.allocations,
                'supplier_lead_time_days':original.get('supplier_lead_time_days'),
                'cost':str(line.unit_cost) if line.unit_cost is not None else None,'cost_source':line.cost_source,
                'configured_cost':str(configured_cost) if configured_cost is not None else None,
                'decisions':line.decisions,'review':current.get('review',[]),
                'needs_review':(bool(current.get('review')) or line.cost_source!='CONFIGURED') and not reviewed or line.unit_cost is None or not line.supplier_id,
                'proposal':{'quantity':current['quantity'],'forecasts':current.get('forecasts',{})} if line.proposed and (current['quantity']!=original['quantity'] or current.get('forecasts')!=original.get('forecasts') or current.get('review')!=original.get('review') or current.get('unit_cost')!=original.get('unit_cost') or current.get('canonical_vendor_id')!=original.get('canonical_vendor_id')) else None,
                'latest_observations':{sid:{key:values.get(key) for key in ('current_inventory','incoming')} for sid,values in current.get('stores',{}).items()},
                'removed':line.removed,'purchase_order_id':committed_order(line,group),'editable':session.status=='ACTIVE' and not committed_order(line,group)})
    accounts=db.scalars(select(FundingAccount).where(FundingAccount.is_active.is_(True)).order_by(FundingAccount.display_name)).all()
    return {'id':session.id,'owner_id':actor_id,'created_at':session.created_at.isoformat(),'version':session.version,
        'revision':session.revision,'status':session.status,'settings':session.settings,'observed_at':snapshot[1],
        'stores':stores,'allocation_stores':allocation_stores,'vendors':[{'id':v.id,'name':v.name} for v in vendors],
        'accounts':[{'id':a.id,'name':a.display_name} for a in accounts],'groups':group_views,
        'rows':rows,'total':total,'page':page,'page_size':page_size,'pages':max(1,(total+page_size-1)//page_size),
        'categories':sorted(categories.get(supplier,{}).values(),key=lambda c:c['name'].casefold()) if supplier is not None else [],
        'category_orders':category_order_status(db,session,supplier=supplier,groups=groups),
        'category_issue':category_issue,
        'matched_count':sum(matches.values()),'review_count':review_count,'removed_count':db.scalar(select(func.count(L.id)).where(L.session_id==session.id,L.removed.is_(True))) or 0}
