from pathlib import Path
import json,shutil,hashlib
root=Path.home()/'b03-fullflow-20261201/evidence'
state=json.loads((root/'cancel-debug.json').read_text())
assert state['exit']==1
for suffix in ['log','json']:
 old=root/('cancel-debug.'+suffix);target=root/('cancel-debug-before.'+suffix)
 assert not target.exists()
 shutil.copy2(old,target)
 print(target.name,hashlib.sha256(target.read_bytes()).hexdigest())
