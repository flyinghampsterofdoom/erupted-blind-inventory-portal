"""Fixed Juice Head inventory and COGS snapshot, accepted in Monday payments.

The reserved COST decision is configuration, not a financing classification.
No Square writes, inventory lots, new payables on approval, or new allocation ledger.
"""
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
from uuid import uuid4
from sqlalchemy import select, text
from app.models import (PurchasingOwnerDecision, AuditLog, ConsignmentSaleFact,
    FundingReport, FundingReportFactLink, FundingReportLine, Vendor, VendorSkuConfig,
    OrderingCatalogIdentity, Store, PurchaseOrder, PurchaseOrderLine, OrderPayment,
    ConsignmentReport, ConsignmentReportFactLink, PurchasingSaleCorrection)
from app.services.purchasing_evidence_service import utc, BUSINESS_TIMEZONE, sales_coverage_for

KEY = 'JUICE_HEAD_SNAPSHOT:V2'
LOCK = 'purchasing-sales-classification'
SEMANTICS = 'JUICE_HEAD_FIXED_SNAPSHOT_V2'


class RunoutError(ValueError):
    pass


def now():
    from app.services.v2_order_payments_service import utc_now
    return utc_now()


def number(value, *, cost=False):
    try:
        if isinstance(value, bool) or value is None: raise ValueError()
        result = Decimal(str(value))
        precision = Decimal('.0001') if cost else Decimal('.001')
        if not result.is_finite() or result < 0 or result != result.quantize(precision): raise ValueError()
        return result
    except (ValueError, InvalidOperation):
        raise RunoutError('A known nonnegative quantity or four-decimal accounting cost is required')


def token(value):
    return sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def configuration(db):
    row = db.get(PurchasingOwnerDecision, ('COST', KEY), populate_existing=True)
    return deepcopy(row.value) if row else None


def locked(db):
    db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,0))'), {'key': LOCK})


def write(db, value, *, actor_id, version, action, reason):
    from app.services.purchasing_session_service import authorize
    authorize(db, actor_id)
    locked(db)
    row = db.get(PurchasingOwnerDecision, ('COST', KEY), populate_existing=True)
    if (row.version if row else 0) != version:
        raise RunoutError('Transition changed; reload before approving')
    if db.get_bind().dialect.name!='postgresql' or not db.scalar(text(
            "SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgname='juice_head_snapshot_guard' AND NOT tgisinternal)")):
        raise RunoutError('Install the reserved snapshot protection migration before preparing or accepting financial state')
    before = deepcopy(row.value) if row else None
    value = deepcopy(value)
    value['version'] = version + 1
    if row:
        row.value = value; row.version += 1; row.actor_id = actor_id
        row.updated_at = now()
    else:
        db.add(PurchasingOwnerDecision(kind='COST', subject_key=KEY, value=value,
            version=1, actor_id=actor_id))
    db.add(AuditLog(actor_principal_id=actor_id, action='JUICE_RUNOUT_' + action,
        meta={'domain': SEMANTICS, 'before': {k:v for k,v in before.items() if k!='historical'} if before else None,
              'after': {k:v for k,v in value.items() if k!='historical'}, 'reason': reason}))
    # Permit is limited to this flush, not the caller's remaining transaction.
    prior_permit=db.scalar(text("SELECT current_setting('erupted.juice_snapshot_writer', true)"))
    permit=json.dumps(dict(action=action,actor_id=actor_id,version=version+1))
    db.execute(text("SELECT set_config('erupted.juice_snapshot_writer',:permit,true)"),dict(permit=permit))
    db.flush()
    db.execute(text("SELECT set_config('erupted.juice_snapshot_writer',:permit,true)"),dict(permit=prior_permit or ''))
    return value


def eligible(identity):
    label = (' '.join([identity.product_name or '', identity.item_name or '',
                       identity.variation_name or '', identity.sku or ''])).casefold()
    return 'juice head' in label and not any(term in label for term in ('flex', 'disposable', 'pouch', 'device')) and not identity.square_is_deleted


