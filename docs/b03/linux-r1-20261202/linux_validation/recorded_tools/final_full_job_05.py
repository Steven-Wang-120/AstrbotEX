
import hashlib,json,os,re,subprocess,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201';repo=root/'work/repo'
def hashes():return {p.relative_to(repo).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in repo.rglob('*.py') if '__pycache__' not in p.parts}
before=hashes()
prior=json.loads((root/'evidence/final-tested-source-hashes-04.json').read_text())
assert {n for n in before if before[n]!=prior.get(n)}=={'tests/test_decision_journal.py','tests/test_decision_replanning.py','tests/test_b07_shadow_acceptance.py'}, 'only the three reviewed test files may change'
state=root/'evidence/linux-full-final-05.json';log=root/'evidence/linux-full-final-05.log'
command=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-c',"import unittest,traceback,sys\nclass LiveResult(unittest.TextTestResult):\n def addFailure(self,test,err):\n  super().addFailure(test,err)\n  self.stream.writeln('\\nFAIL: '+str(test))\n  traceback.print_exception(*err,file=sys.stderr)\n def addError(self,test,err):\n  super().addError(test,err)\n  self.stream.writeln('\\nERROR: '+str(test))\n  traceback.print_exception(*err,file=sys.stderr)\nsuite=unittest.defaultTestLoader.discover('tests')\nresult=unittest.TextTestRunner(verbosity=2,resultclass=LiveResult).run(suite)\nraise SystemExit(not result.wasSuccessful())\n"]
result={'status':'RUNNING','pid':os.getpid(),'started':time.time(),
 'stages':[{'name':'final-full-suite','command':command,'cwd':str(repo),'log':str(log)}],
 'expected_tests':1654,'timeout_seconds':1200,'real_hardware_goals_sent':0}
def save():state.write_text(json.dumps(result,indent=2)+'\n')
save()
env=os.environ.copy()
for key in ('PYTHONPATH','AMENT_PREFIX_PATH','ROS_DISTRO','RMW_IMPLEMENTATION'):env.pop(key,None)
env.update(PYTHONDONTWRITEBYTECODE='1',ROS_DOMAIN_ID='89',ROS_LOCALHOST_ONLY='1')
with log.open('wb') as output:
 try:
  p=subprocess.run(command,cwd=repo,env=env,stdout=output,stderr=subprocess.STDOUT,timeout=1200)
  code=p.returncode
 except subprocess.TimeoutExpired:code=124
text=log.read_text(errors='replace');match=re.search(r'Ran (\d+) tests? in ([\d.]+)s',text)
count=int(match[1]) if match else None
result.update(tests_run=count,seconds=float(match[2]) if match else None,
 source_hashes_unchanged=before==hashes(),finished=time.time())
result['stages'][0]['exit']=code
result['status']='PASS' if code==0 and count==1654 and result['source_hashes_unchanged'] else 'FAILED'
(root/'evidence/final-tested-source-hashes-05.json').write_text(json.dumps(before,indent=2)+'\n')
save()
