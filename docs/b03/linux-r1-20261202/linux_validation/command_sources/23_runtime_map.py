import json
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
proc=Path('/proc/3434466')
result={'pid':3434466,'inspection':'READ_ONLY_PROCESS_PATHS','mapped_joint_libraries':[]}
if proc.exists():
    try:
        result['mapped_joint_libraries']=sorted({line.split()[-1] for line in (proc/'maps').read_text().splitlines()
            if 'jetmax_joint_' in line and '/' in line})
        args=(proc/'cmdline').read_bytes().split(b'\0')
        result['entry_scripts']=[a.decode() for a in args if a.endswith((b'/joint_nodes',b'/nodes.py'))]
    except PermissionError:result['scope']='permission_denied_no_elevation_attempted'
(root/'evidence/live-driver-loading-paths.json').write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps(result,indent=2))
