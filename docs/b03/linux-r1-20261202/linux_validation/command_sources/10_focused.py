import json
from pathlib import Path
import subprocess
import sys
root=Path.home()/'b03-fullflow-20261201'
names=[
 'tests.test_action_ledger.LedgerTests.test_python310_contention_without_native_code_is_counted_and_faulted',
 'tests.test_action_ledger.LedgerTests.test_sqlite_busy_health_reports_real_busy_result_code',
 'tests.test_action_dispatcher.DispatcherTests.test_admission_that_expires_before_delivery_returns_one_timeout_without_actor_start',
 'tests.test_action_dispatcher.DispatcherTests.test_expired_lease_queued_success_cannot_beat_watchdog',
 'tests.test_action_dispatcher.DispatcherTests.test_expired_lease_queued_failure_cannot_beat_watchdog',
 'tests.test_action_dispatcher.DispatcherTests.test_expired_lease_queued_unknown_cannot_beat_watchdog',
 'tests.test_terminal_snapshot.StorageMigrationTests',
 'tests.test_segment_crash_windows',
 'tests.test_provider_connection.ProviderConnectionTests.test_native_backend_reuses_http11_between_model_calls',
 'tests.test_decision_cancel_lease.CancelLeaseTests.test_original_task_owner_replay_rejected_after_new_task_binding',
]
command=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-m','unittest',*names,'-v']
p=subprocess.run(command,cwd=root/'work/repo',stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120)
(root/'evidence/linux-portability-focused.log').write_bytes(p.stdout)
(root/'evidence/linux-portability-focused.json').write_text(json.dumps({'exit':p.returncode,'command':command},indent=2)+'\n')
print(p.stdout.decode())
sys.exit(p.returncode)
