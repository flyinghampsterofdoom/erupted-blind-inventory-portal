"""Explicit, restricted database identity for the finite monitoring worker."""
from dataclasses import dataclass
from sqlalchemy import text
from sqlalchemy.engine import make_url
from .emergency_store import scheduled_read_only_authority,require_tables


@dataclass(frozen=True)
class MonitoringTarget:
    database_name:str
    hostname:str
    database_user:str
    public_schema:str

    def verify_url(self,value):
        url=make_url(value) if isinstance(value,str) else value
        if (url.get_backend_name()!='postgresql' or not all((self.database_name,self.hostname,self.database_user,self.public_schema))
                or (url.database,url.host,url.username)!=(self.database_name,self.hostname,self.database_user)
                or {'host','hostaddr','port','dbname','service','servicefile'}.intersection(url.query)):
            raise PermissionError('Monitoring database identity mismatch')
        return url

    def verify(self,connection):
        self.verify_url(connection.engine.url)
        actual=connection.execute(text('SELECT current_database(),current_user,pg_is_in_recovery()')).one()
        if tuple(actual)!=(self.database_name,self.database_user,False):
            raise PermissionError('Monitoring server identity mismatch')
        if connection.scalar(text('SELECT version_num FROM public.alembic_version'))!=self.public_schema:
            raise PermissionError('Monitoring source schema is not the explicitly qualified revision')
        if connection.scalar(text('SELECT version_num FROM purchasing_v4.alembic_version'))!='p4_0003':
            raise PermissionError('Monitoring requires the qualified V4 worksheet schema')
        require_tables(connection)
        scheduled_read_only_authority(connection)


def attach(engine,target):
    if not isinstance(target,MonitoringTarget):
        raise TypeError('Explicit MonitoringTarget required')
    target.verify_url(engine.url)
    engine._purchasing_v4_monitor_target=target
