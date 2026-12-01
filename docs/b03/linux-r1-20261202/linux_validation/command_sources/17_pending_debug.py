from pathlib import Path
import subprocess
import sys
root=Path.home()/'b03-fullflow-20261201'
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-m','unittest',
 'tests.test_action_dispatcher.DispatcherTests.test_pending_report_fails_if_handler_never_returns_before_timeout','-v'],
 cwd=root/'work/repo',capture_output=True,timeout=30)
(root/'evidence/pending-handler-isolated.log').write_bytes(p.stdout+p.stderr)
print((p.stdout+p.stderr).decode());sys.exit(p.returncode)