def candidates(db):
    from app.config import settings
    from app.purchasing_v4 import controls
    stream=db.scalar(select(Vendor).where(Vendor.square_vendor_id==settings.purchasing_streamline_square_vendor_id))
    if not stream:raise RunoutError('Configure the Streamline vendor first')
    c=db.connection()
    if not c.scalar(text("SELECT to_regclass('purchasing_v4.control_head')")):
        raise RunoutError('Purchasing V4 supplier configuration is unavailable')
    refs=c.execute(text("""SELECT vr.square_variation_id,vr.variation_id::text,sr.supplier_id::text
        FROM purchasing_v4.variation_reference vr CROSS JOIN purchasing_v4.supplier_reference sr
        WHERE sr.legacy_vendor_id=:vendor AND sr.source_namespace=vr.source_namespace"""),
        {'vendor':stream.id}).all()
    by_vid={}
    for vid,internal,supplier in refs:by_vid.setdefault(vid,set()).add((internal,supplier))
    products={}
    for item in db.scalars(select(OrderingCatalogIdentity)):
        if not eligible(item):continue
        links=by_vid.get(item.square_variation_id,set())
        big=db.scalar(select(Vendor).where(Vendor.square_vendor_id==settings.purchasing_big_square_vendor_id))
        costs=list(db.scalars(select(VendorSkuConfig.unit_cost).where(
            VendorSkuConfig.vendor_id==big.id,VendorSkuConfig.square_variation_id==item.square_variation_id,
            VendorSkuConfig.active.is_(True)))) if big else []
        data=dict(product=item.product_name or item.item_name,sku=item.sku,offer=None,streamline_cost=None,
            big_cost=str(costs[0]) if len(costs)==1 and costs[0] is not None else None)
        if len(links)==1:
            internal,supplier=next(iter(links))
            head=controls.heads(c,{('OFFER',internal+':'+supplier)}).get(('OFFER',internal+':'+supplier))
            offer=controls.live(head)
            if offer and offer['approved'] and offer.get('expected_unit_cost') is not None and offer.get('pack_size') is not None:
                data.update(offer=dict(variation_id=internal,supplier_id=supplier,payload=offer),
                    streamline_cost=offer['expected_unit_cost'])
        products[item.square_variation_id]=data
    return products


def active(config):
    return bool(config and config['state'] in ('ACTIVE', 'COMPLETE'))


def facts(db, config, before=None):
    query = select(ConsignmentSaleFact).where(
        ConsignmentSaleFact.square_variation_id.in_(config['items']),
        ConsignmentSaleFact.transacted_at >= datetime.fromisoformat(config['snapshot_at']))
    if before is not None:
        query = query.where(ConsignmentSaleFact.transacted_at < before)
    return list(db.scalars(query.order_by(ConsignmentSaleFact.transacted_at,
        ConsignmentSaleFact.square_order_id, ConsignmentSaleFact.square_line_item_uid, ConsignmentSaleFact.id)))


def fingerprint(fact):
    return token({k: str(getattr(fact, k, None)) for k in (
        'square_order_id', 'square_line_item_uid', 'square_variation_id',
        'transacted_at', 'quantity_sold', 'currency', 'gross_sales_amount',
        'discount_amount', 'net_sales_amount', 'tax_amount', 'square_location_id')})


def accepted(db, config):
    result = {}
    for run in config.get('runs', []):
        for rid in run['report_ids']:
            report = db.get(FundingReport, rid)
            if report is None or report.status in ('DRAFT', 'VOIDED'):
                raise RunoutError('Accepted snapshot report missing or voided; manual review required')
            for row in report.finalized_snapshot['rows']:
                result.setdefault(row['fact_id'], []).append({**deepcopy(row),'accepted_snapshot':True})
    return result


def card_cost(db, config, fact):
    # Effective-dated Streamline accounting costs survive mutable catalog changes.
    from app.models import VendorVariationCost
    costs = list(db.scalars(select(VendorVariationCost.unit_cost).where(
        VendorVariationCost.vendor_id == config['streamline_vendor_id'],
        VendorVariationCost.square_variation_id == fact.square_variation_id,
        VendorVariationCost.effective_start_at <= fact.transacted_at,
        ((VendorVariationCost.effective_end_at.is_(None)) |
         (VendorVariationCost.effective_end_at > fact.transacted_at)))))
    if len(costs) != 1:
        raise RunoutError('Applicable Streamline accounting cost is missing or ambiguous: ' + fact.square_variation_id)
    return number(costs[0], cost=True)


