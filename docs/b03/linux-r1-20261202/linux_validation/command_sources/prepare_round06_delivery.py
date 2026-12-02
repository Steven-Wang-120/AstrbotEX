from pathlib import Path
import ast
root=Path(__file__).resolve().parent
source=(root/'43_final_full_05.py').read_text(encoding='utf-8').replace('final-05','final-06').replace('hashes-05','hashes-06').replace('job_05','job_06')
source=source.replace("assert not (root/'evidence/linux-full-final-06.json').exists()","assert json.loads((root/'evidence/linux-full-final-05.json').read_text())['status']=='FAILED'\nassert json.loads((root/'evidence/round06-focused.json').read_text())['exit']==0\nassert not (root/'evidence/linux-full-final-06.json').exists()")
source=source.replace("prior=json.loads((root/'evidence/final-tested-source-hashes-04.json').read_text())","prior=json.loads((root/'evidence/final-tested-source-hashes-05.json').read_text())")
source=source.replace("{'tests/test_decision_journal.py','tests/test_decision_replanning.py','tests/test_b07_shadow_acceptance.py'}, 'only the three reviewed test files may change'","{'tests/test_action_dispatcher.py'}, 'only the reviewed dispatcher fixture may change'")
(root/'46_final_full_06.py').write_text(source,encoding='utf-8')
for name in ['22_export.py','build_linux_delivery.py','32_final_runtime.py','06_status.py']:
 p=root/name;source=p.read_text(encoding='utf-8').replace('final-05','final-06').replace('hashes-05','hashes-06')
 if name=='build_linux_delivery.py':
  source=source.replace("ROOT=Path('D:/Code/B03_FULLFLOW_20261201_LINUX_R1')","ROOT=Path('D:/Code/B03_FULLFLOW_20261202_LINUX_R1')")
  source=source.replace('最终整轮只扩展结果打印','第05轮648.294秒1653通过、1错误：200个命令建场越过5秒上下文TTL。该功能用例固定逻辑时钟后，600个命令及两项独立真实期限反例通过；第06轮只改该测试文件，产品仍相同。最终整轮只扩展结果打印')
  source=source.replace("Path('C:/Users/33235/Desktop/B03_全流程切Linux交接_20261201.md')]:","Path('C:/Users/33235/Desktop/B03_全流程切Linux交接_20261201.md'),Path('C:/Users/33235/Desktop/B03_全流程Linux交接_20261202.md')]:")
 p.write_text(source,encoding='utf-8')
p=root/'refresh_review_artifacts.py'
source=p.read_text(encoding='utf-8').replace("['_slow_deferred_cleanup','test_canceled_deferred_report_does_not_strand_terminal_cleanup']","['_slow_deferred_cleanup','test_a01_two_owners_100_each_isolated','test_canceled_deferred_report_does_not_strand_terminal_cleanup']")
p.write_text(source,encoding='utf-8')
for p in root.glob('*.py'):ast.parse(p.read_text(encoding='utf-8'))
print('Prepared final-06, one test file changed; final delivery dated 2026-12-02')
