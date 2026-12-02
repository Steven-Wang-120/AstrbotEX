from pathlib import Path
import ast,re
root=Path(__file__).resolve().parent
source=(root/'37_final_full_04.py').read_text(encoding='utf-8')
source=source.replace('final-04','final-05').replace('hashes-04','hashes-05').replace('job_04','job_05')
source=source.replace("assert not (root/'evidence/linux-full-final-05.json').exists()",
 "assert json.loads((root/'evidence/round05-focused.json').read_text())['exit']==0\nassert json.loads((root/'evidence/round05-quick.json').read_text())['exit']==0\nassert json.loads((root/'evidence/linux-full-final-04.json').read_text())['status']=='FAILED'\nassert not (root/'evidence/linux-full-final-05.json').exists()")
source=source.replace("prior=json.loads((root/'evidence/final-tested-source-hashes-03.json').read_text())","prior=json.loads((root/'evidence/final-tested-source-hashes-04.json').read_text())")
source=source.replace("{'tests/wiring_fixture.py','tests/test_decision_cancel_lease.py'}, 'only the two reviewed fixtures may change'",
 "{'tests/test_decision_journal.py','tests/test_decision_replanning.py','tests/test_b07_shadow_acceptance.py'}, 'only the three reviewed test files may change'")
harness='''import unittest,traceback,sys
class LiveResult(unittest.TextTestResult):
 def addFailure(self,test,err):
  super().addFailure(test,err)
  self.stream.writeln('\\nFAIL: '+str(test))
  traceback.print_exception(*err,file=sys.stderr)
 def addError(self,test,err):
  super().addError(test,err)
  self.stream.writeln('\\nERROR: '+str(test))
  traceback.print_exception(*err,file=sys.stderr)
suite=unittest.defaultTestLoader.discover('tests')
result=unittest.TextTestRunner(verbosity=2,resultclass=LiveResult).run(suite)
raise SystemExit(not result.wasSuccessful())
'''
original="command=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-m','unittest','discover','-s','tests','-v']"
assert original in source
source=source.replace(original,"command=[str(root/'venv/bin/python'),'-E','-B','-X','utf8','-c',"+repr(harness)+"]")
(root/'43_final_full_05.py').write_text(source,encoding='utf-8')
p=root/'22_export.py'
source=p.read_text(encoding='utf-8').replace('final-04','final-05').replace('hashes-04','hashes-05')
source=source.replace("'tests/test_decision_cancel_lease.py'}","'tests/test_decision_cancel_lease.py','tests/test_decision_journal.py','tests/test_decision_replanning.py','tests/test_b07_shadow_acceptance.py'}")
p.write_text(source,encoding='utf-8')
for name in ['build_linux_delivery.py','32_final_runtime.py','06_status.py']:
 p=root/name;source=p.read_text(encoding='utf-8').replace('final-04','final-05')
 if name=='build_linux_delivery.py':
  source=re.sub(r'(?<![a-zA-Z0-9])68(?![a-zA-Z0-9])','71',source)
  source=re.sub(r'(?<![a-zA-Z0-9])19(?![a-zA-Z0-9])','22',source)
  source=source.replace('11份测试','14份测试')
  source=source.replace('产品文件与第03轮完全相同。原生首轮','产品文件与第03轮完全相同。第04轮2失败2错误（3个用例，含一次收尾失败）也保留；其后仅修改3个测试文件，66项定向通过，包括3例各20次重跑，并补5项最终协调复查。产品仍未变；最终整轮只扩展结果打印以便异常时立即保留堆栈，发现顺序及所有1654项不变。原生首轮')
  source=source.replace('88项定向与取消/租约40次复验。','88项定向、取消/租约40次复验、上层66项定向及5项最终协调复查。')
 p.write_text(source,encoding='utf-8')
p=root/'refresh_review_artifacts.py'
source=p.read_text(encoding='utf-8').replace('len(changed)==19','len(changed)==22')
p.write_text(source,encoding='utf-8')
for p in root.glob('*.py'):ast.parse(p.read_text(encoding='utf-8'))
print('Prepared final-05: same 1654 cases; immediate failure traces; only 3 test files changed; 22-file delta / 71 cumulative')
