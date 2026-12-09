"""Square default vendor corrections preserve quantities, accounting and replay."""
from copy import deepcopy
from decimal import Decimal
from uuid import uuid4
import pytest
from sqlalchemy import text
from test_purchasing_v4_worksheets import sheet, ready, engine, template, reading, pytestmark
from test_purchasing_v4_controls import execute, change, profile
from app.purchasing_v4 import controls, worksheets, square_supplier_resolution as square
from app.purchasing_v4.reconciliation import public_fingerprints
from app.services.square_ordering_data_service import _first_vendor_assignment, _extract_vendor_costs

NAMESPACE = 'synthetic-fixture-source'


def test_documented_vendor_list_overrides_stale_legacy_vendor_and_retail_price():
    data = dict(vendor_information=[dict(vendor_id='STREAMLINE', unit_cost_money=dict(amount=534,currency='USD')),dict(vendor_id='BIG',unit_cost_money=dict(amount=1190,currency='USD'))], item_variation_vendor_infos=[dict(vendor_id='BIG',ordinal=0,price_money=dict(amount=1190,currency='USD'))], price_money=dict(amount=2499,currency='USD'))
    assert _first_vendor_assignment(data) == 'STREAMLINE'
    assert _extract_vendor_costs(data) == ({'STREAMLINE':Decimal('5.34'),'BIG':Decimal('11.90')},Decimal('5.34'))
    assert _first_vendor_assignment(dict(data,vendor_information=[])) == ''
    assert _extract_vendor_costs(dict(data,vendor_information=[])) == ({},None)
    assert _first_vendor_assignment(dict(data,vendor_information=[dict(unit_cost_money=dict(amount=200,currency='USD')),dict(vendor_id='BIG')])) == ''


@pytest.mark.parametrize('entry',[{},dict(vendor_id='S'),dict(vendor_id='S',unit_cost_money=dict(amount=True,currency='USD')),dict(vendor_id='S',unit_cost_money=dict(amount=-1,currency='USD')),dict(vendor_id='S',unit_cost_money=dict(amount=200,currency='CAD'))])
def test_missing_or_invalid_purchase_cost_never_uses_retail_or_another_vendor(entry):
    obj=dict(type='ITEM_VARIATION',item_variation_data=dict(price_money=dict(amount=9999,currency='USD'),vendor_information=[entry,dict(vendor_id='OTHER',unit_cost_money=dict(amount=10,currency='USD'))]))
    assert square.square_default(obj) is None
    assert square.square_default(dict(obj,is_deleted=True)) is None


def test_zero_purchase_cost_remains_known():
    assert square.square_default(dict(type='ITEM_VARIATION',item_variation_data=dict(vendor_information=[dict(vendor_id='S',unit_cost_money=dict(amount=0,currency='USD'))])))['expected_unit_cost'] == '0.00'


@pytest.fixture
def square_sheet(sheet):
    e,state=sheet;row=state['rows'][0]
    with e.connect() as c:
        ref=c.execute(text('SELECT supplier_id::text,square_vendor_id FROM purchasing_v4.supplier_reference WHERE supplier_id<>CAST(:id AS uuid) AND square_vendor_id IS NOT NULL LIMIT 1'),dict(id=row['supplier_id'])).mappings().one()
        vid=c.scalar(text('SELECT square_variation_id FROM purchasing_v4.variation_reference WHERE variation_id=CAST(:id AS uuid)'),dict(id=row['variation_id']))
    target=ref['supplier_id']
    execute(e,[change('SUPPLIER',target,dict(profile('Streamline'),supplier_id=target))])
    obj=dict(type='ITEM_VARIATION',id=vid,version=42,item_variation_data=dict(price_money=dict(amount=9999,currency='USD'),vendor_information=[dict(vendor_id=ref['square_vendor_id'],vendor_code='STREAM-001',unit_cost_money=dict(amount=534,currency='USD'))]))
    calls=[]
    def post(path,payload):
        calls.append((path,payload));assert path=='/v2/catalog/batch-retrieve';assert payload['object_ids']==[vid]
        return dict(objects=[deepcopy(obj)])
    return e,state,target,obj,post,calls


def plan_for(f):
    e,state,target,obj,post,calls=f
    with reading(e) as c:return square.preview(c,actor_id=1,session_id=state['session']['id'],row_ids=[state['rows'][0]['id']],source_namespace=NAMESPACE,post=post)


def apply_plan(f,plan,cid=None,**kwargs):
    e,state,target,obj,post,calls=f
    with e.begin() as c:return square.apply(c,actor_id=1,session_id=state['session']['id'],command_id=cid or str(uuid4()),plan=plan,source_namespace=NAMESPACE,post=kwargs.get('post',post))


