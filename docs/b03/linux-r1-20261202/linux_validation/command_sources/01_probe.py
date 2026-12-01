import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

def run(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=15)
        return {'argv': argv, 'exit': result.returncode, 'stdout': result.stdout[:10000], 'stderr': result.stderr[:1500]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'argv': argv, 'error': type(exc).__name__}

home = Path.home()
result = {
    'hostname': platform.node(), 'machine': platform.machine(), 'python': sys.version,
    'home': str(home), 'cwd': os.getcwd(), 'uid': os.getuid(),
    'os_release': Path('/etc/os-release').read_text(),
    'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
    'rclpy_spec': str(importlib.util.find_spec('rclpy')),
    'ros_installs': sorted(str(p) for p in Path('/opt/ros').glob('*')),
    'environment': {k: os.environ.get(k) for k in ['ROS_DISTRO','ROS_DOMAIN_ID','RMW_IMPLEMENTATION','AMENT_PREFIX_PATH']},
    'home_directories': sorted(p.name for p in home.iterdir() if p.is_dir() and not p.name.startswith('.')),
    'disk': shutil.disk_usage(str(home))._asdict(),
    'commands': [run(['uname','-sm']), run(['ps','-eo','pid,comm']), run(['systemctl','--user','list-units','--type=service','--state=running','--no-pager','--no-legend'])],
    'instructions': {}, 'candidates': [],
}
for ancestor in [Path('/'), home.parent, home]:
    path = ancestor / 'AGENTS.md'
    if path.is_file():
        result['instructions'][str(path)] = path.read_text()
for folder in [home/'Code', home/'code', home/'workspace', home/'workspaces', home/'ros2_ws', home/'dev_ws', home/'AstrbotEX', home/'EXplugin', home/'jetmax_control', Path('/opt/jetmax')]:
    if folder.is_dir():
        result['candidates'].append({'path':str(folder),'children':sorted(p.name for p in folder.iterdir())[:80],
                                     'git':run(['git','-C',str(folder),'status','--short'])})
print(json.dumps(result, ensure_ascii=False, indent=2))
