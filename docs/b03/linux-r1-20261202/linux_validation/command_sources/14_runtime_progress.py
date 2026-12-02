import json
import os
from pathlib import Path
import time
root=Path.home()/'b03-fullflow-20261201'
state=json.loads((root/'evidence/linux-baseline.json').read_text())
result={'elapsed_seconds':round(time.time()-state['started'],1),'status':state['status'],'processes':[]}
parents={state['pid']}
for _ in range(3):
    for p in Path('/proc').iterdir():
        if not p.name.isdigit() or int(p.name) in parents:continue
        try:
            values=(p/'stat').read_text().rsplit(')',1)[1].split()
            if int(values[1]) in parents:
                parents.add(int(p.name))
                result['processes'].append({'pid':int(p.name),'state':values[0],
                    'name':(p/'comm').read_text().strip(),'cpu_ticks':int(values[11])+int(values[12]),
                    'wait_channel':(p/'wchan').read_text().strip()})
        except (OSError,PermissionError):pass
print(json.dumps(result,indent=2))
