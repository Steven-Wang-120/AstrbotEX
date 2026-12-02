import json,subprocess,sys
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
code=r'''
import unittest
names=['tests.test_decision_management_http','tests.test_snapshot_integration_review',
 'tests.test_action_storage','tests.test_segment_crash_windows','tests.test_provider_config',
 'tests.test_action_dispatcher.DispatcherTests.test_canceled_deferred_report_does_not_strand_terminal_cleanup',
 'tests.test_action_dispatcher.DispatcherTests.test_canceled_deferred_report_does_not_strand_slow_actor_cleanup',
 'tests.test_action_dispatcher.DispatcherTests.test_deferred_report_cancel_race_does_not_strand_slow_actor_cleanup']
suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(n) for n in names)
for _ in range(20):
 suite.addTest(unittest.defaultTestLoader.loadTestsFromName('tests.test_decision_management_http.DecisionManagementHTTPTests.test_concurrent_cas_only_one_save_succeeds_and_old_write_cannot_overwrite'))
r=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not r.wasSuccessful())
'''
cmd=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-c',code]
p=subprocess.run(cmd,cwd=root/'work/repo',capture_output=True,timeout=180)
data=p.stdout+p.stderr
(root/'evidence/round03-focused-02.log').write_bytes(data)
(root/'evidence/round03-focused-02.json').write_text(json.dumps({'exit':p.returncode,'old_cas_repeats':20},indent=2)+'\n')
print(data.decode()[-5000:]);sys.exit(p.returncode)
