"""Owner-only Emergency Stock worksheet. Explicit storage installation; no startup migration."""
import json
from datetime import date, datetime, time
from pathlib import Path
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from app.security.csrf import verify_csrf
from . import controls, emergency_store as store, emergency_read as read
from .calculation_serialization import primitive
from .evidence_rules import BUSINESS_ZONE

PAGE='/purchasing-v4/emergency-stock'
API='/api/purchasing-v4/emergency-stock'
STATIC=Path(__file__).with_name('emergency_static')


def register(app, engine, actor, *, source_namespace, configuration_enabled=True):
    def installed():
        with engine.connect() as c:
            if not c.scalar(text("SELECT to_regclass('purchasing_v4.emergency_run')")):
                raise HTTPException(503,'Emergency Stock storage is not installed. Existing purchasing is unchanged.')

    async def body(request):
        raw=await request.body()
        if len(raw)>100000:
            raise HTTPException(413,'Select at most 100 products')
        try:
            value=json.loads(raw)
        except ValueError:
            raise HTTPException(422,'A JSON object is required')
        if not isinstance(value,dict):
            raise HTTPException(422,'A JSON object is required')
        return value

    @app.get(PAGE,response_class=HTMLResponse)
    def worksheet(owner_id=Depends(actor)):
        assets=json.loads((STATIC.parent/'worksheet_static/assets.json').read_text())
        html=(STATIC/'index.html').read_text().replace('{{V4CSS}}',assets['css'])
        return HTMLResponse(html,headers={'Cache-Control':'no-store'})

    @app.get(API+'/assets/{name}')
    def asset(name:str,owner_id=Depends(actor)):
        media={'app.js':'text/javascript','nav.js':'text/javascript','style.css':'text/css'}
        if name not in media:
            raise HTTPException(404)
        return Response((STATIC/name).read_text(),media_type=media[name],headers={'Cache-Control':'no-cache'})

    @app.get(API+'/status')
    async def execution(owner_id=Depends(actor)):
        installed()
        return primitive(await run_in_threadpool(store.status,engine))

    @app.get(API+'/rows')
    async def rows(search:str='',vendor:str='',store_id:str='',status:str='active',sort:str='urgency',
                   direction:str='asc',offset:int=0,limit:int=100,owner_id=Depends(actor)):
        installed()
        def perform():
            with engine.connect() as c:
                result=read.page(c,search=search,vendor=vendor,store=store_id,status=status,sort=sort,
                                 direction=direction,offset=offset,limit=limit)
                vendors=[dict(r) for r in c.execute(text("""SELECT DISTINCT payload->>'vendor_id' AS id,
                  payload->>'vendor' AS name FROM purchasing_v4.emergency_result ORDER BY name,id""")).mappings()]
                stores=[dict(r) for r in c.execute(text('SELECT id,name FROM public.stores WHERE active ORDER BY name')).mappings()]
                return dict(result,vendors=vendors,stores=stores,can_change_purchasing=configuration_enabled)
        return await run_in_threadpool(perform)

    @app.post(API+'/run',dependencies=[Depends(verify_csrf)])
    async def check(owner_id=Depends(actor)):
        installed()
        try:
            return await run_in_threadpool(store.run,engine,source_namespace=source_namespace,actor_id=owner_id)
        except (controls.InvalidPolicy,controls.Conflict,PermissionError):
            raise
        except Exception:
            raise HTTPException(503,'Check failed. Previous results are retained; see the execution status.')

    @app.post(API+'/ignore',dependencies=[Depends(verify_csrf)])
    async def ignore(request:Request,owner_id=Depends(actor)):
        installed()
        value=await body(request)
        mode=value.get('mode')
        expiry=None
        if mode=='TEMPORARY':
            try:
                expiry=datetime.combine(date.fromisoformat(value['expires_on']),time(),BUSINESS_ZONE).isoformat()
            except (KeyError,TypeError,ValueError):
                raise HTTPException(422,'Choose the Pacific date on which monitoring resumes')
        def perform():
            with engine.begin() as c:
                return store.suppress(c,actor_id=owner_id,items=value.get('items'),mode=mode,expires_at=expiry)
        return await run_in_threadpool(perform)

    @app.post(API+'/purchasing-status',dependencies=[Depends(verify_csrf)])
    async def purchasing(request:Request,owner_id=Depends(actor)):
        installed()
        if not configuration_enabled:
            raise HTTPException(503,'V4 purchasing configuration changes are paused')
        value=await body(request)
        def perform():
            with engine.begin() as c:
                return store.purchasing_status(c,actor_id=owner_id,items=value.get('items'),
                    command_id=value.get('command_id'),no_reorder=value.get('no_reorder'))
        return await run_in_threadpool(perform)

    @app.get(API+'/preferences')
    def preferences(owner_id=Depends(actor)):
        with engine.connect() as c:
            return read.preferences(c,owner_id)

    @app.post(API+'/preferences',dependencies=[Depends(verify_csrf)])
    async def save_preferences(request:Request,owner_id=Depends(actor)):
        value=await body(request)
        def perform():
            with engine.begin() as c:
                return read.save_preferences(c,owner_id,value.get('value'),value.get('expected_version'))
        return await run_in_threadpool(perform)
