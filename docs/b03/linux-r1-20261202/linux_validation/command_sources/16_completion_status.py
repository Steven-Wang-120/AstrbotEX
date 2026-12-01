import json
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
result={}
for name in ['linux-software-completion-launch.log','linux-software-completion.json','linux-software-completion.log']:
    p=root/'evidence'/name
    if p.is_file():result[name]=p.read_text(errors='replace')[-6000:]
print(json.dumps(result,indent=2))