def preview(db, *, cutoff=None):
    config = configuration(db)
    if not active(config):
        return None
    cutoff = utc(datetime.fromisoformat(cutoff)) if isinstance(cutoff, str) else utc(cutoff or now())
    start = utc(datetime.fromisoformat(config['last_cutoff']))
    if cutoff < start or cutoff > now():
        raise RunoutError('Cutoff must be at or after the last accepted cutoff and no later than now')
    if config['state']=='COMPLETE':
        cutoff=start
    saved = accepted(db, config)
    errors = []
    for f in facts(db, config, start):
        rows = saved.get(f.id)
        if not rows or any(r['source_digest'] != fingerprint(f) for r in rows):
            errors.append('Late or changed previously accepted Square sale #' + str(f.id) + ': manual review required')
    from app.models import PurchasingSaleCorrection
    correction = db.scalar(select(PurchasingSaleCorrection.square_order_id).where(
        PurchasingSaleCorrection.variation_id.in_(config['items']),
        PurchasingSaleCorrection.reason != 'SOURCE_RESTORED').limit(1))
    if correction:
        errors.append('Square source correction requires manual review')
    locations = list(db.scalars(select(Store.square_location_id).where(Store.active.is_(True))))
    if set(locations) != set(config['locations']) or not all(locations):
        errors.append('Company Square locations changed; manual review required')
    if cutoff > start and not sales_coverage_for(db, start_at=start, end_at=cutoff,
            location_ids=locations, as_of=now()):
        errors.append('Incomplete Square sales coverage through the requested cutoff')
    remaining = {vid: number(item['remaining_quantity']) for vid, item in config['items'].items()}
    rows = []; running = {}; rounded = {}
    for f in facts(db, config, cutoff):
        if utc(f.transacted_at) < start:
            continue
        if f.square_location_id not in locations or f.attribution_status == 'EXCLUDED':
            errors.append('Excluded or unmapped snapshot sale #' + str(f.id) + ': manual review required')
            continue
        try:
            qty = number(f.quantity_sold)
            if f.currency != 'USD':
                raise RunoutError('Snapshot sales must use USD')
            vid = f.square_variation_id
            big = min(qty, remaining[vid])
            remaining[vid] -= big
            big_cost = number(config['items'][vid]['big_cost'], cost=True)
            for adjustment in config.get('cost_adjustments', []):
                if adjustment['variation_id'] == vid:
                    big_cost = number(adjustment['unit_cost'], cost=True)
            for category, units in (('BIG', big), ('CREDIT_CARD_POOL', qty - big)):
                if units == 0:
                    continue
                cost = big_cost if category == 'BIG' else card_cost(db, config, f)
                key=(vid,category,str(cost))
                running[key]=running.get(key,Decimal(0))+units*cost
                total=running[key].quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
                amount=total-rounded.get(key,Decimal(0));rounded[key]=total
                rows.append(dict(fact_id=f.id, variation_id=vid, sku=config['items'][vid]['sku'],
                    product=config['items'][vid]['product'], category=category, quantity=str(units),
                    unit_cost=str(cost), cogs=str(amount), gross_cogs=str(amount), is_return=False,
                    store_id=f.store_id, business_date=str(f.business_date),
                    source_version=f.source_order_version, updated_at=f.updated_at.isoformat(),
                    source_digest=fingerprint(f), snapshot_id=config['id'],
                    classification_source='FIXED_CONSIGNMENT_SNAPSHOT',
                    cost_source='IMMUTABLE_BIG_SNAPSHOT' if category == 'BIG' else 'EFFECTIVE_STREAMLINE_COST'))
        except RunoutError as exc:
            errors.append(str(exc))
    ids = {r['fact_id'] for r in rows}
    claimed = db.scalar(select(FundingReport.id).join(FundingReportFactLink,
        FundingReportFactLink.report_id == FundingReport.id).where(
        FundingReport.status.not_in(('DRAFT', 'VOIDED')),
        FundingReportFactLink.sale_fact_id.in_(ids)).limit(1))
    old_claim = db.scalar(select(ConsignmentReport.id).join(ConsignmentReportFactLink,
        ConsignmentReportFactLink.report_id == ConsignmentReport.id).where(
        ConsignmentReport.status.in_(('FINALIZED', 'EMAILED')),
        ConsignmentReportFactLink.sale_fact_id.in_(ids)).limit(1))
    if claimed or old_claim:
        errors.append('Sales already claimed by another finalized report; manual review required')
    totals = {c: str(sum((Decimal(r['cogs']) for r in rows if r['category'] == c), Decimal(0)))
        for c in ('BIG', 'CREDIT_CARD_POOL')}
    result = dict(snapshot_id=config['id'], version=config['version'], start=start.isoformat(),
        cutoff=cutoff.isoformat(), rows=rows, remaining={k:str(v) for k,v in remaining.items()},
        totals=totals, errors=sorted(set(errors)),
        eligible_units=str(sum((Decimal(r['quantity']) for r in rows), Decimal(0))))
    result['token'] = token(result)
    return result


