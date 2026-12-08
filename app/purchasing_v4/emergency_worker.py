"""Finite monitoring worker. No scheduler registration or startup migrations."""
import argparse
import json
import os
from sqlalchemy import create_engine
from .isolation import require_isolated_url
from .emergency_store import run,install


def main():
    parser=argparse.ArgumentParser()
    target=parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--isolated-url')
    target.add_argument('--production',action='store_true',help='Requires separately authorized deployment and restricted login')
    parser.add_argument('--database-name')
    parser.add_argument('--hostname')
    parser.add_argument('--database-user')
    parser.add_argument('--public-schema')
    parser.add_argument('--source-namespace',required=True)
    parser.add_argument('--install',action='store_true',help='Explicit disposable schema installation only')
    args=parser.parse_args()
    if args.production:
        if args.install:
            parser.error('Production migrations require the existing reviewed release procedure')
        from .emergency_target import MonitoringTarget,attach
        expected=MonitoringTarget(args.database_name,args.hostname,args.database_user,args.public_schema)
        url=os.environ.get('EMERGENCY_STOCK_DATABASE_URL','')
        expected.verify_url(url)
        engine=create_engine(url,connect_args={'sslmode':'require','connect_timeout':15})
        attach(engine,expected)
    else:
        require_isolated_url(args.isolated_url)
        engine=create_engine(args.isolated_url)
    try:
        if args.install:
            with engine.begin() as connection:
                install(connection)
            print('Emergency Stock disposable storage installed')
        else:
            result=run(engine,source_namespace=args.source_namespace,trigger='SCHEDULED')
            print(json.dumps(result))
    finally:
        engine.dispose()


if __name__=='__main__':
    main()
