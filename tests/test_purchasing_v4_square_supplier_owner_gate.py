from pathlib import Path
from uuid import uuid4
import os,sys,subprocess
import pytest
from sqlalchemy import text
from app.security.passwords import hash_password
from test_purchasing_v4_worksheets import sheet,ready,engine,template,pytestmark

@pytest.mark.parametrize("configuration,supplier_enabled", [(True, True), (True, False), (False, False)])
def test_square_supplier_actions_pass_real_owner_inspection_gate(sheet, configuration, supplier_enabled):
    e, _ = sheet
    with e.begin() as c:
        password = hash_password('owner-inspection-fixture')
        c.execute(text('UPDATE principals SET password_hash=:pw WHERE id=1'), {'pw':password})
        c.execute(text("INSERT INTO principals(id,username,password_hash,role,active) VALUES (3,'other-admin',:pw,'ADMIN',true)"), {'pw':password})
        before = {t:c.scalar(text('SELECT count(*) FROM '+t)) for t in ('purchase_orders','purchase_order_lines','funding_ledger_entries','par_levels')}
    env = {k:v for k,v in os.environ.items() if k in ('PATH','HOME','TMPDIR','LANG')}
    env.update(ENVIRONMENT='test', PYTHONPATH=str(Path.cwd()), DATABASE_URL=e.url.render_as_string(hide_password=False),
        PURCHASING_OWNER_PRINCIPAL_ID='1', PURCHASING_V4_OWNER_INSPECTION_ENABLED='true',
        PURCHASING_V4_OWNER_CALCULATION_ENABLED=str(configuration).lower(),
        PURCHASING_V4_SUPPLIER_RESOLUTION_ENABLED=str(supplier_enabled).lower(),
        PURCHASING_V4_DATABASE_NAME=e.url.database, PURCHASING_V4_DATABASE_HOST='127.0.0.1')
    code = """
from uuid import uuid4
from urllib.parse import unquote
from fastapi.testclient import TestClient
from app.main import app
def csrf(client): return {'X-CSRF-Token':unquote(client.cookies['csrf_token'])}
def login(client,user='v4-fixture'):
    client.cookies.clear();client.get('/login')
    result=client.post('/login',data={'username':user,'password':'owner-inspection-fixture'},headers=csrf(client))
    assert result.status_code==303,result.text
with TestClient(app,follow_redirects=False,client=('127.0.0.1',50000)) as client:
    prefix='/api/worksheets/'+str(uuid4())
    login(client)
    context=client.get('/api/context').json()
    enabled=context['supplier_resolution_enabled']
    for action in ('square-supplier-preview','square-supplier-resolution'):
        path=prefix+'/'+action
        result=client.post(path,json={},headers=csrf(client))
        assert result.status_code==(422 if enabled else 503),(action,result.status_code,result.text)
        if enabled:
            expected='Select explicit worksheet rows' if action.endswith('preview') else 'Explicit reviewed Square supplier plan required'
            assert expected in result.text,result.text
            assert client.post(path,json={}).status_code==403
    login(client,'other-admin')
    for action in ('square-supplier-preview','square-supplier-resolution'):
        result=client.post(prefix+'/'+action,json={},headers=csrf(client))
        assert result.status_code==(403 if context['configuration_enabled'] else 503),result.text
print('Real production owner inspection gate, route validation, capability flags, owner auth and CSRF passed')
"""
    result = subprocess.run([sys.executable, '-B', '-c', code], env=env, text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
    with e.connect() as c:
        assert before == {table:c.scalar(text('SELECT count(*) FROM '+table)) for table in before}