def accept(db, *, actor_id, version, cutoff, preview_token, request_key, reason):
    from app.services.purchasing_session_service import authorize
    authorize(db, actor_id)
    from app.services.purchasing_payments_service import account_map
    locked(db)
    config = configuration(db)
    if not active(config) or not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 128:
        raise RunoutError('Active snapshot and stable acceptance identity required')
    intent = dict(cutoff=utc(datetime.fromisoformat(cutoff)).isoformat(), token=preview_token)
    for run in config.get('runs', []):
        if run['request_key'] == request_key:
            if run['intent'] != intent or run['actor_id'] != actor_id:
                raise RunoutError('Acceptance identity already used for a different run')
            from app.services.purchasing_session_service import authorize
            authorize(db, actor_id)
            return config
    db.execute(select(ConsignmentSaleFact.id).where(
        ConsignmentSaleFact.square_variation_id.in_(config['items']),
        ConsignmentSaleFact.transacted_at>=datetime.fromisoformat(config['snapshot_at']),
        ConsignmentSaleFact.transacted_at<datetime.fromisoformat(cutoff)).order_by(ConsignmentSaleFact.id).with_for_update()).all()
    current = preview(db, cutoff=cutoff)
    if current['errors']:
        raise RunoutError('; '.join(current['errors']))
    if current['token'] != preview_token or config['version'] != version:
        raise RunoutError('Snapshot or Square sales changed; refresh the allocation preview')
    if utc(datetime.fromisoformat(current['cutoff'])) == utc(datetime.fromisoformat(config['last_cutoff'])):
        return config
    accounts, _ = account_map(db)
    if not accounts.get('big') or not accounts.get('card1'):
        raise RunoutError('Configure the Big and credit-card accounts')
    run = dict(request_key=request_key, intent=intent, actor_id=actor_id,
        start=current['start'], cutoff=current['cutoff'], report_ids=[],
        totals=current['totals'], eligible_units=current['eligible_units'])
    for category, role in (('BIG', 'big'), ('CREDIT_CARD_POOL', 'card1')):
        rows = [r for r in current['rows'] if r['category'] == category]
        if not rows:
            continue
        account = accounts[role]
        qty = sum((Decimal(r['quantity']) for r in rows), Decimal(0))
        data = dict(report_mode='COMBINED_POOL' if role == 'card1' else 'ACCOUNT_COGS',
            category=category, rows=rows, basis='GROSS_SNAPSHOT_SALES',
            all_vendors=role=='card1',detected_sale_units=str(qty),detected_return_units='0',
            known_cogs=current['totals'][category],calculated_cogs=current['totals'][category],
            historical_limitations=[],issues=[],historical_cogs_complete=True,allocation_error=None)
        report = FundingReport(account_id=account.id, vendor_id=account.vendor_id,
            report_number='JUICE-SNAPSHOT-' + uuid4().hex,
            account_name_snapshot=account.display_name, account_type_snapshot=account.account_type,
            sales_start_date=datetime.fromisoformat(current['start']).astimezone(BUSINESS_TIMEZONE).date(),
            sales_end_date=(datetime.fromisoformat(current['cutoff'])-timedelta(microseconds=1)).astimezone(BUSINESS_TIMEZONE).date(),
            status='FINALIZED', units_sold=qty, units_returned=0, net_units=qty,
            calculated_cogs=Decimal(current['totals'][category]),
            warning_summary=dict(juice_snapshot=dict(id=config['id'], start=run['start'],
                cutoff=run['cutoff']), sales_classification=data),
            finalized_snapshot=dict(rows=rows, snapshot_id=config['id'], start=run['start'], cutoff=run['cutoff']),
            finalized_at=now(), finalized_by_principal_id=actor_id, created_by_principal_id=actor_id)
        db.add(report); db.flush()
        for row in rows:
            units = Decimal(row['quantity'])
            line = FundingReportLine(report_id=report.id, normalized_sku=row['sku'] or row['variation_id'],
                sku_snapshot=row['sku'] or '', square_variation_id=row['variation_id'],
                product_name_snapshot=row['product'], store_id=row['store_id'],
                units_sold=units, units_returned=0, net_units=units,
                unit_cost_snapshot=Decimal(row['unit_cost']), extended_cogs=Decimal(row['cogs']),
                mapping_effective_date_snapshot=report.sales_start_date, source_transaction_count=1)
            db.add(line); db.flush()
            db.add(FundingReportFactLink(report_id=report.id, report_line_id=line.id,
                sale_fact_id=row['fact_id'], allocated_quantity=units,
                cogs_amount_snapshot=Decimal(row['cogs'])))
        run['report_ids'].append(report.id)
    for vid, qty in current['remaining'].items():
        config['items'][vid]['remaining_quantity'] = qty
    config['last_cutoff'] = current['cutoff']
    config['runs'].append(run)
    if all(number(i['remaining_quantity']) == 0 for i in config['items'].values()):
        config['state'] = 'COMPLETE'
        config.setdefault('completed_at', now().isoformat())
    return write(db, config, actor_id=actor_id, version=version, action='ACCEPTED', reason=reason)


