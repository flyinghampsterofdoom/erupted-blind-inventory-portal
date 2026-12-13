"""Bounded scheduling CI batches with an exact, duplicate-free coverage plan."""
from pathlib import Path
import hashlib,json,os,sys
from scripts.ci import policy

SCHEDULE_BATCHES=4

def partition(files,count):
    if type(count) is not int or count<1 or not files or count>len(files):
        raise ValueError('Invalid nonempty batch count')
    if len(files)!=len(set(files)):
        raise ValueError('Duplicate test files')
    ordered=sorted(files)
    result=[ordered[index::count] for index in range(count)]
    if sorted(f for batch in result for f in batch)!=ordered:
        raise ValueError('Incomplete batch coverage')
    return result

def entries(suites):
    full=['fast',*policy.GROUPS]
    if suites not in (['fast'],full):
        raise ValueError('Unexpected conservative CI selection')
    result=[]
    for suite in suites:
        count=SCHEDULE_BATCHES if suite=='schedule-a' else 1
        for index in range(count):
            label=suite if count==1 else f'{suite} {index+1}/{count}'
            result.append(dict(suite=suite,batch=index+1,batches=count,
                id=suite if count==1 else f'{suite}-{index+1}-of-{count}',label=label))
    return result

def batch_files(suite,index,count,selector=policy.selected):
    expected=SCHEDULE_BATCHES if suite=='schedule-a' else 1
    if count!=expected or type(index) is not int or not 1<=index<=count:
        raise ValueError('Unexpected suite batch')
    complete=selector(suite)
    batches=partition(complete,count)
    return complete,batches[index-1]

def plan():
    selection=json.loads(Path('ci-results/selection.json').read_text())
    suites=['fast',*policy.GROUPS] if selection['expanded'] else ['fast']
    matrix=entries(suites)
    plan=[]
    covered=[]
    for entry in matrix:
        complete,files=batch_files(entry['suite'],entry['batch'],entry['batches'])
        covered.extend(files)
        plan.append(dict(entry,files=files,whole_suite_files=complete))
    expected=[f for suite in suites for f in policy.selected(suite)]
    if sorted(covered)!=sorted(expected) or len(covered)!=len(set(covered)):
        raise ValueError('Expanded CI must execute every selected file exactly once')
    record=dict(matrix=matrix,batches=plan,file_count=len(covered),exact_coverage=True,
        files_sha256=hashlib.sha256('\n'.join(sorted(covered)).encode()).hexdigest())
    Path('ci-results/batch-plan.json').write_text(json.dumps(record,indent=2)+'\n')
    with open(os.environ['GITHUB_OUTPUT'],'a') as output:
        output.write('matrix='+json.dumps({'include':matrix})+'\n')
    print(json.dumps(record))


def _server_identity(url):
    from sqlalchemy import create_engine,text
    engine=create_engine(url)
    try:
        with engine.connect() as connection:
            return tuple(connection.execute(text(
                "SELECT system_identifier::text,current_setting('server_version') FROM pg_control_system()")).one())
    finally:
        engine.dispose()

def scheduling_transport(suite,environ,inspect=_server_identity):
    """Keep the V4 attestation relay for other groups; verify scheduling's direct DB."""
    if suite not in ('schedule-a','schedule-b','schedule-foundation'):
        return dict(changed=False)
    from sqlalchemy.engine import make_url
    relay=make_url(environ['TEST_POSTGRES_ADMIN_URL'])
    direct=relay.set(port=5432)
    application=make_url(environ['DATABASE_URL'])
    if (environ.get('ENVIRONMENT')!='test' or relay.host!='127.0.0.1'
        or relay.port!=5433 or relay.username!='postgres' or relay.password!='ci_only'
        or relay.database!='postgres' or application!=direct):
        raise ValueError('Only the established disposable loopback database is permitted')
    relay_id=inspect(relay);direct_id=inspect(direct)
    if relay_id!=direct_id or not direct_id[1].startswith('18.6 '):
        raise ValueError('Direct and relay endpoints must reach the identical pinned server')
    environ['TEST_POSTGRES_ADMIN_URL']=direct.render_as_string(hide_password=False)
    return dict(changed=True,relay_port=5433,direct_port=5432,
        same_server_verified=True,server_version=direct_id[1],
        rationale='Scheduling benchmarks measure the application, without the unrelated V4 attestation relay.')

def run(suite,index,count):
    from scripts.ci import run as runner
    complete,files=batch_files(suite,index,count)
    database_transport=scheduling_transport(suite,os.environ)
    os.environ['PYTEST_ADDOPTS']='-vv --tb=long -p scripts.development.scheduling_ci_batches'
    Path('ci-results').mkdir(exist_ok=True)
    Path('ci-results/batch-selection.json').write_text(json.dumps(dict(
        suite=suite,batch=index,batches=count,files=files,whole_suite_files=complete,database_transport=database_transport,
        selection_sha256=hashlib.sha256('\n'.join(files).encode()).hexdigest()),indent=2)+'\n')
    # The established runner retains its original policy plugin, JUnit, flags,
    # exit-status handling and metadata. Only its explicit file selection varies.
    original=runner.selected
    def selected(requested):
        if requested!=suite or original(requested)!=complete:
            raise ValueError('CI file selection changed after planning')
        return list(files)
    runner.selected=selected
    sys.argv=[sys.argv[0],suite]
    return runner.main()


def pytest_runtest_logreport(report):
    """Persist outcomes and failure text before a job-level cancellation."""
    event=dict(nodeid=report.nodeid,phase=report.when,outcome=report.outcome,
        duration_seconds=report.duration)
    if report.failed:
        event['reason']=str(report.longrepr)
        print('\nLIVE_FAILURE '+report.nodeid+'\n'+event['reason'],flush=True)
    destination=Path('ci-results')
    destination.mkdir(exist_ok=True)
    with (destination/'case-events.jsonl').open('a') as output:
        output.write(json.dumps(event)+'\n')

def main():
    if sys.argv[1:] == ['plan']:
        plan();return 0
    if len(sys.argv)==5 and sys.argv[1]=='run':
        return run(sys.argv[2],int(sys.argv[3]),int(sys.argv[4]))
    raise ValueError('Use plan or run SUITE BATCH COUNT')

if __name__=='__main__':raise SystemExit(main())
