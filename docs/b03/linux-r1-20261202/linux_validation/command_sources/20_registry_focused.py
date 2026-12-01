import json
from pathlib import Path
import subprocess
import sys
root=Path.home()/'b03-fullflow-20261201'
command=[str(root/'venv/bin/python'),'-E','-B','-m','unittest',
 'tests.test_target_registry','tests.test_recovery_wiring','tests.test_b03_controlled_simulation','tests.test_recovery_coordinator','-v']
p=subprocess.run(command,cwd=root/'work/repo',capture_output=True,timeout=120)
data=p.stdout+p.stderr
(root/'evidence/registry-focused.log').write_bytes(data)
(root/'evidence/registry-focused.json').write_text(json.dumps({'command':command,'exit':p.returncode},indent=2)+'\n')
print(data.decode()[-1200:]);sys.exit(p.returncode)
