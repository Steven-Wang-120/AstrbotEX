import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

root=Path.home()/'b03-fullflow-20261201'
baseline=json.loads((root/'evidence/linux-baseline.json').read_text())
assert baseline['status']=='PASS', 'Finish the software baseline before the next acceptance stage'
state=root/'evidence/controller-build.json'
if state.exists():
    print(state.read_text());raise SystemExit(0)
source=Path('/home/jetmax/astrex/jetmax-control/releases/0.3.0-0d2cb7b/source.tar.gz')
expected='fad64dc85f93f637c76bfb2ae1b8af2474ae9675987873a9568b56f0ed0f3c71'
assert hashlib.sha256(source.read_bytes()).hexdigest()==expected
ws=root/'work/controller_ws'
assert not ws.exists()
ws.mkdir()
files=[]
with tarfile.open(source) as tar:
    for member in tar.getmembers():
        assert not member.issym() and not member.islnk() and not member.isdev(),member.name
        assert (ws/member.name).resolve().is_relative_to(ws.resolve()),member.name
        if member.isfile():
            data=tar.extractfile(member).read()
            live=source.parent/member.name
            files.append({'path':member.name,'sha256':hashlib.sha256(data).hexdigest(),
                'same_as_current_release_src':live.is_file() and live.read_bytes()==data})
    tar.extractall(ws)
(root/'evidence/controller-source-0.3.0.json').write_text(json.dumps({
    'archive_sha256':expected,'source_archive':str(source),'isolated_source':str(ws),
    'interface_version':'0.3.0','release_directory_claim':'0.3.0-0d2cb7b',
    'upstream_full_commit_independently_verified':False,'contains_actual_owner_plugin':False,
    'files':files},indent=2)+'\n')
runner=r'''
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
'''
path=root/'tools/controller_build_job.py';path.write_text(runner)
with (root/'evidence/controller-build-launch.log').open('ab') as log:
    p=subprocess.Popen(['python3','-B',str(path)],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
print(json.dumps({'started_pid':p.pid,'state':str(state),'files':len(files),
                  'archive_matches_release_source':all(x['same_as_current_release_src'] for x in files)},indent=2))
