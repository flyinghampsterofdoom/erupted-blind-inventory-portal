"""Owner-reviewed Square defaults for editable worksheets; Square stays read-only."""
from decimal import Decimal
from uuid import UUID, uuid5
from sqlalchemy import text
from . import controls, worksheets, supplier_resolution
from .identity import digest

MAX_ROWS = 500


def square_default(obj):
    if not obj or obj.get('is_deleted') or obj.get('type') != 'ITEM_VARIATION':
        return None
    data = obj.get('item_variation_data') or {}
    # The documented first entry is the default. Retail price_money is unrelated.
    if data.get('stockable') is False or data.get('stockable_conversion'):
        return None
    entries = data.get('vendor_information')
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        return None
    entry = entries[0]
    vendor = entry.get('vendor_id')
    money = entry.get('unit_cost_money') or {}
    if not isinstance(money, dict):
        return None
    amount = money.get('amount')
    if not isinstance(vendor, str) or not vendor.strip():
        return None
    if type(amount) is not int or amount < 0 or money.get('currency') != 'USD':
        return None
    code = entry.get('vendor_code')
    if code is not None and (not isinstance(code, str) or len(code) > 200):
        return None
    return dict(square_vendor_id=vendor.strip(), expected_unit_cost=format(Decimal(amount)/100, '.2f'), vendor_sku=code or None)


def preview(c, *, actor_id, session_id, row_ids, source_namespace, post=None):
    controls.owner(c, actor_id)
    if not isinstance(row_ids, list) or not 1 <= len(row_ids) <= MAX_ROWS:
        raise controls.InvalidPolicy('Select between 1 and 500 editable products')
    ids = [controls.uuid(x) for x in row_ids]
    if len(set(ids)) != len(ids):
        raise controls.InvalidPolicy('Select each product once')
    state = worksheets.snapshot(c, session_id, actor_id)
    if state['session']['state'] != 'EDITABLE':
        raise controls.Conflict('Worksheet is no longer editable')
    by_id = {r['id']: r for r in state['rows']}
    rows = []
    for rid in ids:
        row = by_id.get(rid)
        if not row or row['removed'] or row.get('sealed'):
            raise controls.InvalidPolicy('Select active, unsubmitted worksheet products')
        rows.append(row)
    refs = c.execute(text('SELECT variation_id::text,square_variation_id FROM purchasing_v4.variation_reference WHERE source_namespace=:ns AND variation_id::text=ANY(:ids)'), dict(ns=source_namespace, ids=[r['variation_id'] for r in rows])).mappings().all()
    references = {r['variation_id']: r['square_variation_id'] for r in refs}
    supplier_refs = c.execute(text('SELECT supplier_id::text,square_vendor_id FROM purchasing_v4.supplier_reference WHERE source_namespace=:ns AND square_vendor_id IS NOT NULL'), dict(ns=source_namespace)).mappings().all()
    suppliers = {r['square_vendor_id']: r['supplier_id'] for r in supplier_refs}
    squares = sorted(set(references.values()))
    objects = {}
    if post is None:
        from app.services.square_ordering_data_service import _square_post
        from app.config import settings
        def post(path, payload):
            return _square_post(path, payload, read_api_version=max(settings.square_api_version or '', '2026-07-15'))
    for start in range(0, len(squares), 100):
        response = post('/v2/catalog/batch-retrieve', dict(object_ids=squares[start:start+100], include_related_objects=False))
        if response.get('errors'):
            raise controls.InvalidPolicy('Square catalog read failed; no supplier changes saved')
        for obj in response.get('objects') or []:
            if obj.get('id') in objects:
                raise controls.InvalidPolicy('Duplicate Square product evidence')
            objects[obj.get('id')] = obj
    results = []
    for row in rows:
        square_id = references.get(row['variation_id'])
        obj = objects.get(square_id)
        observed = square_default(obj)
        option = None
        if observed and observed['square_vendor_id'] in suppliers:
            options = supplier_resolution.options(c, actor_id=actor_id, session_id=session_id, row_id=row['id'])
            option = next((s for s in options['suppliers'] if s['id'] == suppliers[observed['square_vendor_id']]), None)
        reason = None
        if not obj or type(obj.get('version')) is not int or obj['version'] < 1:
            reason = 'Square catalog version is unknown'
        elif not observed:
            reason = 'Square default vendor or USD purchase cost is unknown'
        elif option is None:
            reason = 'Square default vendor has no active local supplier identity'
        elif type(row['pack_size']) is not int or row['pack_size'] < 1:
            reason = 'Confirm a purchasing pack size before changing vendor'
        elif option['use_vendor_sku'] and not observed['vendor_sku']:
            reason = 'Square default vendor requires a vendor product code'
        result = dict(row_id=row['id'], product=row['name'], variation=row['variation'], square_variation_id=square_id, square_version=obj.get('version') if obj else None, pack_size=row['pack_size'], previous_supplier_id=row['supplier_id'], previous_unit_cost=row['unit_cost'], blocked_reason=reason)
        if reason is None:
            result.update(observed, supplier_id=option['id'], supplier_name=option['name'], expected_supplier_version=option['profile_version'], expected_offer_version=option['offer_version'], expected_assignment_version=options['assignment_version'])
        results.append(result)
    return dict(expected_version=state['session']['version'], rows=results)