def test_confirmed_square_default_creates_offer_and_updates_current_and_future_without_accounting_writes(square_sheet):
    e,state,target,obj,post,calls=square_sheet
    with reading(e) as c:before=public_fingerprints(c)
    plan=plan_for(square_sheet);assert not plan['rows'][0]['blocked_reason']
    assert plan['rows'][0]['supplier_name']=='Streamline' and plan['rows'][0]['expected_unit_cost']=='5.34'
    result=apply_plan(square_sheet,plan);assert result['changed']==1
    with reading(e) as c:
        current=worksheets.snapshot(c,state['session']['id'],1)['rows'][0]
        assert current['supplier_id']==target and current['unit_cost']=='5.34'
        assert current['packs']==state['rows'][0]['packs'] and current['touched']==state['rows'][0]['touched']
        assert current['original']==state['rows'][0]['original']
        future=worksheets.catalog_rows(c,[current['variation_id']],NAMESPACE)[0]
        assert future['supplier_id']==target and future['unit_cost']=='5.34'
        assert public_fingerprints(c)==before


def test_response_loss_replays_without_rereading_square_and_changed_intent_is_rejected(square_sheet):
    plan=plan_for(square_sheet);cid=str(uuid4());first=apply_plan(square_sheet,plan,cid)
    def forbidden(*args):pytest.fail('A completed command must replay without any Square reads')
    again=apply_plan(square_sheet,plan,cid,post=forbidden);assert again['replayed'] and again['version']==first['version']
    changed=deepcopy(plan);changed['rows'][0]['expected_unit_cost']='0.01'
    with pytest.raises(controls.Conflict):apply_plan(square_sheet,changed,cid,post=forbidden)


def test_changed_square_price_and_unavailable_cost_leave_everything_unchanged(square_sheet):
    e,state,target,obj,post,calls=square_sheet;plan=plan_for(square_sheet)
    obj['version']=43;obj['item_variation_data']['vendor_information'][0]['unit_cost_money']['amount']=600
    with pytest.raises(controls.Conflict):apply_plan(square_sheet,plan)
    obj['item_variation_data']['vendor_information'][0].pop('unit_cost_money')
    blocked=plan_for(square_sheet);assert blocked['rows'][0]['blocked_reason']
    with pytest.raises(controls.InvalidPolicy):apply_plan(square_sheet,blocked)
    with reading(e) as c:
        assert worksheets.snapshot(c,state['session']['id'],1)['session']['version']==0
        assert not controls.heads(c,{('OFFER',state['rows'][0]['variation_id']+':'+target)})


def test_failure_after_price_change_rolls_back_offer_default_and_worksheet(square_sheet,monkeypatch):
    e,state,target,obj,post,calls=square_sheet;plan=plan_for(square_sheet)
    def fail(*args,**kwargs):raise controls.Conflict('Concurrent supplier change')
    monkeypatch.setattr(square.supplier_resolution,'resolve',fail)
    with e.begin() as c:
        with pytest.raises(controls.Conflict):square.apply(c,actor_id=1,session_id=state['session']['id'],command_id=str(uuid4()),plan=plan,source_namespace=NAMESPACE,post=post)
        assert not controls.heads(c,{('OFFER',state['rows'][0]['variation_id']+':'+target)})
        assert worksheets.snapshot(c,state['session']['id'],1)['session']['version']==0


def test_foreign_removed_and_duplicate_rows_are_rejected_before_square_reads(square_sheet):
    e,state,target,obj,post,calls=square_sheet
    with reading(e) as c:
        for ids in [[str(uuid4())],[state['rows'][0]['id']]*2]:
            with pytest.raises(controls.InvalidPolicy):square.preview(c,actor_id=1,session_id=state['session']['id'],row_ids=ids,source_namespace=NAMESPACE,post=post)
    assert not calls


def test_existing_approved_streamline_offer_is_explicitly_repriced_not_silently_reused(square_sheet):
    e,state,target,obj,post,calls=square_sheet
    row=state['rows'][0];key=row['variation_id']+':'+target
    value=dict(variation_id=row['variation_id'],supplier_id=target,approved=True,pack_size=row['pack_size'],expected_unit_cost='99.00',vendor_sku='OLD',cost_provenance='Earlier owner approved estimate')
    execute(e,[change('OFFER',key,value)])
    plan=plan_for(square_sheet);assert plan['rows'][0]['expected_offer_version']==1
    apply_plan(square_sheet,plan)
    with reading(e) as c:
        head=controls.heads(c,{('OFFER',key)})[('OFFER',key)]
        assert head['version']==2 and head['payload']['expected_unit_cost']=='5.34'
        assert 'version 42' in head['payload']['cost_provenance']
        assert worksheets.snapshot(c,state['session']['id'],1)['rows'][0]['unit_cost']=='5.34'


