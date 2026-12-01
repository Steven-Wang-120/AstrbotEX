from pathlib import Path
import ast,re
root=Path(__file__).resolve().parent
source=(root/'26_final_full_02.py').read_text(encoding='utf-8')
source=source.replace('final-02','final-03').replace('hashes-02','hashes-03').replace('job_02','job_03').replace('1652','1654')
source=source.replace('evidence/registry-focused.json','evidence/round03-focused-02.json')
source=source.replace("assert json.loads((root/'evidence/lifecycle-focused.json').read_text())['exit']==0",
 "assert json.loads((root/'evidence/linux-full-final-02.json').read_text())['status']=='FAILED'")
(root/'31_final_full_03.py').write_text(source,encoding='utf-8')
p=root/'22_export.py'
source=p.read_text(encoding='utf-8').replace('final-02','final-03').replace('hashes-02','hashes-03').replace('1652','1654')
source=source.replace("'tests/test_action_runtime_integration.py'}","'tests/test_action_runtime_integration.py','astrbot_ex/core/decision/config.py','tests/test_decision_management_http.py','tests/test_snapshot_integration_review.py'}")
p.write_text(source,encoding='utf-8')
p=root/'build_linux_delivery.py'
source=p.read_text(encoding='utf-8').replace('final-02','final-03').replace('native-ros-04','native-ros-05').replace('1652','1654')
source=re.sub(r'(?<![a-zA-Z0-9])64(?![a-zA-Z0-9])','66',source)
source=re.sub(r'(?<![a-zA-Z0-9])14(?![a-zA-Z0-9])','17',source)
source=source.replace('7份产品文件及7份测试文件','8份产品文件及9份测试文件').replace('7份产品文件和7份测试文件','8份产品文件和9份测试文件').replace('7份产品与7份测试','8份产品与9份测试')
source=source.replace('停止时已选后台步骤的有界收束。','停止时已选后台步骤的有界收束、配置CAS检查与写入互斥、unknown提交前关闭准入。')
source=source.replace('1650项整轮仅一个停止竞态失败均原样归档。','1650项整轮一个停止竞态失败、1652项整轮三个失败均原样归档；后者已补两个产品反例，修正期限夹具同步，88项定向通过。')
p.write_text(source,encoding='utf-8')
for name in ['31_final_full_03.py','22_export.py','build_linux_delivery.py']:
 ast.parse((root/name).read_text(encoding='utf-8'))
print('Prepared guarded 1654-test runner, 17-file export and 66-file cumulative package')
