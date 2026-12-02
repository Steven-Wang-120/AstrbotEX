import subprocess,json,sys
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
for directory in [Path('/'),Path('/home'),Path('/home/jetmax'),root,root/'work',root/'work/repo',root/'work/repo/tests']:
 path=directory/'AGENTS.md'
 if path.is_file():raise RuntimeError('New instructions require inspection: '+str(path))
code=r'''
import unittest
names=['tests.test_action_dispatcher.DispatcherTests.test_a01_two_owners_100_each_isolated']*3+[
 'tests.test_action_dispatcher.DispatcherTests.test_context_ttl_expires_while_actor_queued',
 'tests.test_action_dispatcher.DispatcherTests.test_a10_expired_while_actor_queued_and_observation_ages']
suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(n) for n in names)
r=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not r.wasSuccessful())
'''
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-X','utf8','-c',code],cwd=root/'work/repo',capture_output=True,timeout=150)
data=p.stdout+p.stderr
(root/'evidence/round06-focused.log').write_bytes(data)
(root/'evidence/round06-focused.json').write_text(json.dumps({'exit':p.returncode,'expected_tests':5,'owner_commands_tested':600},indent=2)+'\n')
print(data.decode()[-2200:]);sys.exit(p.returncode)
