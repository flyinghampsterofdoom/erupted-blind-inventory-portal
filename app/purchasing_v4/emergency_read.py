"""Bounded read model. Current V4 eligibility and ignore expiry overlay saved results."""
import json
from sqlalchemy import text
from . import controls
from .emergency_store import require_tables
from .emergency import ALGORITHM_VERSION

SORTS = {'product':"lower(payload->>'product')",'sku':"payload->>'sku'",'vendor':"payload->>'vendor'",
         'qoh':"coalesce((payload->>'effective_qoh')::numeric,(payload->>'qoh')::numeric)",'daily':"(payload->>'daily')::numeric",
         'days':"(payload->>'days')::numeric",'pending_po':"(payload->>'pending_po')::numeric",
         'status':"payload->>'status'"}
SORTS.update({str(n):"(payload->'movement'->>'"+str(n)+"')::numeric" for n in (14,28,42,56)})
BASE = """
WITH effective AS (
 SELECT r.product_key,r.payload,
 CASE WHEN p.payload IS NOT NULL AND NOT coalesce((p.payload->>'_removed')::boolean,false)
      THEN coalesce((p.payload->>'no_reorder')::boolean,false)
      ELSE coalesce(l.status::text IN ('NO_FUTURE_REORDER','ARCHIVED'),false) END AS excluded,
 coalesce(p.version,0) AS product_version,coalesce(i.version,0) AS ignore_version,
 (i.mode='INDEFINITE' OR i.mode='TEMPORARY' AND i.expires_at>now()) IS TRUE AS ignored,
 i.mode AS ignore_mode,i.expires_at,
 (:configuration_changed OR now()>((run.evidence->>'oldest_inventory')::timestamptz +
         make_interval(secs => (run.evidence->>'max_source_age_seconds')::double precision))
   OR (run.published_at AT TIME ZONE 'America/Los_Angeles')::date
        < (now() AT TIME ZONE 'America/Los_Angeles')::date) IS TRUE AS stale
 FROM purchasing_v4.emergency_result r CROSS JOIN purchasing_v4.emergency_run run
 LEFT JOIN purchasing_v4.control_head p ON p.kind='PRODUCT' AND p.record_key=r.payload->>'variation_id'
 LEFT JOIN public.ordering_product_lifecycle l ON l.square_variation_id=r.payload->>'square_variation_id'
 LEFT JOIN purchasing_v4.emergency_ignore i ON i.variation_id::text=r.payload->>'variation_id'
 WHERE run.id=1
)
"""


