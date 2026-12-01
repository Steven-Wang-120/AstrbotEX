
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
