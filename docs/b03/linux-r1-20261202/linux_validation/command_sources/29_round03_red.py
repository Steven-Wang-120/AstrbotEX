import json,subprocess
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
names=['tests.test_decision_management_http.DecisionManagementHTTPTests.test_concurrent_cas_waits_for_in_progress_publication_without_storage_fault',
       'tests.test_snapshot_integration_review.AdmissionRejectionReviewTest.test_unresolved_rejection_closes_gate_before_ledger_wait']
cmd=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-m','unittest',*names,'-v']
p=subprocess.run(cmd,cwd=root/'work/repo',capture_output=True,timeout=60)
text=p.stdout+p.stderr
(root/'evidence/round03-red-02.log').write_bytes(text)
print(text.decode())
assert p.returncode==1
assert b'FAILED (failures=2)' in text
(root/'evidence/round03-red.json').write_text(json.dumps({'exit':p.returncode,'expected_failures':2,'names':names},indent=2)+'\n')