def prepare(db, *, actor_id, version, last_pre_switch_batch_id, gateway=None):
    from app.services.purchasing_session_service import authorize
    authorize(db, actor_id)
    from app.config import settings
    from app.models import PurchasingPaymentBatch
    from app.services.v2_ordering_square_gateway import SquareOrderingReadGateway
    locked(db)
    previous = configuration(db)
    if previous and previous['state'] != 'PENDING':
        raise RunoutError('Approved snapshot is immutable')
    batch = db.get(PurchasingPaymentBatch, last_pre_switch_batch_id)
    latest = db.scalar(select(PurchasingPaymentBatch).order_by(PurchasingPaymentBatch.sales_end.desc(),
        PurchasingPaymentBatch.revision.desc()).limit(1))
    if batch is None or latest is None or batch.id != latest.id:
        raise RunoutError('Accept the last pre-switch Monday week first and select its latest batch')
    big = db.scalar(select(Vendor).where(Vendor.square_vendor_id == settings.purchasing_big_square_vendor_id))
    stream = db.scalar(select(Vendor).where(Vendor.square_vendor_id == settings.purchasing_streamline_square_vendor_id))
    if not big or not stream or big.id == stream.id:
        raise RunoutError('Configure distinct Big and Streamline vendors')
    identities = {i.square_variation_id:i for i in db.scalars(select(OrderingCatalogIdentity)) if eligible(i)}
    if not identities:
        raise RunoutError('No eligible Juice Head E-Liquid variations; Flex Freeze is excluded')
    stores = list(db.scalars(select(Store).where(Store.active.is_(True))))
    locations = [s.square_location_id for s in stores]
    if not locations or not all(locations) or len(set(locations)) != len(locations):
        raise RunoutError('Known unique company Square locations required')
    counts = (gateway or SquareOrderingReadGateway()).fetch_current_inventory_counts(
        location_ids=locations, variation_ids=list(identities), preserve_partial=True).counts
    stamp = now()
    if datetime.combine(batch.sales_end+timedelta(days=1), time.min, BUSINESS_TIMEZONE).astimezone(timezone.utc) > stamp:
        raise RunoutError('The pre-switch Monday week must have ended before the snapshot')
    items = {}
    for vid, identity in identities.items():
        costs = list(db.scalars(select(VendorSkuConfig.unit_cost).where(
            VendorSkuConfig.vendor_id == big.id, VendorSkuConfig.square_variation_id == vid,
            VendorSkuConfig.active.is_(True))))
        if len(costs) != 1:
            raise RunoutError('Known unambiguous Big unit COGS required: ' + vid)
        quantity = Decimal(0)
        for loc in locations:
            count = counts.get((loc, vid))
            if count is None or count.quantity is None:
                raise RunoutError('Square quantity unknown: ' + vid)
            quantity += number(count.quantity)
        items[vid] = dict(product=identity.product_name or identity.item_name,
            sku=identity.sku, opening_quantity=str(quantity), remaining_quantity=str(quantity),
            big_cost=str(number(costs[0], cost=True)), snapshot_at=stamp.isoformat())
    # Preserve the exact shared accounting result for every existing affected
    # sale/return, including unfinalized historical reports, before local defaults change.
    from app.services import purchasing_sales_finance_service as finance
    from app.models import ConsignmentReturnFact
    sale_facts = list(db.scalars(select(ConsignmentSaleFact).where(
        ConsignmentSaleFact.square_variation_id.in_(items), ConsignmentSaleFact.transacted_at < stamp)))
    return_facts = list(db.scalars(select(ConsignmentReturnFact).where(
        ConsignmentReturnFact.square_variation_id.in_(items), ConsignmentReturnFact.returned_at < stamp)))
    days = [f.business_date for f in sale_facts + return_facts]
    historical = {}
    if days:
        basis = finance.calculate(db, start_date=min(days), end_date=stamp.astimezone(BUSINESS_TIMEZONE).date(), include_returns=True)
        issues = [r for r in basis['issues'] if r['variation_id'] in items]
        if issues:
            raise RunoutError('Resolve affected historical cost or attribution exceptions before snapshot')
        for row in basis['rows']:
            if row['variation_id'] in items:
                historical[('R' if row['is_return'] else 'S')+str(row['fact_id'])] = row
    value = dict(id=str(uuid4()), state='PENDING', snapshot_at=stamp.isoformat(),
        last_cutoff=stamp.isoformat(), last_pre_switch_batch_id=batch.id,
        big_vendor_id=big.id, streamline_vendor_id=stream.id, items=items,
        locations=locations, historical=historical, runs=[], cost_adjustments=[])
    value['baseline_token'] = token(value)
    return write(db, value, actor_id=actor_id, version=version,
        action='PREPARED', reason='Company-wide Square quantity and independent Big COGS snapshot')


def approve(db, *, actor_id, version, baseline_token, inventory_verified, reason):
    from app.services.purchasing_session_service import authorize
    authorize(db, actor_id)
    locked(db); config = configuration(db)
    if not config or config['state'] != 'PENDING' or config['baseline_token'] != baseline_token:
        raise RunoutError('Review the current pending snapshot')
    if inventory_verified is not True or not reason.strip():
        raise RunoutError('Owner inventory verification and approval reason required')
    config.update(state='APPROVED', approved_at=now().isoformat(), approved_by=actor_id)
    return write(db, config, actor_id=actor_id, version=version, action='APPROVED', reason=reason)


