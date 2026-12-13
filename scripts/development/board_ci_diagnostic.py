"""Non-production candidate/baseline comparison with identical test bytes."""
from pathlib import Path
import hashlib,json,os,subprocess,sys,time
import xml.etree.ElementTree as ET
BATCHES={
 'history':['tests/test_scheduling_board_latency.py::test_complete_request_profile[revision_history]'],
 'swaps':['tests/test_scheduling_swap_http.py::test_four_store_http_processing[published-manager]',
          'tests/test_scheduling_swap_performance.py::test_four_store_swap_processing[published-owner]',
          'tests/test_scheduling_swap_performance.py::test_four_store_swap_processing[published-manager]']}
def main():
 batch,diagnostic_revision=sys.argv[1:]
 files=BATCHES[batch]
 output=Path('ci-results');output.mkdir(exist_ok=True)
 overlay=('tests/test_scheduling_board_latency.py','tests/board_latency_support.py',
          'tests/fixtures/scheduling_board_shape.json')
 hashes={}
 for name in overlay:
  data=subprocess.check_output(['git','show',diagnostic_revision+':'+name])
  destination=Path(name);destination.parent.mkdir(parents=True,exist_ok=True)
  destination.write_bytes(data);hashes[name]=hashlib.sha256(data).hexdigest()
 record={'diagnostic_only':True,'batch':batch,'source_revision':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
  'diagnostic_revision':diagnostic_revision,'test_overlays':hashes,'files':files,
  'assertions_unchanged':True,'environment':'existing pinned CI Python/PostgreSQL and offline wrapper'}
 (output/'diagnostic.json').write_text(json.dumps(record,indent=2)+'\n')
 command=[sys.executable,'-m','pytest','-vv','-s','-p','no:cacheprovider','-p','scripts.ci.pytest_policy',
  '--tb=long','--durations=20','--junitxml=ci-results/pytest.xml',*files]
 start=time.monotonic()
 with (output/'pytest.log').open('w') as log:
  child=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
  for line in child.stdout:log.write(line);log.flush();print(line,end='',flush=True)
  child.wait()
 record.update(exit_code=child.returncode,seconds=time.monotonic()-start)
 if (output/'pytest.xml').exists():
  suites=ET.parse(output/'pytest.xml').getroot().iter('testsuite')
  suites=list(suites)
  record['counts']={k:sum(int(s.get(k,0)) for s in suites) for k in ('tests','failures','errors','skipped')}
 (output/'diagnostic.json').write_text(json.dumps(record,indent=2)+'\n')
 return child.returncode
if __name__=='__main__':raise SystemExit(main())
