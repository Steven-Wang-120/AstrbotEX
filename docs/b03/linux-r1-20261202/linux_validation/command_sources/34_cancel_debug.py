from pathlib import Path
import subprocess,json,sys
root=Path.home()/'b03-fullflow-20261201'
code=r'''
import unittest,faulthandler,sys
from tests.test_decision_cancel_lease import CancelLeaseTests
class DiagnosticResult(unittest.TextTestResult):
 def addFailure(self,test,err):
  super().addFailure(test,err)
  print('FAILURE_DIAGNOSTICS',test.diagnostics(),flush=True)
  faulthandler.dump_traceback(file=sys.stderr)
 def addError(self,test,err):
  super().addError(test,err)
  print('ERROR_DIAGNOSTICS',test.diagnostics(),flush=True)
  faulthandler.dump_traceback(file=sys.stderr)
names=['test_active_cancel_one_terminal_with_original_structured_proof_and_replay','test_lease_missing_stop_proof_never_emits_timed_out_goal']
suite=unittest.TestSuite(CancelLeaseTests(n) for _ in range(20) for n in names)
r=unittest.TextTestRunner(verbosity=2,resultclass=DiagnosticResult).run(suite)
raise SystemExit(not r.wasSuccessful())
'''
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-X','utf8','-c',code],cwd=root/'work/repo',stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=180)
(root/'evidence/cancel-debug.log').write_bytes(p.stdout)
(root/'evidence/cancel-debug.json').write_text(json.dumps({'exit':p.returncode,'tests':40},indent=2)+'\n')
print(p.stdout.decode()[-9000:]);sys.exit(p.returncode)