def test_multi_product_correction_preserves_independent_prices_and_is_atomic(square_sheet):
    e,state,target,obj,post,calls=square_sheet
    with e.begin() as c:
        rows=worksheets.catalog_rows(c,list(c.scalars(text('SELECT id::text FROM purchasing_v4.variation ORDER BY id'))),NAMESPACE)
        assert len(rows)>=2
        for row in rows:
            row.update(packs=[7,0,None,3],touched=[True,False,False,True],pack_size=5,advice_units=['10','0',None,'10'])
        state2=worksheets.create(c,actor_id=1,command_id=str(uuid4()),title='Bulk vendor correction',rows=rows)
        refs={r['variation_id']:r['square_variation_id'] for r in c.execute(text('SELECT variation_id::text,square_variation_id FROM purchasing_v4.variation_reference')).mappings()}
    objects=[]
    for i,row in enumerate(state2['rows']):
        copy=deepcopy(obj);copy['id']=refs[row['variation_id']];copy['item_variation_data']['vendor_information'][0]['unit_cost_money']['amount']=534+i
        objects.append(copy)
    def batch_post(path,payload):return dict(objects=[o for o in objects if o['id'] in payload['object_ids']])
    with reading(e) as c:plan=square.preview(c,actor_id=1,session_id=state2['session']['id'],row_ids=[r['id'] for r in state2['rows']],source_namespace=NAMESPACE,post=batch_post)
    assert all(not r['blocked_reason'] for r in plan['rows'])
    with e.begin() as c:
        result=square.apply(c,actor_id=1,session_id=state2['session']['id'],command_id=str(uuid4()),plan=plan,source_namespace=NAMESPACE,post=batch_post)
        assert result['changed']==len(objects)
    with reading(e) as c:
        current=worksheets.snapshot(c,state2['session']['id'],1)
        for i,row in enumerate(current['rows']):
            assert row['supplier_id']==target and row['packs']==[7,0,None,3]
            assert row['unit_cost']==format(Decimal(534+i)/100,'.2f')


def test_square_supplier_http_requires_owner_csrf_and_enabled_configuration(square_sheet,monkeypatch):
    from fastapi.testclient import TestClient
    from app.security.passwords import hash_password
    from app.purchasing_v4.worksheet_app import create_app
    from app.services import square_ordering_data_service as source
    e,state,target,obj,post,calls=square_sheet
    monkeypatch.setattr(source,'_square_post',lambda path,payload,**kwargs:post(path,payload))
    with e.begin() as c:c.execute(text('UPDATE principals SET password_hash=:pw WHERE id=1'),dict(pw=hash_password('vendor-refresh-fixture')))
    app=create_app(e.url.render_as_string(hide_password=False),source_namespace=NAMESPACE)
    app.state.supplier_resolution_enabled=True
    try:
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            client.get('/login');headers={'X-CSRF-Token':client.cookies['csrf_token']}
            login=client.post('/login',json=dict(username='v4-fixture',password='vendor-refresh-fixture'),headers=headers)
            assert login.status_code==200
            headers={'X-CSRF-Token':client.cookies['csrf_token']}
            prefix='/api/worksheets/'+state['session']['id']
            body=dict(row_ids=[state['rows'][0]['id']])
            assert client.post(prefix+'/square-supplier-preview',json=body).status_code==403
            response=client.post(prefix+'/square-supplier-preview',json=body,headers=headers)
            assert response.status_code==200,response.text
            request=dict(command_id=str(uuid4()),plan=response.json())
            app.state.supplier_resolution_enabled=False
            assert client.post(prefix+'/square-supplier-preview',json=body,headers=headers).status_code==503
            assert client.post(prefix+'/square-supplier-resolution',json=request,headers=headers).status_code==503
            app.state.supplier_resolution_enabled=True;app.state.configuration_enabled=False
            assert client.post(prefix+'/square-supplier-resolution',json=request,headers=headers).status_code==503
            app.state.configuration_enabled=True
            assert client.post(prefix+'/square-supplier-resolution',json=request).status_code==403
            result=client.post(prefix+'/square-supplier-resolution',json=request,headers=headers)
            assert result.status_code==200,result.text
            assert client.post(prefix+'/square-supplier-resolution',json=request,headers=headers).json()['replayed']
            client.cookies.delete('v4_isolated_session')
            assert client.post(prefix+'/square-supplier-preview',json=body,headers=headers).status_code==401
    finally:app.state.engine.dispose()


def test_catalog_vendor_reads_cross_the_real_policy_and_version_guards(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.services import square_ordering_data_service as source
    from app.services.square_request_policy import SquareWriteBoundaryViolation
    monkeypatch.setattr(source,'settings',SimpleNamespace(square_access_token='synthetic-token',square_api_base_url='https://connect.squareup.com',square_api_version=None,square_timeout_seconds=5))
    response=Mock();response.read.return_value=b'{"objects":[]}'
    context=Mock();context.__enter__=Mock(return_value=response);context.__exit__=Mock(return_value=False)
    transport=Mock(return_value=context);monkeypatch.setattr(source,'urlopen',transport)
    for path in ['/v2/catalog/batch-retrieve','/v2/catalog/search-catalog-items']:
        assert source._square_post(path,dict(object_ids=['fixture']),read_api_version='2026-09-16')==dict(objects=[])
        request=transport.call_args.args[0]
        assert request.get_method()=='POST' and request.get_header('Square-version')=='2026-09-16'
    before=transport.call_count
    with pytest.raises(PermissionError):source._square_post('/v2/catalog/batch-retrieve',{},read_api_version='2026-07-15')
    with pytest.raises(SquareWriteBoundaryViolation):source._square_post('/v2/catalog/batch-upsert',{},read_api_version='2026-09-16')
    assert transport.call_count==before