def activate(db, *, actor_id, version, baseline_token, items, card_account_id, reason, gateway=None):
    from app.services.purchasing_session_service import authorize
    authorize(db, actor_id)
    from app.purchasing_v4 import controls
    from app.models import FundingAccount, PaymentMethod, VendorVariationCost
    from app.services.v2_ordering_square_gateway import SquareOrderingReadGateway
    locked(db); config = configuration(db)
    if not config or config['state'] != 'APPROVED' or config['baseline_token'] != baseline_token:
        raise RunoutError('Approve the immutable snapshot before switching purchasing')
    if set(items) != set(config['items']) or not reason.strip():
        raise RunoutError('Supply every approved Streamline offer and accounting cost')
    account = db.get(FundingAccount, card_account_id)
    method = db.get(PaymentMethod, account.payment_method_id) if account else None
    if not account or not account.is_active or account.account_type != 'CREDIT_CARD' or not method or not method.is_active or method.category != 'CREDIT_CARD':
        raise RunoutError('Choose an active credit-card account for future Streamline orders')
    stream = db.get(Vendor, config['streamline_vendor_id'])
    remote = (gateway or SquareOrderingReadGateway()).fetch_product_metadata(list(items))
    available = candidates(db)
    changes = []
    stamp = datetime.fromisoformat(config['snapshot_at'])
    for vid, request in items.items():
        product = remote.get(vid)
        if not product or set(product.vendor_ids) != {stream.square_vendor_id}:
            raise RunoutError('Verify the external Square supplier switch to Streamline first: ' + vid)
        offer = available[vid]['offer']
        if not offer or request.get('offer') != offer:
            raise RunoutError('Current approved Streamline purchasing offer required: ' + vid)
        from app.purchasing_v4.worksheets import complete_supplier_offer
        supplier = controls.live(controls.heads(db.connection(), {('SUPPLIER', offer['supplier_id'])}).get(('SUPPLIER', offer['supplier_id'])))
        if not supplier or not supplier['active'] or not complete_supplier_offer(dict(offer['payload'], use_vendor_sku=supplier['use_vendor_sku'])):
            raise RunoutError('Complete and approve the Streamline purchasing price, pack and vendor SKU')
        cost = number(request['streamline_cost'], cost=True)
        internal = offer['variation_id']
        head = controls.heads(db.connection(), {('ASSIGNMENT', internal)}).get(('ASSIGNMENT', internal))
        changes.append(dict(kind='ASSIGNMENT', key=internal, expected_version=head['version'] if head else 0,
            value=dict(variation_id=internal, supplier_id=offer['supplier_id'])))
        mappings = list(db.scalars(select(VendorSkuConfig).where(VendorSkuConfig.square_variation_id == vid)))
        for mapping in mappings:
            mapping.is_default_vendor = False
        db.flush()  # Persist default demotions before the immediate unique index sees a promotion.
        stream_mappings = [m for m in mappings if m.vendor_id == stream.id and m.active]
        if len(stream_mappings) > 1:
            raise RunoutError('Ambiguous Streamline local mapping: ' + vid)
        if stream_mappings:
            mapping = stream_mappings[0]
            mapping.unit_cost = cost; mapping.is_default_vendor = True
        else:
            db.add(VendorSkuConfig(vendor_id=stream.id, square_variation_id=vid,
                sku=offer['payload'].get('vendor_sku') or config['items'][vid]['sku'] or vid,
                unit_cost=cost, active=True, is_default_vendor=True))
        for old in db.scalars(select(VendorVariationCost).where(
                VendorVariationCost.square_variation_id == vid, VendorVariationCost.vendor_id == stream.id)):
            if utc(old.effective_start_at) >= stamp:
                raise RunoutError('Conflicting effective Streamline cost; review before switching')
            if old.effective_end_at is None or utc(old.effective_end_at) > stamp:
                old.effective_end_at = stamp
        db.add(VendorVariationCost(vendor_id=stream.id, square_variation_id=vid,
            unit_cost=cost, effective_start_at=stamp, source='OWNER',
            notes='Approved Juice Head snapshot supplier switch', created_by_principal_id=actor_id))
    from app.models import VendorVariationAssignment
    for vid in items:
        for assignment in db.scalars(select(VendorVariationAssignment).where(
                VendorVariationAssignment.square_variation_id==vid)):
            if utc(assignment.effective_start_at)>=stamp:
                raise RunoutError('Conflicting effective supplier assignment; review before switching')
            if assignment.effective_end_at is None or utc(assignment.effective_end_at)>stamp:
                assignment.effective_end_at=stamp
        db.add(VendorVariationAssignment(vendor_id=stream.id,square_variation_id=vid,
            is_consignment=False,effective_start_at=stamp,source='OWNER',
            notes='Juice Head switched to Streamline credit-card purchasing',
            created_by_principal_id=actor_id))
    for offset in range(0, len(changes), 100):
        controls.apply(db.connection(), actor_id=actor_id, command_id=str(uuid4()), reason=reason, changes=changes[offset:offset+100])
    config.update(state='ACTIVE', activated_at=now().isoformat(), card_account_id=account.id)
    if all(number(i['remaining_quantity']) == 0 for i in config['items'].values()):
        config.update(state='COMPLETE', completed_at=now().isoformat())
    return write(db, config, actor_id=actor_id, version=version, action='SWITCHED', reason=reason)


def adjust_cost(db, *, actor_id, version, variation_id, unit_cost, reason):
    from app.services.purchasing_session_service import authorize
    authorize(db, actor_id)
    locked(db); config = configuration(db)
    if not config or config['state'] == 'PENDING' or variation_id not in config['items'] or not reason.strip():
        raise RunoutError('Approved snapshot, variation and explicit correction reason required')
    config['cost_adjustments'].append(dict(variation_id=variation_id,
        unit_cost=str(number(unit_cost, cost=True)), reason=reason, approved_by=actor_id,
        approved_at=now().isoformat(), effective_after_cutoff=config['last_cutoff']))
    return write(db, config, actor_id=actor_id, version=version, action='COST_ADJUSTMENT', reason=reason)


