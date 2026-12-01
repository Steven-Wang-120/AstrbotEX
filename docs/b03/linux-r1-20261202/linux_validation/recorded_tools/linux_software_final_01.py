
import hashlib,json,os,re,subprocess,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
repo=root/'work/repo'
def hashes():return {p.relative_to(repo).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in repo.rglob('*.py') if '__pycache__' not in p.parts}
before=hashes()
command=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-m','unittest','discover','-s','tests','-v']
state=root/'evidence/linux-software-final-01.json'
latest=root/'evidence/linux-baseline.json'
log=root/'evidence/linux-software-final-01.log'
result={'status':'RUNNING','pid':os.getpid(),'started':time.time(),'initial_failure':'linux-baseline-initial.json',
 'stages':[{'name':'software-full-after-fixes','command':command,'cwd':str(repo),'log':str(log)}],
 'real_hardware_goals_sent':0}
def save():
 text=json.dumps(result,indent=2)+'\n';state.write_text(text);latest.write_text(text)
save()
env=os.environ.copy()
for name in ('PYTHONPATH','AMENT_PREFIX_PATH','ROS_DISTRO','RMW_IMPLEMENTATION'):env.pop(name,None)
env.update(PYTHONDONTWRITEBYTECODE='1',ROS_DOMAIN_ID='89',ROS_LOCALHOST_ONLY='1')
with log.open('wb') as output:
 try:
  child=subprocess.run(command,cwd=repo,env=env,stdout=output,stderr=subprocess.STDOUT,timeout=600)
  code=child.returncode
 except subprocess.TimeoutExpired:code=124
text=log.read_text(errors='replace');match=re.search(r'Ran (\d+) tests? in ([\d.]+)s',text)
if match:result['tests_run']=int(match[1]);result['seconds']=float(match[2])
result['stages'][0]['exit']=code
result['source_changed_during_tests']=[k for k,v in hashes().items() if before.get(k)!=v]
result.update(status='PASS' if code==0 and not result['source_changed_during_tests'] else 'FAILED',finished=time.time())
(root/'evidence/linux-tested-source-hashes.json').write_text(json.dumps(before,indent=2)+'\n')
save()
