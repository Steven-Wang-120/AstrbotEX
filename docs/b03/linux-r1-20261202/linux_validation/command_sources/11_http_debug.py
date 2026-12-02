from pathlib import Path
import subprocess
import sys
root=Path.home()/'b03-fullflow-20261201'
code=r'''
import traceback,unittest
from astrbot_ex.core.decision.backends import jev,laya
from tests.test_provider_connection import ProviderConnectionTests
def traced(original):
 def call(*args,**kwargs):
  try:return original(*args,**kwargs)
  except BaseException:
   traceback.print_exc()
   raise
 return call
jev._http_transport=traced(jev._http_transport)
laya._http_transport=traced(laya._http_transport)
suite=unittest.TestSuite([ProviderConnectionTests('test_native_backend_reuses_http11_between_model_calls')])
r=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not r.wasSuccessful())
'''
p=subprocess.run([str(root/'venv/bin/python'),'-E','-B','-c',code],cwd=root/'work/repo',
                 stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=60)
(root/'evidence/http-debug.log').write_bytes(p.stdout)
print(p.stdout.decode())
sys.exit(p.returncode)
