import hashlib
import json
from pathlib import Path
import subprocess

root=Path.home()/'b03-fullflow-20261201'
assert json.loads((root/'evidence/linux-baseline.json').read_text())['status']=='PASS'
assert json.loads((root/'evidence/controller-build.json').read_text())['status']=='PASS'
attempt=1
while (root/'evidence'/f'native-ros-{attempt:02}.json').exists():attempt+=1
latest=root/'evidence/native-ros.json'
if latest.exists():assert json.loads(latest.read_text())['status']!='RUNNING'
runner=r'''
import hashlib,json,os,re,subprocess,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
attempt=ATTEMPT
state=root/'evidence'/f'native-ros-{attempt:02}.json'
latest=root/'evidence/native-ros.json'
log=root/'evidence'/f'native-ros-{attempt:02}.log'
command=['bash','--noprofile','--norc','-c',
 'source /opt/ros/humble/setup.bash && source /home/jetmax/b03-fullflow-20261201/work/controller_ws/install/local_setup.bash && exec /home/jetmax/b03-fullflow-20261201/venv/bin/python -B -X utf8 /home/jetmax/b03-fullflow-20261201/tools/test_native_ros.py']
result={'status':'RUNNING','pid':os.getpid(),'started':time.time(),
 'test_file_sha256':hashlib.sha256((root/'tools/test_native_ros.py').read_bytes()).hexdigest(),
 'stages':[{'name':'native-ros','command':command,'cwd':str(root),'log':str(log)}],
 'domain':89,'localhost_only':True,'backend':'memory_test_server','real_hardware_goals_sent':0}
def save():
 text=json.dumps(result,indent=2)+'\n';state.write_text(text);latest.write_text(text)
save()
env=os.environ.copy()
env.update(ROS_DOMAIN_ID='89',ROS_LOCALHOST_ONLY='1',RMW_IMPLEMENTATION='rmw_cyclonedds_cpp',PYTHONDONTWRITEBYTECODE='1')
with log.open('wb') as output:
 try:
  child=subprocess.run(command,cwd=root,env=env,stdout=output,stderr=subprocess.STDOUT,timeout=300)
  code=child.returncode
 except subprocess.TimeoutExpired:code=124
text=log.read_text(errors='replace')
match=re.search(r'Ran (\d+) tests? in ([\d.]+)s',text)
if match:result['tests_run']=int(match[1]);result['seconds']=float(match[2])
result['stages'][0]['exit']=code
result.update(status='PASS' if code==0 else 'FAILED',finished=time.time())
save()
'''.replace('ATTEMPT',str(attempt))
script=root/'tools'/f'native_ros_job_{attempt:02}.py';script.write_text(runner)
with (root/'evidence/native-ros-launch.log').open('ab') as output:
    child=subprocess.Popen(['python3','-B',str(script)],stdin=subprocess.DEVNULL,
                           stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
print(json.dumps({'started_pid':child.pid,'attempt':attempt,'state':str(latest)},indent=2))
