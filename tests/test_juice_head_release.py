"""Focused release qualification of reserved financial state, with disposable PostgreSQL."""
import copy
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from decimal import Decimal
import pytest
from sqlalchemy import select,text,update,delete,create_engine
from sqlalchemy.orm import Session
from sqlalchemy.exc import DBAPIError
from test_juice_head_runout import (configured,monday_db,engine,receiving_db,database_template,
    preview,accept,NOW,START)
from app.models import PurchasingOwnerDecision as Decision,VendorSkuConfig,FundingReport
from app.services import juice_head_runout_service as snapshot


@pytest.mark.parametrize('statement',[
 "DELETE FROM purchasing_owner_decisions WHERE kind='COST' AND subject_key='JUICE_HEAD_SNAPSHOT:V2'",
 "DELETE FROM purchasing_owner_decisions",
 "TRUNCATE purchasing_owner_decisions",
 "UPDATE purchasing_owner_decisions SET value='{}' WHERE kind='COST' AND subject_key='JUICE_HEAD_SNAPSHOT:V2'",
 "UPDATE purchasing_owner_decisions SET subject_key='ordinary' WHERE kind='COST' AND subject_key='JUICE_HEAD_SNAPSHOT:V2'",
])
def test_administrative_sql_cleanup_and_ordinary_updates_cannot_destroy_snapshot(configured,statement):
    with Session(configured) as db:before=snapshot.configuration(db)
    with configured.connect() as c:
        with pytest.raises(DBAPIError,match='Protected Juice Head'):
            c.execute(text(statement));c.commit()
        c.rollback()
    with Session(configured) as db:assert snapshot.configuration(db)==before


def test_generic_owner_configuration_rejects_reserved_key(configured):
    from app.services.purchasing_attention_service import save
    with Session(configured) as db:
        before=snapshot.configuration(db)
        with pytest.raises(ValueError,match='Reserved financial snapshot'):
            save(db,actor_id=1,request_key='ordinary-settings',changes=[
                dict(kind='COST',key=snapshot.KEY,version=before['version'],unit_cost='0',token='x')])
        db.rollback()
        assert snapshot.configuration(db)==before


def test_unrelated_owner_decisions_and_vendor_pricing_updates_leave_snapshot_unchanged(configured):
    with Session(configured) as db:
        before=snapshot.configuration(db)
        db.add(Decision(kind='COST',subject_key='OTHER:3',value={'unit_cost':'3.80','vendor_id':3},version=1,actor_id=1))
        db.add(Decision(kind='FINANCING',subject_key=snapshot.KEY,value={'category':'CREDIT_CARD_POOL'},version=1,actor_id=1))
        db.add(VendorSkuConfig(vendor_id=3,sku='X-STREAM',square_variation_id='X',unit_cost=Decimal('3.80'),active=True,is_default_vendor=True))
        db.commit()
        assert snapshot.configuration(db)==before
        db.execute(update(Decision).where(Decision.subject_key=='OTHER:3').values(value={'unit_cost':'2.00','vendor_id':3}))
        db.commit()
        assert snapshot.configuration(db)==before


def test_successful_square_catalog_refresh_cannot_modify_snapshot(configured):
    from app.services.v2_ordering_catalog_service import refresh_ordering_catalog_identity
    from app.services.v2_ordering_square_gateway import SquareCatalogReadResult,SquareProductMetadata
    gateway=SimpleNamespace(fetch_catalog_identity=lambda ids:SquareCatalogReadResult({
        'X':SquareProductMetadata('X','X-NEW','Juice Head changed name','Default',NOW,False,
            vendor_ids=('V3',),updated_at=NOW)}))
    with Session(configured) as db:
        before=snapshot.configuration(db)
        result=refresh_ordering_catalog_identity(db,actor_principal_id=1,ip=None,gateway=gateway,attempted_at=NOW)
        db.commit()
        assert result.returned_variation_count==1
        assert snapshot.configuration(db)==before


def test_authorized_writer_does_not_leave_permission_for_later_generic_update(configured):
    with Session(configured) as db:
        c=snapshot.configuration(db)
        snapshot.adjust_cost(db,actor_id=1,version=c['version'],variation_id='X',unit_cost='5.25',reason='Owner correction')
        assert not db.scalar(text("SELECT current_setting('erupted.juice_snapshot_writer',true)"))
        with pytest.raises(DBAPIError,match='authorized accounting writer'):
            db.execute(text("UPDATE purchasing_owner_decisions SET version=version+1 WHERE subject_key=:key"),{'key':snapshot.KEY})
        db.rollback()


def test_database_rejects_accidental_original_cogs_mutation_even_inside_named_writer(configured):
    with Session(configured) as db:
        c=snapshot.configuration(db);c['items']['X']['big_cost']='0'
        with pytest.raises(DBAPIError,match='original Big COGS'):
            snapshot.write(db,c,actor_id=1,version=c['version'],action='COST_ADJUSTMENT',reason='Accidental wrong field')
        db.rollback()
        assert snapshot.configuration(db)['items']['X']['big_cost']=='5'


def test_approved_state_blocks_protection_downgrade(configured):
    import importlib
    from unittest.mock import patch
    m=importlib.import_module('migrations.versions.20261204_0059_juice_snapshot_guard')
    with configured.connect() as c:
        with patch.object(m.op,'get_bind',return_value=c):
            with pytest.raises(RuntimeError,match='downgrade refused'):m.downgrade()


def test_real_new_application_processes_retain_accepted_quantities_reports_and_cogs(configured):
    with Session(configured) as db:
        accept(db,preview(db));db.commit()
        before=snapshot.token(snapshot.configuration(db))
        reports=db.scalar(text('SELECT count(*) FROM funding_reports'))
    code="""import os,json
from sqlalchemy import create_engine,text
from sqlalchemy.orm import Session
from app.services import juice_head_runout_service as snapshot
engine=create_engine(os.environ['JUICE_TEST_DATABASE_URL'])
with Session(engine) as db:
 print(json.dumps(dict(snapshot=snapshot.token(snapshot.configuration(db)),reports=db.scalar(text('SELECT count(*) FROM funding_reports')))))
engine.dispose()
"""
    env=dict(os.environ,JUICE_TEST_DATABASE_URL=configured.url.render_as_string(hide_password=False),
        PYTHONDONTWRITEBYTECODE='1')
    for _ in range(2):
        result=subprocess.run([sys.executable,'-B','-c',code],env=env,text=True,capture_output=True,check=True,timeout=20)
        assert json.loads(result.stdout)==dict(snapshot=before,reports=reports)