def overlay(db, basis):
    """Shared reporting projection only; never chooses a purchasing supplier."""
    config = configuration(db)
    if not active(config):
        return basis
    start = datetime.fromisoformat(config['snapshot_at'])
    end = datetime.combine(datetime.fromisoformat(basis['end_date']).date()+timedelta(days=1),
        time.min, BUSINESS_TIMEZONE).astimezone(timezone.utc)
    saved = accepted(db, config)
    pending = preview(db, cutoff=min(max(end, datetime.fromisoformat(config['last_cutoff'])), now()))
    for row in pending['rows']:
        saved.setdefault(row['fact_id'], []).append(row)
    rows = []; issues = []; excluded = list(basis['excluded'])
    for row in basis['rows'] + basis['issues']:
        if row['variation_id'] not in config['items']:
            (issues if 'message' in row else rows).append(row); continue
        if row['is_return']:
            old = config['historical'].get('R'+str(row['fact_id']))
            if old:
                rows.append(deepcopy(old))
            else:
                excluded.append(dict(fact_id=row['fact_id'], is_return=True,
                    reason='Snapshot uses gross sales; return requires manual review, no automatic balance restoration'))
            continue
        f = db.get(ConsignmentSaleFact, row['fact_id'])
        if utc(f.transacted_at) < utc(start):
            old = config['historical'].get('S'+str(f.id))
            if old:
                rows.append(deepcopy(old))
            else:
                issues.append({**row, 'affected_roles':['big','streamline','card1','card2'],
                    'message':'Previously unseen historical Juice Head sale requires manual review'})
        else:
            if config['state']=='COMPLETE' and utc(f.transacted_at)>=utc(datetime.fromisoformat(config['last_cutoff'])):
                cost=card_cost(db,config,f);qty=number(f.quantity_sold)
                amount=(qty*cost).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
                rows.append({**row,'category':'CREDIT_CARD_POOL','classification_source':'STREAMLINE_CREDIT_CARD_PURCHASE',
                    'unit_cost':str(cost),'cost_source':'EFFECTIVE_STREAMLINE_COST',
                    'cogs':str(amount),'gross_cogs':str(amount)})
                continue
            parts = saved.get(f.id, [])
            if parts:
                rows.extend(deepcopy(parts))
            elif number(f.quantity_sold) != 0:
                issues.append({**row, 'affected_roles':['big','streamline','card1','card2'],
                    'message':'Snapshot sale is not allocated; refresh or request manual review'})
    basis['rows'] = rows; basis['issues'] = issues; basis['excluded'] = excluded
    basis['totals'] = {c:str(sum((Decimal(r['cogs']) for r in rows if r['category']==c), Decimal(0)).quantize(Decimal('.01')))
        for c in ('BIG','STREAMLINE','CREDIT_CARD_POOL')}
    basis['historical_cogs_complete'] = not issues and not basis['historical_limitations']
    basis['juice_snapshot'] = dict(id=config['id'], pending=pending)
    return basis


def streamline_credit_active(config, as_of=None):
    return active(config) and (as_of is None or
        utc(as_of) >= utc(datetime.fromisoformat(config['activated_at'])))


def managed_order(db, order):
    config = configuration(db)
    if not active(config) or utc(order.ordered_at or order.submitted_at or order.created_at) < utc(datetime.fromisoformat(config['activated_at'])):
        return None
    if order.vendor_id == config['streamline_vendor_id']:
        return config
    vids = set(db.scalars(select(PurchaseOrderLine.variation_id).where(
        PurchaseOrderLine.purchase_order_id == order.id, PurchaseOrderLine.removed.is_(False))))
    return config if vids & set(config['items']) else None


def assert_supplier(db, variation_ids, vendor_id):
    config = configuration(db)
    selected=set(variation_ids)
    if active(config) and selected & set(config['items']):
        if vendor_id != config['streamline_vendor_id']:
            raise RunoutError('Juice Head purchasing now uses Streamline exclusively')
        # Every new Streamline line shares the selected card treatment.


def card_classification(db, order, classification):
    from app.models import FundingAccount, PaymentMethod, VendorPaymentClassification
    config = managed_order(db, order)
    if not config:
        return classification
    vids=set(db.scalars(select(PurchaseOrderLine.variation_id).where(
        PurchaseOrderLine.purchase_order_id==order.id,PurchaseOrderLine.removed.is_(False))))
    assert_supplier(db,vids,order.vendor_id)
    if order.vendor_id != config['streamline_vendor_id']:
        raise RunoutError('Juice Head purchasing now uses Streamline exclusively')
    account = db.get(FundingAccount, config['card_account_id'])
    method = db.get(PaymentMethod, account.payment_method_id) if account else None
    if not account or not account.is_active or not method or not method.is_active or method.category != 'CREDIT_CARD':
        raise RunoutError('Configure the approved credit card for all new Streamline orders')
    return VendorPaymentClassification(vendor_id=order.vendor_id, payment_method_id=method.id,
        payment_category='CREDIT_CARD', payment_method_label_snapshot=method.display_name,
        is_consignment=False, effective_date=utc(order.created_at).date(), is_current=False,
        created_by_principal_id=config['approved_by'])


