import json
from pathlib import Path
import subprocess

root=Path.home()/'b03-fullflow-20261201'
state=root/'evidence/linux-baseline.json'
if state.exists():
    print(state.read_text())
    raise SystemExit(0)
runner = r'''
import hashlib,importlib.metadata,importlib.util,json,os,re,subprocess,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
state=root/'evidence/linux-baseline.json'
python=str(root/'venv/bin/python')
result={'status':'RUNNING','pid':os.getpid(),'started':time.time(),'stages':[],'real_goals_sent':0}
def save(): state.write_text(json.dumps(result,indent=2)+'\n')
save()
env=os.environ.copy()
for name in ['PYTHONPATH','AMENT_PREFIX_PATH','COLCON_PREFIX_PATH','ROS_DISTRO','RMW_IMPLEMENTATION']:
    env.pop(name,None)
env.update(PYTHONDONTWRITEBYTECODE='1',ROS_DOMAIN_ID='89',ROS_LOCALHOST_ONLY='1')
stages=[
 ('dependencies',[python,'-m','pip','--isolated','install','--disable-pip-version-check','--no-input',
                  '--index-url','https://pypi.org/simple','-r',str(root/'work/repo/requirements.txt')],root,180),
 ('relocated-tools',['nice','-n','10',python,'-E','-B','-X','utf8','-m','unittest','discover','-s','tests','-v'],root/'work/delivery/tools',120),
 ('software-full',['nice','-n','10',python,'-E','-B','-X','utf8','-m','unittest','discover','-s','tests','-v'],root/'work/repo',600),
]
for name,command,cwd,timeout in stages:
    log=root/'evidence'/('linux-'+name+'.log')
    item={'name':name,'command':command,'cwd':str(cwd),'started':time.time(),'log':str(log)}
    result['stages'].append(item);save()
    with log.open('wb') as output:
        try:
            child=subprocess.run(command,cwd=cwd,env=env,stdout=output,stderr=subprocess.STDOUT,timeout=timeout)
            item['exit']=child.returncode
        except subprocess.TimeoutExpired:
            item['exit']=124
    item['finished']=time.time();save()
    text=log.read_text(errors='replace')
    match=re.search(r'Ran (\d+) tests? in ([\d.]+)s',text)
    if match:item['tests_run']=int(match[1]);item['seconds']=float(match[2])
    if item['exit']!=0:
        result.update(status='FAILED',finished=time.time());save();raise SystemExit(item['exit'])
result.update(status='PASS',finished=time.time(),dependencies={n:importlib.metadata.version(n) for n in ['pyzmq','websockets']})
save()
'''
path=root/'tools/linux_baseline_job.py'
path.write_text(runner)
(root/'PROGRESS.md').write_text('''# B03 Linux/ROS接续记录

输入：B03_FULLFLOW_20261201，G05累计代码；Windows验收证据保留。

- 接收：1196份文件及7MB归档哈希核验通过；原目录/服务未覆盖。
- 新发现：设备有0.3.0-0d2cb7b源码归档，须逐项核内容与构建；不能只凭目录名确认提交。
- 工作隔离：work/repo为可修补副本，input保留原始交付；用户要求本人逐项验收，无另开智能体。
- 顺序：Linux软件基线 → 0.3.0 ABI/来源 → 隔离真实ROS → 修补及回归 → 更新交付/剩余清单。
- Ruling: 先完成Linux与目标接口核对，再安排正式启动/插件/联合停车工作；当前发送门关闭，已有设备/视觉服务不变。
- 当前：Linux软件基线已启动，结果以evidence/linux-baseline.json和对应日志为准。
- 后续：正式接线、owner必需段/插件迁移、联合停车、真实B04/AEB与分级现场仍保留，不能用软件通过覆盖。
''',encoding='utf-8')
with (root/'evidence/linux-baseline-launch.log').open('ab') as log:
    p=subprocess.Popen(['python3','-B',str(path)],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
print(json.dumps({'started_pid':p.pid,'state':str(state)},indent=2))
