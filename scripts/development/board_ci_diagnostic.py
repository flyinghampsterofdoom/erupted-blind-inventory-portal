"""Isolated CI diagnostics; assertions and production application source stay unchanged."""
from pathlib import Path
import hashlib,json,os,subprocess,sys,time
import xml.etree.ElementTree as ET
from sqlalchemy import create_engine,text
from sqlalchemy.engine import make_url
from scripts.ci.policy import selected

def execute(files,label,root):
 output=root/label;output.mkdir(parents=True,exist_ok=True)
 # Emit a complete failure record before suite shutdown can be interrupted.
 plugin=Path(os.environ['TMPDIR'])/'board_ci_live_failures.py'
 plugin.write_text("def pytest_runtest_logreport(report):\n if report.failed:\n  print('\\nLIVE_FAILURE '+report.nodeid+'\\n'+str(report.longrepr),flush=True)\n")
 env=dict(os.environ);env['PYTHONPATH']=str(plugin.parent)+os.pathsep+env.get('PYTHONPATH','')
 cmd=[sys.executable,'-m','pytest','-vv','-s','-p','no:cacheprovider','-p','scripts.ci.pytest_policy',
 '-p','board_ci_live_failures','--tb=long','--durations=20','--junitxml='+str(output/'pytest.xml'),*files]
 start=time.monotonic()
 with (output/'pytest.log').open('w') as log:
  child=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1,env=env)
  for line in child.stdout:log.write(line);log.flush();print(line,end='',flush=True)
  child.wait()
 result=dict(label=label,files=files,exit_code=child.returncode,seconds=time.monotonic()-start)
 if (output/'pytest.xml').exists():
  suites=list(ET.parse(output/'pytest.xml').getroot().iter('testsuite'))
  result['counts']={k:sum(int(s.get(k,0)) for s in suites) for k in ('tests','failures','errors','skipped')}
 (output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
 return result

def main():
 batch,revision=sys.argv[1:]
 root=Path('ci-results');root.mkdir(exist_ok=True)
 hashes={}
 for name in ('tests/test_scheduling_board_latency.py','tests/board_latency_support.py','tests/fixtures/scheduling_board_shape.json'):
  data=subprocess.check_output(['git','show',revision+':'+name]);target=Path(name);target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(data)
  hashes[name]=hashlib.sha256(data).hexdigest()
 record=dict(diagnostic_only=True,source_revision=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
  test_overlays=hashes,assertions_unchanged=True,batch=batch,runs=[])
 def persist():(root/'diagnostic.json').write_text(json.dumps(record,indent=2)+'\n')
 persist()
 if batch=='history-prefix':
  files=selected('schedule-a');end=files.index('tests/test_scheduling_board_latency.py')+1
  record['runs'].append(execute(files[:end],'original-prefix',root));persist()
 elif batch=='swaps-transport':
  original=make_url(os.environ['TEST_POSTGRES_ADMIN_URL'])
  assert original.host=='127.0.0.1' and original.port==5433 and original.username=='postgres' and original.password=='ci_only'
  direct=original.set(port=5432)
  identities=[]
  for url in (original,direct):
   engine=create_engine(url)
   try:
    with engine.connect() as connection:
     identity=connection.execute(text("SELECT system_identifier::text,current_setting('server_version'),inet_server_addr()::text FROM pg_control_system()")).one()
     identities.append(list(identity))
   finally:engine.dispose()
  assert identities[0][:2]==identities[1][:2] and identities[0][1].startswith('18.6 ')
  record['same_pinned_server']=identities;persist()
  files=['tests/test_scheduling_swap_http.py','tests/test_scheduling_swap_performance.py']
  for label,url in [('relay-5433',original),('direct-5432',direct)]:
   os.environ['TEST_POSTGRES_ADMIN_URL']=url.render_as_string(hide_password=False)
   record['runs'].append(execute(files,label,root));persist()
 else:raise ValueError('Unknown diagnostic batch')
 return int(any(r['exit_code'] for r in record['runs']))
if __name__=='__main__':raise SystemExit(main())
