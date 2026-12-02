import json
from pathlib import Path
import shutil
import subprocess
root=Path.home()/'b03-fullflow-20261201'
assert json.loads((root/'evidence/linux-portability-focused.json').read_text())['exit']==0
assert json.loads((root/'evidence/linux-baseline.json').read_text())['status']!='RUNNING'
initial=root/'evidence/linux-baseline-initial.json'
if not initial.exists():shutil.copy2(root/'evidence/linux-baseline.json',initial)
assert not (root/'evidence/linux-software-final-01.json').exists()
runner=r'''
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
'''
path=root/'tools/linux_software_final_01.py';path.write_text(runner)
with (root/'evidence/linux-software-final-launch.log').open('ab') as log:
    p=subprocess.Popen(['python3','-B',str(path)],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
with (root/'PROGRESS.md').open('a') as log:
    log.write('\n- 修补：Python3.10 SQLite锁统计；发送前父期限耗尽导致第二次终态拒绝；HTTP/1.1响应关闭兼容性。新反例先红后绿。\n- 测试修补：崩溃注入在段库初始化后才布防；迁移夹具显式关闭连接；状态序列测试与期限测试分离控制时钟。未扩大产品期限/反馈容差。\n- 初次1646项失败完整保留；12项定向通过后启动1648项整体复验。\n')
print(json.dumps({'started_pid':p.pid,'state':str(root/'evidence/linux-baseline.json')},indent=2))
