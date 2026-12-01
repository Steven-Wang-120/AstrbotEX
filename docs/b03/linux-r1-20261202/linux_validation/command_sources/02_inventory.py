import base64
import json
import os
from pathlib import Path
import subprocess

def run(argv, timeout=20):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return {'argv':argv,'exit':p.returncode,'stdout':p.stdout[:15000],'stderr':p.stderr[:1000]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'argv':argv,'error':type(exc).__name__}

home = Path.home()
root = home / 'astrex'
result = {'target_exists':(home/'b03-fullflow-20261201').exists(), 'trees':[], 'ros_processes':[], 'instructions':{}, 'git':[]}
for p in [root/'AGENTS.md']:
    if p.is_file(): result['instructions'][str(p)] = p.read_text()
if root.is_dir():
    for path in sorted(root.iterdir()):
        if path.is_dir() and not path.name.startswith('.'):
            try:
                children = sorted(p.name for p in path.iterdir())[:20]
            except PermissionError:
                children = ['PERMISSION_DENIED_LEFT_UNCHANGED']
            result['trees'].append({'path':str(path),'children':children})
    for parent, directories, files in os.walk(root):
        rel = Path(parent).relative_to(root)
        directories[:] = [n for n in directories if not n.startswith('.') and n not in ('data','node_modules','__pycache__','site-packages','build','log')]
        if len(rel.parts)>3:
            directories[:] = []
            continue
        if '.git' in files or (Path(parent)/'.git').is_dir():
            result['git'].append({'path':parent,'head':run(['git','-C',parent,'rev-parse','HEAD']),
                                  'status':run(['git','-C',parent,'status','--short'])})
        if 'AGENTS.md' in files:
            result['instructions'][str(Path(parent)/'AGENTS.md')] = (Path(parent)/'AGENTS.md').read_text()
        if len(result['git'])>=15: break
for proc in Path('/proc').iterdir():
    if not proc.name.isdigit(): continue
    try:
        fields = (proc/'environ').read_bytes().split(b'\0')
        env = {}
        for item in fields:
            key, sep, value = item.partition(b'=')
            if key in (b'ROS_DOMAIN_ID',b'ROS_DISTRO',b'RMW_IMPLEMENTATION',b'AMENT_PREFIX_PATH'):
                env[key.decode()] = value.decode(errors='replace')
        if env:
            result['ros_processes'].append({'pid':int(proc.name),'name':(proc/'comm').read_text().strip(),
                                           'cwd':os.readlink(proc/'cwd'),'ros_env':env})
    except (OSError,PermissionError): pass
code = '''import importlib.util,json,os,sys
from pathlib import Path
import rclpy
from ament_index_python.packages import get_packages_with_prefixes
packages=get_packages_with_prefixes()
print(json.dumps({'python':sys.version,'rclpy':rclpy.__file__,'ros_distro':os.environ.get('ROS_DISTRO'),'rmw':os.environ.get('RMW_IMPLEMENTATION'),'packages':{k:v for k,v in packages.items() if any(t in k for t in ['jetmax','example_interfaces','test_msgs','rclpy','action_msgs'])}},indent=2))
'''
encoded = base64.b64encode(code.encode()).decode()
result['humble'] = run(['bash','--noprofile','--norc','-c',
    "source /opt/ros/humble/setup.bash && python3 -B -c \"import base64;exec(base64.b64decode('"+encoded+"'))\""],30)
print(json.dumps(result,ensure_ascii=False,indent=2))
