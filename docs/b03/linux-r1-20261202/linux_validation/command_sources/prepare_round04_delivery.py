from pathlib import Path
import ast,re
root=Path(__file__).resolve().parent
source=(root/'31_final_full_03.py').read_text(encoding='utf-8')
source=source.replace('final-03','final-04').replace('hashes-03','hashes-04').replace('job_03','job_04')
source=source.replace("assert not (root/'evidence/linux-full-final-04.json').exists()",
 "assert json.loads((root/'evidence/cancel-debug.json').read_text())['exit']==0\nassert json.loads((root/'evidence/linux-full-final-03.json').read_text())['status']=='FAILED'\nassert not (root/'evidence/linux-full-final-04.json').exists()")
source=source.replace('before=hashes()',"before=hashes()\nprior=json.loads((root/'evidence/final-tested-source-hashes-03.json').read_text())\nassert {n for n in before if before[n]!=prior.get(n)}=={'tests/wiring_fixture.py','tests/test_decision_cancel_lease.py'}, 'only the two reviewed fixtures may change'")
(root/'37_final_full_04.py').write_text(source,encoding='utf-8')
p=root/'22_export.py'
source=p.read_text(encoding='utf-8').replace('final-03','final-04').replace('hashes-03','hashes-04')
source=source.replace("'tests/test_snapshot_integration_review.py'}","'tests/test_snapshot_integration_review.py','tests/wiring_fixture.py','tests/test_decision_cancel_lease.py'}")
p.write_text(source,encoding='utf-8')
for name in ['build_linux_delivery.py','32_final_runtime.py','06_status.py']:
 p=root/name
 source=p.read_text(encoding='utf-8').replace('final-03','final-04')
 if name=='build_linux_delivery.py':
  source=re.sub(r'(?<![a-zA-Z0-9])66(?![a-zA-Z0-9])','68',source)
  source=re.sub(r'(?<![a-zA-Z0-9])17(?![a-zA-Z0-9])','19',source)
  source=source.replace('9份测试','11份测试')
  source=source.replace('88项定向通过。原生首轮','88项定向通过。其后1654项第03轮的两个失败也保留，均为测试协调/收尾问题，修正后两个用例各20次共40次通过；产品文件与第03轮完全相同。原生首轮')
  source=source.replace('原目标恢复48项；生命周期71项含原启动/停止竞态20次。','原目标恢复48项；生命周期71项含原启动/停止竞态20次；88项定向与取消/租约40次复验。')
 p.write_text(source,encoding='utf-8')
p=root/'refresh_review_artifacts.py'
source=p.read_text(encoding='utf-8').replace('len(changed)==17','len(changed)==19')
p.write_text(source,encoding='utf-8')
for p in root.glob('*.py'):ast.parse(p.read_text(encoding='utf-8'))
print('Prepared 1654-test final-04 with product-unchanged guard; 19-file delta / 68-file cumulative package')