def assert_order_finance(db, order, financial_vendor_id, method):
    config = managed_order(db, order)
    if config:
        from app.models import FundingAccount
        account = db.get(FundingAccount, config['card_account_id'])
        if (financial_vendor_id != config['streamline_vendor_id'] or not account or
                not account.is_active or not method or not method.is_active or
                method.category != 'CREDIT_CARD' or method.id != account.payment_method_id):
            raise RunoutError('All new Streamline purchases require the approved credit-card financing; no consignment replenishment offsets')


def protect_report(report):
    if report and (report.warning_summary or {}).get('juice_snapshot'):
        raise RunoutError('Accepted snapshot allocations are immutable; use an audited manual financial adjustment')


def block_separate_report(db, rows):
    if any(row.get('snapshot_id') for row in rows):
        raise RunoutError('Accept Juice Head snapshot allocations in Monday payments; do not create a second report')


def status(db):
    from app.services import v2_funding_reports_service as funding
    config = configuration(db)
    result = dict(configuration=config, preview=preview(db) if active(config) else None)
    if config:
        reports = [db.get(FundingReport, rid) for run in config['runs'] for rid in run['report_ids']]
        big_reports = [r for r in reports if r.vendor_id == config['big_vendor_id']]
        positions = [funding.report_position(db, report_id=r.id) for r in big_reports]
        result['unpaid_big_obligation'] = str(sum((p['remaining_amount'] for p in positions
            if p['remaining_amount'] is not None), Decimal(0))) if all(p['remaining_amount'] is not None for p in positions) else None
        result['accepted_runs']=[{**run,'reports':[dict(id=r.id,account_id=r.account_id,
            category=(r.warning_summary.get('sales_classification') or {}).get('category'))
            for r in [db.get(FundingReport,rid) for rid in run['report_ids']]]} for run in config['runs']]
        result['remaining_inventory_value'] = str(sum(
            (number(item['remaining_quantity'])*number(next((a['unit_cost'] for a in reversed(config['cost_adjustments'])
             if a['variation_id']==vid), item['big_cost']), cost=True) for vid,item in config['items'].items()), Decimal(0)))
    return result


def assert_legacy_period(db,vendor_id,start_date,end_date):
    config=configuration(db)
    if not active(config) or vendor_id not in (config['big_vendor_id'],config['streamline_vendor_id']):return
    start=datetime.combine(start_date,time.min,BUSINESS_TIMEZONE).astimezone(timezone.utc)
    end=datetime.combine(end_date+timedelta(days=1),time.min,BUSINESS_TIMEZONE).astimezone(timezone.utc)
    if vendor_id == config['streamline_vendor_id']:
        cutoff = max(start, utc(datetime.fromisoformat(config['activated_at'])))
        if db.scalar(select(ConsignmentSaleFact.id).where(
                ConsignmentSaleFact.vendor_id_snapshot == vendor_id,
                ConsignmentSaleFact.transacted_at >= cutoff,
                ConsignmentSaleFact.transacted_at < end).limit(1)):
            raise RunoutError('Post-switch Streamline sales belong to the credit-card pool, not a consignment statement')
    if any(utc(f.transacted_at)>=start for f in facts(db,config,end)):
        raise RunoutError('Post-switch Juice Head sales belong to snapshot acceptance and the card pool, not a separate consignment statement')


def assert_legacy_report(db,report_id):
    report=db.get(ConsignmentReport,report_id)
    if report:
        assert_legacy_period(db,report.vendor_id,utc(report.start_at).astimezone(BUSINESS_TIMEZONE).date(),
            (utc(report.end_at)-timedelta(microseconds=1)).astimezone(BUSINESS_TIMEZONE).date())

def valid_weekly_allocations(db, batch, entry, allocations):
    """Narrow extension of the existing weekly payment authorization."""
    state = batch.recommendations.get('juice_snapshot')
    if entry.role != 'big' or not state:
        return False
    config = state['configuration']
    from app.services.v2_funding_reports_service import report_position
    available = entry.actual
    expected = {}
    for run in config['runs']:
        for rid in run['report_ids']:
            report = db.get(FundingReport, rid)
            if not report or report.vendor_id != config['big_vendor_id']:
                continue
            if report.account_id != entry.account_id or report.status in ('DRAFT', 'VOIDED') or (report.warning_summary or {}).get('juice_snapshot', {}).get('id') != config['id']:
                return False
            due = report_position(db, report_id=rid)['remaining_amount']
            if due is None:
                return False
            share = min(available, max(Decimal(0), due))
            if share:
                expected[rid] = share
                available -= share
    if entry.report_id and available:
        expected[entry.report_id] = available
    return allocations == expected


def assert_purchase_prices(db, lines, vendor_id):
    config=configuration(db)
    selected=[line for line in lines if active(config) and line.variation_id in config['items']]
    if not selected:return
    assert_supplier(db,[line.variation_id for line in lines],vendor_id)
    offers=candidates(db)
    for line in selected:
        offer=offers.get(line.variation_id,{}).get('offer')
        if not offer or line.unit_cost is None or number(line.unit_cost,cost=True)!=number(offer['payload']['expected_unit_cost'],cost=True):
            raise RunoutError('Use the approved Streamline purchasing price for Juice Head; refresh Purchasing V4')
