import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess

home = Path.home()
workspace = home / 'b03-fullflow-20261201'
marker = workspace / 'WORKSPACE.json'
if workspace.exists():
    assert marker.is_file() and json.loads(marker.read_text())['scope'] == 'B03_ISOLATED_LINUX_VALIDATION'
else:
    workspace.mkdir()
    marker.write_text(json.dumps({'scope':'B03_ISOLATED_LINUX_VALIDATION','production_replacement':False,
        'motion_authorized':False,'input_sha256':'a0a7481b4316d7a9aeb038eb55562dbb3b1efab1017c67efcc1b1b92f570adfb'},indent=2)+'\n')
for name in ('incoming','evidence','work','tools'):
    (workspace/name).mkdir(exist_ok=True)
result={'workspace':str(workspace),'dependencies':{n:importlib.util.find_spec(n) is not None for n in ['zmq','websockets','yaml','pytest','venv']},
        'controller_reference':{},'protected_processes':[]}
controller = home / 'astrex/jetmax-control/current'
if controller.exists():
    current = controller.resolve()
    result['controller_reference']={'current_resolved':str(current),'children':sorted(p.name for p in current.iterdir())[:35],
        'package_versions':[]}
    for parent,dirs,files in os.walk(current):
        dirs[:]=[n for n in dirs if n not in ('build','install','log','.git','__pycache__') and not n.startswith('.')]
        if len(Path(parent).relative_to(current).parts)>5: dirs[:]=[];continue
        if 'package.xml' in files:
            import xml.etree.ElementTree as ET
            p=Path(parent)/'package.xml';tree=ET.fromstring(p.read_text())
            result['controller_reference']['package_versions'].append({'path':str(p),'name':tree.findtext('name'),
                 'version':tree.findtext('version'),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
for pid in [3560,3562,3564,3885,3886,2631063,2840649,3434466]:
    proc=Path('/proc')/str(pid)
    if proc.exists():
        stat=(proc/'stat').read_text().rsplit(')',1)[1].split()
        result['protected_processes'].append({'pid':pid,'name':(proc/'comm').read_text().strip(),'start_ticks':stat[19]})
(workspace/'evidence/environment-before.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(result,ensure_ascii=False,indent=2))
