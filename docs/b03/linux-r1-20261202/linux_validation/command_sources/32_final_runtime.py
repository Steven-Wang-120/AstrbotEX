import json,os,time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
final=json.loads((root/'evidence/linux-full-final-06.json').read_text())
assert final['status']=='PASS' and final['tests_run']==1654
old=json.loads((root/'evidence/runtime-before-native.json').read_text())
result={'hostname':os.uname().nodename,'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
 'time':time.time(),'inspection':'READ_ONLY_NO_SERVICE_CHANGE','protected_processes':[],
 'service_replacement_issued':False,'real_hardware_goals_sent':0}
for record in old['protected_processes']:
 proc=Path('/proc')/str(record['pid'])
 item={'pid':record['pid'],'same_at_native_preflight':record['still_same_process'],'same_now':False}
 try:item['same_now']=(proc/'stat').read_text().rsplit(')',1)[1].split()[19]==record['start_ticks']
 except FileNotFoundError:pass
 result['protected_processes'].append(item)
result['boot_unchanged']=old['boot_id']==result['boot_id']
proc=Path('/proc/3434466')
result['driver_library_paths']=sorted({line.split()[-1] for line in (proc/'maps').read_text().splitlines() if 'jetmax_joint_' in line and '/' in line}) if proc.exists() else []
path=root/'evidence/runtime-after-final.json'
assert not path.exists()
path.write_text(json.dumps(result,indent=2)+'\n')
with (root/'PROGRESS.md').open('a') as output:
 output.write('\n- 最终linux-full-final-06：1654项一次完整运行通过，退出0，源文件哈希未变；native-ros-05：12项通过。88项定向、取消/租约40次、上层66项及最终5项复查均通过。\n- 本轮新增修补共8产品/14测试文件；累计71份。正在导出完整Linux R1包，正式启动store接线、实际owner迁移、联合停车、B04/AEB实接和现场仍待办。\n')
print(json.dumps(result,indent=2))
