
import json,os,subprocess,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
state=root/'evidence/controller-build.json'
command=['bash','--noprofile','--norc','-c',
 'source /opt/ros/humble/setup.bash && exec colcon build --executor sequential --packages-select jetmax_joint_interfaces jetmax_joint_nodes --cmake-args -DPython3_EXECUTABLE=/usr/bin/python3 -DBUILD_TESTING=OFF']
result={'status':'RUNNING','pid':os.getpid(),'started':time.time(),'stages':[{
 'name':'isolated-controller-build','command':command,'cwd':str(root/'work/controller_ws'),
 'log':str(root/'evidence/controller-build.log')}],'hardware_started':False}
state.write_text(json.dumps(result,indent=2)+'\n')
env=os.environ.copy();env.update(CMAKE_BUILD_PARALLEL_LEVEL='1',ROS_DOMAIN_ID='89',ROS_LOCALHOST_ONLY='1',PYTHONDONTWRITEBYTECODE='1')
with (root/'evidence/controller-build.log').open('wb') as log:
 try:
  p=subprocess.run(command,cwd=root/'work/controller_ws',env=env,stdout=log,stderr=subprocess.STDOUT,timeout=300)
  code=p.returncode
 except subprocess.TimeoutExpired:code=124
result['stages'][0]['exit']=code
result.update(status='PASS' if code==0 else 'FAILED',finished=time.time())
state.write_text(json.dumps(result,indent=2)+'\n')
