"""Owner snapshot setup on the existing V4 authentication boundary."""
from pathlib import Path
from fastapi import Depends, HTTPException, Body
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session
from app.security.csrf import verify_csrf
from app.services import juice_head_runout_service as snapshot

PAGE = '/management/purchasing/juice-head-transition'


def register(app, engine, owner, *, configuration_enabled=False):
    @app.get(PAGE, response_class=HTMLResponse)
    def page(actor_id=Depends(owner)):
        return (Path(__file__).parents[1] / 'static/v2/juice-head-transition.html').read_text()

    @app.get(PAGE + '/data')
    def data(actor_id=Depends(owner)):
        try:
            with Session(engine) as db:
                result = snapshot.status(db)
                result['candidates'] = snapshot.candidates(db)
                result['configuration_enabled'] = configuration_enabled
                from app.services.purchasing_payments_service import account_map
                accounts, _ = account_map(db)
                result['card_accounts'] = [dict(id=a.id, name=a.display_name)
                    for role,a in accounts.items() if role.startswith('card') and a]
                return result
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post(PAGE + '/{action}', dependencies=[Depends(verify_csrf)])
    def command(action: str, value: dict = Body(...), actor_id=Depends(owner)):
        if not configuration_enabled:
            raise HTTPException(503, 'Snapshot configuration is paused')
        writers = dict(prepare=snapshot.prepare, approve=snapshot.approve,
            activate=snapshot.activate, adjust_cost=snapshot.adjust_cost)
        if action not in writers:
            raise HTTPException(404, 'Unknown snapshot action')
        if type(value.get('version')) is not int or value['version'] < 0:
            raise HTTPException(422, 'Supply the current snapshot version')
        try:
            with Session(engine) as db:
                result = writers[action](db, actor_id=actor_id, **value)
                db.commit()
                return dict(saved=True, version=result['version'], state=result['state'])
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(409, str(exc)) from exc
