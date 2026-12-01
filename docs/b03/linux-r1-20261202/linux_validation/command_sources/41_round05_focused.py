from pathlib import Path
import subprocess,json,sys
root=Path.home()/'b03-fullflow-20261201'
code=r'''
import unittest
names=['tests.test_b07_shadow_acceptance',
 'tests.test_decision_journal.RealJournalControllerTests.test_disabled_sdk_real_start_collect_fault_latches_without_revoking_sdk',
 'tests.test_decision_journal.RealJournalControllerTests.test_shadow_sdk_real_start_sql_fault_latches_without_revoking_sdk',
 'tests.test_decision_replanning.DecisionReplanningTests.test_unknown_command_never_becomes_replan_feedback_or_success']
repeated=['tests.test_b07_shadow_acceptance.B07ShadowAcceptanceTests.test_existing_keep_choice_never_restarts_or_extends_goal_lease',*names[2:]]
suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(n) for n in names)
for _ in range(20):
 for name in repeated:suite.addTest(unittest.defaultTestLoader.loadTestsFromName(name))
r=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not r.wasSuccessful())
'''
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-X','utf8','-c',code],cwd=root/'work/repo',stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=240)
(root/'evidence/round05-focused.log').write_bytes(p.stdout)
(root/'evidence/round05-focused.json').write_text(json.dumps({'exit':p.returncode,'expected_tests':66,'repeats_per_failed_case':20},indent=2)+'\n')
print(p.stdout.decode()[-6000:]);sys.exit(p.returncode)