def apply(c, *, actor_id, session_id, command_id, plan, source_namespace, post=None):
    controls.owner(c, actor_id)
    cid = controls.uuid(command_id)
    sid = controls.uuid(session_id)
    if not isinstance(plan, dict) or set(plan) != {'expected_version', 'rows'} or not isinstance(plan['rows'], list):
        raise controls.InvalidPolicy('Explicit reviewed Square vendor plan required')
    request = dict(session_id=sid, plan=plan)
    with c.begin_nested():
        session = c.execute(text('SELECT version,state FROM purchasing_v4.worksheet WHERE id=:sid AND owner_id=:owner FOR UPDATE'), dict(sid=sid, owner=actor_id)).mappings().one_or_none()
        if not session:
            raise controls.InvalidPolicy('Unknown owner worksheet')
        replay = worksheets.owner_receipt(c, actor_id, cid, 'SQUARE_SUPPLIER_DEFAULTS', request)
        if replay:
            return dict(replay, replayed=True)
        if session['state'] != 'EDITABLE' or session['version'] != plan['expected_version']:
            raise controls.Conflict('Worksheet changed; review Square defaults again')
        c.execute(text('SELECT pg_advisory_xact_lock(704210273)'))
        current = preview(c, actor_id=actor_id, session_id=sid, row_ids=[r['row_id'] for r in plan['rows']], source_namespace=source_namespace, post=post)
        if current != plan:
            raise controls.Conflict('Square defaults or supplier setup changed; review the current values')
        if any(r['blocked_reason'] for r in current['rows']):
            raise controls.InvalidPolicy('Resolve unknown vendor, cost or pack values before applying this selection')
        version = session['version']
        for row in current['rows']:
            vid = supplier_resolution.row_for_owner(c, actor_id, sid, row['row_id'])['variation_id']
            key = vid + ':' + row['supplier_id']
            value = dict(variation_id=vid, supplier_id=row['supplier_id'], approved=True, pack_size=row['pack_size'], expected_unit_cost=row['expected_unit_cost'], vendor_sku=row['vendor_sku'], cost_provenance='Owner confirmed Square default purchase cost; object '+row['square_variation_id']+' version '+str(row['square_version']))
            # Explicit owner correction of expected purchasing prices only. Public
            # VendorSkuConfig and historical purchase order lines are untouched.
            controls.apply(c, actor_id=actor_id, command_id=str(uuid5(UUID(cid), 'square-offer:'+row['row_id'])), reason='Owner confirmed Square vendor and purchase cost for worksheet '+sid, changes=[dict(kind='OFFER', key=key, expected_version=row['expected_offer_version'], value=value)])
            result = supplier_resolution.resolve(c, actor_id=actor_id, session_id=sid, command_id=str(uuid5(UUID(cid), 'square-row:'+row['row_id'])), expected_version=version, row_id=row['row_id'], supplier_id=row['supplier_id'], expected_offer_version=row['expected_offer_version']+1, expected_supplier_version=row['expected_supplier_version'], expected_assignment_version=row['expected_assignment_version'], scope='default', value=None, preserve_quantities=True)
            version = result['version']
        result = dict(command_id=cid, version=version, changed=len(current['rows']), plan_digest=digest(plan), replayed=False)
        worksheets.record_owner_receipt(c, actor_id, cid, 'SQUARE_SUPPLIER_DEFAULTS', request, result)
        return result
