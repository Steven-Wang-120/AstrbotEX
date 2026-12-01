import json
from pathlib import Path
import subprocess
import sys
root=Path.home()/'b03-fullflow-20261201'
code=r'''
import unittest
names=['tests.test_action_runtime_integration','tests.test_runtime_actor_integration','tests.test_plugin_actor',
       'tests.test_plugin_registry_actions','tests.test_local_plugin_action_lifecycle']
suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(n) for n in names)
for _ in range(20):
 suite.addTest(unittest.defaultTestLoader.loadTestsFromName('tests.test_action_runtime_integration.ActionRuntimeIntegrationTest.test_controller_start_stop_race_does_not_commit_running'))
r=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not r.wasSuccessful())
'''
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-c',code],cwd=root/'work/repo',capture_output=True,timeout=180)
data=p.stdout+p.stderr
(root/'evidence/lifecycle-focused.log').write_bytes(data)
(root/'evidence/lifecycle-focused.json').write_text(json.dumps({'exit':p.returncode,'old_race_repeats':20},indent=2)+'\n')
print(data.decode()[-3500:]);sys.exit(p.returncode)
