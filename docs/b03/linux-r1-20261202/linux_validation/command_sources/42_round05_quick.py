from pathlib import Path
import subprocess,json,sys
root=Path.home()/'b03-fullflow-20261201'
names=['tests.test_b07_shadow_acceptance',
 'tests.test_decision_journal.RealJournalControllerTests.test_shadow_sdk_real_start_sql_fault_latches_without_revoking_sdk',
 'tests.test_decision_replanning.DecisionReplanningTests.test_unknown_command_never_becomes_replan_feedback_or_success']
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-X','utf8','-m','unittest',*names,'-v'],cwd=root/'work/repo',capture_output=True,timeout=90)
data=p.stdout+p.stderr
(root/'evidence/round05-quick.log').write_bytes(data)
(root/'evidence/round05-quick.json').write_text(json.dumps({'exit':p.returncode,'expected_tests':5},indent=2)+'\n')
print(data.decode()[-2200:]);sys.exit(p.returncode)
