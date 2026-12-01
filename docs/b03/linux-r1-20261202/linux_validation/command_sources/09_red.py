import json
from pathlib import Path
import sqlite3
import subprocess
import sys
root=Path.home()/'b03-fullflow-20261201'
command=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-m','unittest',
 'tests.test_action_ledger.LedgerTests.test_python310_contention_without_native_code_is_counted_and_faulted',
 'tests.test_action_dispatcher.DispatcherTests.test_admission_that_expires_before_delivery_returns_one_timeout_without_actor_start','-v']
p=subprocess.run(command,cwd=root/'work/repo',stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=60)
(root/'evidence/linux-portability-red.log').write_bytes(p.stdout)
calls=[]
class ObserveConnection(sqlite3.Connection):
    def commit(self):
        calls.append('commit')
        return super().commit()
c=sqlite3.connect(':memory:',isolation_level=None,factory=ObserveConnection)
c.executescript('CREATE TABLE example(value INTEGER);')
c.close()
print(json.dumps({'red_exit':p.returncode,'python310_executescript_called_overridden_commit':calls,
                  'expected_failures':2},indent=2))
print(p.stdout.decode())
assert p.returncode!=0
