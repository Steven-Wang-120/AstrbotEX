import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET
root=Path.home()/'b03-fullflow-20261201'
old=json.loads((root/'evidence/environment-before.json').read_text())
result={'hostname':os.uname().nodename,'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
 'load_average':os.getloadavg(),'protected_processes':[],'controller_current':None,'installed_interfaces':[]}
for record in old['protected_processes']:
    p=Path('/proc')/str(record['pid'])
    current=dict(record)
    if p.exists():
        fields=(p/'stat').read_text().rsplit(')',1)[1].split()
        current['still_same_process']=fields[19]==record['start_ticks']
    else:current['still_same_process']=False
    result['protected_processes'].append(current)
controller=Path('/home/jetmax/astrex/jetmax-control/current')
if controller.exists():result['controller_current']=str(controller.resolve())
for base in [Path('/home/jetmax/astrex/jetmax-joints-20261127/install'),controller/'install']:
    p=base/'jetmax_joint_interfaces/share/jetmax_joint_interfaces/package.xml'
    if p.is_file():
        result['installed_interfaces'].append({'path':str(p),'resolved':str(p.resolve()),'version':ET.parse(p).findtext('version')})
(root/'evidence/runtime-before-native.json').write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps(result,indent=2))
