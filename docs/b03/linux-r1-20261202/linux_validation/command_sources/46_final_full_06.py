import json
from pathlib import Path
import subprocess
root=Path.home()/'b03-fullflow-20261201'
assert json.loads((root/'evidence/native-ros.json').read_text())['status']=='PASS'
assert json.loads((root/'evidence/round03-focused-02.json').read_text())['exit']==0
assert json.loads((root/'evidence/linux-full-final-02.json').read_text())['status']=='FAILED'
assert json.loads((root/'evidence/cancel-debug.json').read_text())['exit']==0
assert json.loads((root/'evidence/linux-full-final-03.json').read_text())['status']=='FAILED'
assert json.loads((root/'evidence/round05-focused.json').read_text())['exit']==0
assert json.loads((root/'evidence/round05-quick.json').read_text())['exit']==0
assert json.loads((root/'evidence/linux-full-final-04.json').read_text())['status']=='FAILED'
assert json.loads((root/'evidence/linux-full-final-05.json').read_text())['status']=='FAILED'
assert json.loads((root/'evidence/round06-focused.json').read_text())['exit']==0
assert not (root/'evidence/linux-full-final-06.json').exists()
runner=r'''
import hashlib,json,os,re,subprocess,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201';repo=root/'work/repo'
def hashes():return {p.relative_to(repo).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in repo.rglob('*.py') if '__pycache__' not in p.parts}
before=hashes()
prior=json.loads((root/'evidence/final-tested-source-hashes-05.json').read_text())
assert {n for n in before if before[n]!=prior.get(n)}=={'tests/test_action_dispatcher.py'}, 'only the reviewed dispatcher fixture may change'
state=root/'evidence/linux-full-final-06.json';log=root/'evidence/linux-full-final-06.log'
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
(root/'evidence/final-tested-source-hashes-06.json').write_text(json.dumps(before,indent=2)+'\n')
save()
'''
path=root/'tools/final_full_job_06.py';path.write_text(runner)
with (root/'evidence/final-full-02-launch.log').open('ab') as log:
    p=subprocess.Popen(['python3','-B',str(path)],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
with (root/'PROGRESS.md').open('a') as log:
    log.write('\n- 原生ROS首轮12项有3项失败；测试类型标签预期与四端口启用设置修正后，剩下迟到ACK真缺口。证据显示原UUID查询3次预算耗尽后收到接纳却未继续取结果。\n- 产品修补：ACK仅由原客户端所属lane处理；公开unknown后仍保留真实原句柄结果流，不换号，不放开资源或改父终态。新反例先红后绿；Linux相关48项与同脚本真实Humble12项全部通过。\n- 最终1654项整体回归已启动，预算1200s；结果以evidence/linux-full-final-06.json为准，当前代码冻结，等待完整退出后交付。\n')
print(json.dumps({'started_pid':p.pid,'state':str(root/'evidence/linux-full-final-06.json')},indent=2))