def page(connection, *, search='', vendor='', store='', status='active', sort='urgency', direction='asc', offset=0, limit=100):
    require_tables(connection)
    if status not in ('active','all','ignored','no_reorder','issues') or direction not in ('asc','desc'):
        raise controls.InvalidPolicy('Unknown worksheet filter or sort')
    if sort != 'urgency' and sort not in SORTS:
        raise controls.InvalidPolicy('Unknown worksheet sort')
    if not isinstance(search,str) or len(search)>200 or type(offset) is not int or not 0<=offset<=1000000 or type(limit) is not int or not 1<=limit<=100:
        raise controls.InvalidPolicy('Bounded worksheet page required')
    if store and (not isinstance(store,str) or not store.isdecimal()):
        raise controls.InvalidPolicy('Choose an existing store')
    search=search.strip()
    config=controls.approved_configuration(connection)
    saved=connection.scalar(text("SELECT evidence->>'configuration_digest' FROM purchasing_v4.emergency_run WHERE id=1"))
    saved_algorithm=connection.scalar(text("SELECT evidence->>'algorithm_version' FROM purchasing_v4.emergency_run WHERE id=1"))
    calculation_changed=saved_algorithm!=ALGORITHM_VERSION
    changed=config is None or saved != config.content_digest or calculation_changed
    params=dict(search=search,vendor=vendor,store=store,offset=offset,limit=limit,configuration_changed=changed)
    exact=False
    if search:
        exact=connection.scalar(text(BASE+"""SELECT EXISTS(SELECT 1 FROM effective WHERE payload->>'sku'=:search
         OR payload->'barcodes' ? :search)"""),params)
    where=[]
    if vendor:
        where.append("payload->>'vendor_id'=:vendor")
    if search:
        if exact:
            where.append("(payload->>'sku'=:search OR payload->'barcodes' ? :search)")
        else:
            for i,token in enumerate(search.casefold().split()):
                params['term'+str(i)]='%'+token.replace('!','!!').replace('%','!%').replace('_','!_')+'%'
                where.append("lower(coalesce(payload->>'product','')||' '||coalesce(payload->>'variant','')) LIKE :term"+str(i)+" ESCAPE '!'")
    if status=='active':
        where.append("(payload->>'emergency')::boolean AND NOT excluded AND NOT ignored AND NOT stale")
    elif status=='ignored':
        where.append('ignored')
    elif status=='no_reorder':
        where.append('excluded')
    elif status=='issues':
        where.append("(jsonb_array_length(payload->'issues')>0 OR stale)")
    if store:
        clause="s->>'store_id'=:store"
        if status=='active':
            clause+=" AND (s->>'emergency')::boolean"
        else:
            clause+=" AND (s->>'required') IS DISTINCT FROM 'false'"
        where.append("EXISTS(SELECT 1 FROM jsonb_array_elements(payload->'stores') s WHERE "+clause+")")
    predicate=' AND '.join(where) or 'true'
    order=("(payload->>'critical')::boolean DESC,(payload->>'urgency_days')::numeric ASC NULLS LAST"
           if sort=='urgency' else SORTS[sort]+' '+direction+' NULLS LAST')
    total=connection.scalar(text(BASE+'SELECT count(*) FROM effective WHERE '+predicate),params)
    rows=[]
    for raw in connection.execute(text(BASE+'SELECT * FROM effective WHERE '+predicate+
        ' ORDER BY '+order+',product_key LIMIT :limit OFFSET :offset'),params).mappings():
        row=dict(raw['payload'])
        row.update(no_reorder=raw['excluded'],ignored=raw['ignored'],ignore_mode=raw['ignore_mode'],
                   expires_at=raw['expires_at'].isoformat() if raw['expires_at'] else None,
                   product_version=raw['product_version'],ignore_version=raw['ignore_version'],stale=raw['stale'])
        if raw['stale']:
            row['issues']=sorted(set(row['issues']+['STALE_EVALUATION']+(['CALCULATION_CHANGED'] if calculation_changed else [])))
        if raw['excluded']:
            row['status']='No Longer Ordered'
        elif raw['ignored']:
            row['status']='Ignored'
        elif raw['stale']:
            row['status']='Insufficient Data'
        row['active_emergency']=row['emergency'] and not(raw['excluded'] or raw['ignored'] or raw['stale'])
        rows.append(row)
    return dict(rows=rows,total=total,offset=offset,limit=limit,calculation_changed=calculation_changed,identifier_match=bool(exact),
                ambiguous_identifier=bool(exact and connection.scalar(text(BASE+"""SELECT count(*)>1 FROM effective
                  WHERE payload->>'sku'=:search OR payload->'barcodes' ? :search"""),params)))


def preferences(connection, owner_id):
    row=connection.execute(text("""SELECT version,value FROM purchasing_v4.worksheet_preference
      WHERE owner_id=:owner AND workspace='emergency-stock'"""),{'owner':owner_id}).mappings().one_or_none()
    return dict(row) if row else dict(version=0,value={})


def save_preferences(connection, owner_id, value, expected_version):
    if not isinstance(value,dict) or len(json.dumps(value))>20000 or set(value)-{'widths','search','vendor','store','status','sort','direction'}:
        raise controls.InvalidPolicy('Bounded worksheet preferences required')
    if type(expected_version) is not int or expected_version<0:
        raise controls.InvalidPolicy('Preference version required')
    connection.execute(text('SELECT pg_advisory_xact_lock(:owner,704214)'),{'owner':owner_id})
    current=preferences(connection,owner_id)
    if current['version']!=expected_version:
        raise controls.Conflict('Worksheet preferences changed in another window')
    connection.execute(text("""INSERT INTO purchasing_v4.worksheet_preference(owner_id,workspace,version,value)
      VALUES (:owner,'emergency-stock',:version,CAST(:value AS jsonb))
      ON CONFLICT(owner_id,workspace) DO UPDATE SET version=excluded.version,value=excluded.value"""),
      dict(owner=owner_id,version=expected_version+1,value=json.dumps(value)))
    return dict(version=expected_version+1,value=value)
