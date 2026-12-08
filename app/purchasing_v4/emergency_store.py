"""Minimal Emergency Stock persistence and finite evaluation; no external effects."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4
from sqlalchemy import text
from . import controls
from .isolation import require_isolated, require_isolated_url, readonly_snapshot
from .emergency import carrying_scope, evaluate_product, ALGORITHM_VERSION
from .calculation_source import load_snapshot
from .policy_projection import project_rows

LOCK = 704217031
SCHEMA = """
CREATE TABLE IF NOT EXISTS purchasing_v4.emergency_run (
 id integer PRIMARY KEY CHECK(id=1), status text NOT NULL DEFAULT 'IDLE',
 run_id uuid, trigger text CHECK(trigger IN ('MANUAL','SCHEDULED')),
 actor_id bigint, started_at timestamptz, completed_at timestamptz,
 last_success timestamptz, published_at timestamptz, published_id uuid,
 progress integer NOT NULL DEFAULT 0, total integer NOT NULL DEFAULT 0,
 error text, evidence jsonb NOT NULL DEFAULT '{}'::jsonb);
INSERT INTO purchasing_v4.emergency_run(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS purchasing_v4.emergency_result (
 product_key text PRIMARY KEY, payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS purchasing_v4.emergency_ignore (
 variation_id uuid PRIMARY KEY, mode text CHECK(mode IN ('TEMPORARY','INDEFINITE')),
 expires_at timestamptz, updated_by bigint NOT NULL REFERENCES public.principals(id),
 updated_at timestamptz NOT NULL DEFAULT now(), version integer NOT NULL CHECK(version>0),
 CHECK (CASE WHEN mode IS NULL THEN expires_at IS NULL
        WHEN mode='TEMPORARY' THEN expires_at IS NOT NULL ELSE expires_at IS NULL END));
"""


def install(connection):
    """Explicit disposable-only qualification. Never called on startup."""
    require_isolated_url(connection.engine.url)
    require_isolated(connection)
    connection.exec_driver_sql(SCHEMA)


def require_tables(connection):
    if not connection.scalar(text("SELECT to_regclass('purchasing_v4.emergency_run')")):
        raise controls.InvalidPolicy('Emergency Stock has not been installed for this environment')


def status(engine):
    with engine.connect() as c:
        require_tables(c)
        row = dict(c.execute(text('SELECT * FROM purchasing_v4.emergency_run WHERE id=1')).mappings().one())
        # A crashed process releases its session lock; do not clear anybody's lock.
        if row['status'] == 'RUNNING':
            acquired = c.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': LOCK})
            if acquired:
                try:
                    # The worker may have committed and released its lock after
                    # the first SELECT. Re-read before calling it interrupted.
                    row=dict(c.execute(text('SELECT * FROM purchasing_v4.emergency_run WHERE id=1')).mappings().one())
                    if row['status']=='RUNNING':
                        row.update(status='INTERRUPTED', error='Previous check was interrupted. Run the check again; saved results are retained.')
                finally:
                    c.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': LOCK})
        return row


def catalog(connection, namespace):
    sql = """SELECT c.square_variation_id,c.sku,c.item_name,c.variation_name,c.catalog_attributes,
      r.variation_id::text AS variation_id, c.last_seen_at,
      coalesce(a.payload->>'supplier_id','') AS vendor_id,
      coalesce(s.payload->>'name','Unassigned vendor') AS vendor,
      coalesce(b.barcodes,ARRAY[]::text[]) AS barcodes
      FROM public.ordering_catalog_identity c
      LEFT JOIN purchasing_v4.variation_reference r
       ON r.square_variation_id=c.square_variation_id AND r.source_namespace=:ns
      LEFT JOIN purchasing_v4.control_head a ON a.kind='ASSIGNMENT' AND a.record_key=r.variation_id::text
      LEFT JOIN purchasing_v4.control_head s ON s.kind='SUPPLIER' AND s.record_key=a.payload->>'supplier_id'
      LEFT JOIN (SELECT square_variation_id,array_agg(DISTINCT gtin) FILTER(WHERE gtin IS NOT NULL) AS barcodes
                 FROM public.vendor_sku_configs GROUP BY square_variation_id) b ON b.square_variation_id=c.square_variation_id
      ORDER BY c.square_variation_id"""
    result = []
    for raw in connection.execute(text(sql), {'ns': namespace}).mappings():
        row = dict(raw)
        attrs = row['catalog_attributes'] or {}
        row['barcodes'] = list(row['barcodes'])
        if attrs.get('gtin'):
            row['barcodes'].append(str(attrs['gtin']))
        row['key'] = row['variation_id'] or 'square:' + row['square_variation_id']
        row['product'] = row['item_name']
        row['variant'] = row['variation_name']
        result.append(row)
    internal=Counter(r['variation_id'] for r in result if r['variation_id'])
    squares=Counter(r['square_variation_id'] for r in result)
    unique={}
    for row in result:
        if internal[row['variation_id']]>1 or squares[row['square_variation_id']]>1:
            row.update(variation_id=None,key='square:'+row['square_variation_id'],vendor_id='',vendor='Unresolved vendor')
        unique[row['square_variation_id']]=row
    return list(unique.values())


def compute(connection, *, source_namespace, as_of, progress=lambda done,total: None):
    """One coherent source snapshot. Bounded shared-reader batches keep history in memory bounded."""
    config = controls.approved_configuration(connection)
    age = controls.evidence_age(connection)
    if config is None or age is None:
        raise controls.InvalidPolicy('An owner-approved V4 operating configuration and source age are required')
    products = catalog(connection, source_namespace)
    if not products:
        raise controls.InvalidPolicy('Catalog evidence is unavailable; previous results retained')
    stores = {str(r['id']): dict(r) for r in connection.execute(text(
        'SELECT id,name,square_location_id FROM public.stores WHERE active ORDER BY id')).mappings()}
    if not stores:
        raise controls.InvalidPolicy('Active store evidence is unavailable; previous results retained')
    listings = {(r['square_variation_id'],str(r['store_id'])):dict(r) for r in connection.execute(text(
        """SELECT i.*,r.is_complete AS complete FROM public.touchscreen_store_inventory_cache i
           JOIN public.touchscreen_sync_runs r ON r.id=i.successful_run_id
           WHERE r.status='SUCCEEDED'""")).mappings()}
    results = []
    ids = sorted({p['variation_id'] for p in products if p['variation_id']})
    by_id = {p['variation_id']:p for p in products if p['variation_id']}
    observed = []
    source_queries = 0
    for offset in range(0, len(ids), 100):
        batch = tuple(ids[offset:offset+100])
        source = load_snapshot(connection, config, as_of=as_of, max_age=age,
                               source_namespace=source_namespace, selected_variations=batch,
                               minimum_history_days=56)
        source_queries += source.data_queries
        grouped = defaultdict(list)
        for row in project_rows(connection, source.rows):
            grouped[row.variation_id].append(row)
        for vid in batch:
            product = by_id[vid]
            rows = grouped[vid]
            scope = {}
            for row in rows:
                scope[row.store_id] = carrying_scope(product['catalog_attributes'] or {},
                    stores[row.store_id]['square_location_id'], row.on_hand,
                    listings.get((product['square_variation_id'],row.store_id)),
                    as_of=as_of,max_age=age,history=row.history,attributes_verified_at=product['last_seen_at'])
                if row.on_hand.observed_at:
                    observed.append(row.on_hand.observed_at)
            meta = {k:product[k] for k in ('key','variation_id','square_variation_id','product','variant','sku','vendor','vendor_id','barcodes')}
            if set(stores) != {r.store_id for r in rows}:
                result = dict(meta, qoh=None,daily=None,days=None,pending_po=None,
                              movement={str(n):None for n in (14,28,42,56)},stores=[],emergency=False,
                              critical=False,status='Verify store inputs',action='Verify missing store inputs',algorithm_version=ALGORITHM_VERSION,issues=['MISSING_REQUIRED_STORE_INPUT'],no_reorder=False)
            else:
                result = evaluate_product(rows,config,as_of=as_of,metadata=meta,required=scope,
                                          store_names={sid:s['name'] for sid,s in stores.items()})
            results.append(result)
        progress(min(offset+100,len(ids)),len(products))
    for p in products:
        if not p['variation_id']:
            results.append(dict({k:p[k] for k in ('key','variation_id','square_variation_id','product','variant','sku','vendor','vendor_id','barcodes')},
                qoh=None,daily=None,days=None,pending_po=None,movement={str(n):None for n in (14,28,42,56)},
                stores=[],emergency=False,critical=False,status='Resolve product identity',action='Resolve the product identifier in V4',algorithm_version=ALGORITHM_VERSION,
                issues=['UNRESOLVED_VARIATION_IDENTIFIER'],no_reorder=False))
    return results, dict(configuration_digest=config.content_digest,as_of=as_of.isoformat(),
        max_source_age_seconds=age.total_seconds(),oldest_inventory=min(observed).isoformat() if observed else None,
        newest_inventory=max(observed).isoformat() if observed else None,source_queries=source_queries,
        products=len(results),emergencies=sum(r['emergency'] for r in results),
        data_issues=sum(bool(r['issues']) for r in results))


def scheduled_read_only_authority(connection):
    # Generated run/result tables are the only scheduled write scope.
    writable=connection.scalar(text("""
      SELECT EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
       WHERE n.nspname IN ('public','purchasing_v4','purchasing_evidence')
        AND c.relkind IN ('r','p') AND c.relname NOT IN ('emergency_run','emergency_result')
        AND has_table_privilege(current_user,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE'))"""))
    if writable:
        raise PermissionError('Scheduled monitoring requires a restricted login without business write authority')


def run(engine, *, source_namespace, trigger='MANUAL', actor_id=None, evaluator=compute):
    if trigger not in ('MANUAL','SCHEDULED') or trigger == 'SCHEDULED' and actor_id is not None:
        raise controls.InvalidPolicy('Explicit manual actor or scheduled system trigger required')
    with engine.connect() as lock:
        require_tables(lock)
        if trigger == 'MANUAL':
            controls.owner(lock,actor_id)
        else:
            target=getattr(engine,'_purchasing_v4_monitor_target',None)
            if target is not None:
                target.verify(lock)
            scheduled_read_only_authority(lock)
        if not lock.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key':LOCK}):
            raise controls.Conflict('An Emergency Stock check is already running')
        lock.commit()
        run_id = str(uuid4())
        started = datetime.now(timezone.utc)
        try:
            with engine.begin() as c:
                c.execute(text("""UPDATE purchasing_v4.emergency_run SET status='RUNNING',run_id=:rid,
                  trigger=:trigger,actor_id=:actor,started_at=:stamp,completed_at=NULL,error=NULL,progress=0,total=0 WHERE id=1"""),
                  dict(rid=run_id,trigger=trigger,actor=actor_id,stamp=started))
            def progress(done,total):
                with engine.begin() as c:
                    c.execute(text('UPDATE purchasing_v4.emergency_run SET progress=:done,total=:total WHERE id=1 AND run_id=:rid'),
                              dict(done=done,total=total,rid=run_id))
            with readonly_snapshot(engine) as c:
                rows,evidence = evaluator(c,source_namespace=source_namespace,as_of=started,progress=progress)
            evidence=dict(evidence,algorithm_version=ALGORITHM_VERSION)
            with engine.begin() as c:
                # Recheck numerical settings. Current eligibility/ignore are also overlaid at read time.
                config = controls.approved_configuration(c)
                if config is None or config.content_digest != evidence['configuration_digest']:
                    raise controls.Conflict('V4 settings changed during evaluation; run the check again')
                c.execute(text('DELETE FROM purchasing_v4.emergency_result'))
                if rows:
                    c.execute(text('INSERT INTO purchasing_v4.emergency_result(product_key,payload) VALUES (:key,CAST(:payload AS jsonb))'),
                              [dict(key=r['key'],payload=json.dumps(r,allow_nan=False)) for r in rows])
                c.execute(text("""UPDATE purchasing_v4.emergency_run SET status='SUCCEEDED',completed_at=now(),
                  last_success=now(),published_at=:stamp,published_id=:rid,progress=:total,total=:total,evidence=CAST(:evidence AS jsonb),error=NULL WHERE id=1"""),
                  dict(rid=run_id,stamp=started,total=len(rows),evidence=json.dumps(evidence)))
            return dict(run_id=run_id,status='SUCCEEDED',products=len(rows))
        except Exception as exc:
            with engine.begin() as c:
                # Avoid leaking database URLs, SQL parameters or provider credentials.
                error = str(exc)[:500] if isinstance(exc,(controls.InvalidPolicy,controls.Conflict)) else type(exc).__name__ + ': check failed; previous results retained'
                c.execute(text("UPDATE purchasing_v4.emergency_run SET status='FAILED',completed_at=now(),error=:error WHERE id=1"),
                          {'error':error})
            raise
        finally:
            lock.execute(text('SELECT pg_advisory_unlock(:key)'), {'key':LOCK})
            lock.commit()


def selections(value):
    if not isinstance(value,list) or not 1 <= len(value) <= 100:
        raise controls.InvalidPolicy('Select between 1 and 100 products')
    ids = [controls.uuid(v['variation_id']) for v in value]
    if len(ids) != len(set(ids)):
        raise controls.InvalidPolicy('Duplicate product selection')
    if any(type(v.get('version')) is not int or v['version'] < 0 for v in value):
        raise controls.InvalidPolicy('Product versions are required')
    return ids


def suppress(connection, *, actor_id, items, mode, expires_at=None):
    controls.owner(connection,actor_id)
    ids = selections(items)
    if mode not in ('TEMPORARY','INDEFINITE','RESTORE'):
        raise controls.InvalidPolicy('Choose a monitoring ignore action')
    expiry = None
    if mode == 'TEMPORARY':
        try:
            expiry = datetime.fromisoformat(expires_at)
        except (TypeError,ValueError):
            raise controls.InvalidPolicy('A temporary ignore requires an expiration date')
        if expiry.utcoffset() is None or expiry <= datetime.now(timezone.utc):
            raise controls.InvalidPolicy('Expiration must be an explicit future date with timezone')
    elif expires_at is not None:
        raise controls.InvalidPolicy('Only temporary ignores accept an expiration')
    connection.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key':LOCK+1})
    known = set(connection.scalars(text('SELECT variation_id::text FROM purchasing_v4.variation_reference WHERE variation_id=ANY(CAST(:ids AS uuid[]))'), {'ids':ids}))
    if set(ids) != known:
        raise controls.InvalidPolicy('Resolve product identifiers before changing monitoring')
    for item,vid in zip(items,ids):
        version = connection.scalar(text('SELECT version FROM purchasing_v4.emergency_ignore WHERE variation_id=:vid'), {'vid':vid}) or 0
        if version != item['version']:
            raise controls.Conflict('Monitoring settings changed; refresh before retrying')
        connection.execute(text("""INSERT INTO purchasing_v4.emergency_ignore(variation_id,mode,expires_at,updated_by,version)
          VALUES (:vid,:mode,:expiry,:actor,:version) ON CONFLICT(variation_id) DO UPDATE SET
          mode=excluded.mode,expires_at=excluded.expires_at,updated_by=excluded.updated_by,updated_at=now(),version=excluded.version"""),
          dict(vid=vid,mode=None if mode=='RESTORE' else mode,expiry=expiry,actor=actor_id,version=version+1))
    return dict(changed=len(ids))


def purchasing_status(connection, *, actor_id, items, command_id, no_reorder):
    ids = selections(items)
    if type(no_reorder) is not bool:
        raise controls.InvalidPolicy('Explicit purchasing eligibility required')
    controls.owner(connection,actor_id)
    command_id=controls.uuid(command_id)
    known=set(connection.scalars(text('SELECT variation_id::text FROM purchasing_v4.variation_reference WHERE variation_id=ANY(CAST(:ids AS uuid[]))'), {'ids':ids}))
    if set(ids) != known:
        raise controls.InvalidPolicy('Resolve product identifiers before changing purchasing eligibility')
    previous=connection.execute(text('SELECT actor_id,result FROM purchasing_v4.control_command WHERE id=:id'), {'id':command_id}).mappings().one_or_none()
    if previous:
        records=previous['result']['records']
        expected={vid:item['version']+1 for vid,item in zip(ids,items)}
        if (previous['actor_id'] != actor_id or {r['record_key'] for r in records} != set(ids)
                or any(r['kind'] != 'PRODUCT' or r['version'] != expected.get(r['record_key'])
                       or r['payload']['no_reorder'] is not no_reorder for r in records)):
            raise controls.Conflict('Command identity was already used for a different purchasing decision')
        return dict(previous['result'],replayed=True)
    heads = controls.heads(connection,{('PRODUCT',vid) for vid in ids})
    changes = []
    for item,vid in zip(items,ids):
        h = heads.get(('PRODUCT',vid))
        payload = controls.live(h) or dict(variation_id=vid,no_reorder=False,coverage=None)
        changes.append(dict(kind='PRODUCT',key=vid,expected_version=item['version'],
                            value=dict(payload,no_reorder=no_reorder)))
    return controls.apply(connection,actor_id=actor_id,command_id=command_id,
                          reason='Emergency Stock: owner changed purchasing eligibility',changes=changes)
