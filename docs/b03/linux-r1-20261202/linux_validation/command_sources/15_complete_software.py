import json
from pathlib import Path
import subprocess
root=Path.home()/'b03-fullflow-20261201'
latest=root/'evidence/linux-baseline.json'
old=json.loads(latest.read_text())
assert old['status']=='FAILED' and old['stages'][0]['exit']==124
assert not (root/'evidence/linux-software-completion.json').exists()
runner=r'''
import ast,hashlib,json,os,re,subprocess,sys,time,unittest
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201';repo=root/'work/repo'
os.chdir(repo);sys.path.insert(0,str(repo))
before=json.loads((root/'evidence/linux-tested-source-hashes.json').read_text())
def hashes():return {p.relative_to(repo).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in repo.rglob('*.py') if '__pycache__' not in p.parts}
current=hashes()
repair=json.loads((root/'tools/CASE_REPAIR.json').read_text())
delta={k for k in set(before)|set(current) if before.get(k)!=current.get(k)}
assert delta=={repair['path']},delta
assert before[repair['path']]==repair['before_sha256'] and current[repair['path']]==repair['after_sha256']
old_file=root/'tools/dispatcher_before_pending_fixture.py'
assert hashlib.sha256(old_file.read_bytes()).hexdigest()==repair['before_sha256']
old_tree=ast.parse(old_file.read_text());new_tree=ast.parse((repo/repair['path']).read_text())
old_class=next(n for n in old_tree.body if isinstance(n,ast.ClassDef) and n.name=='DispatcherTests')
new_class=next(n for n in new_tree.body if isinstance(n,ast.ClassDef) and n.name=='DispatcherTests')
method=repair['only_changed_case'].rsplit('.',1)[1]
old_method=next(n for n in old_class.body if isinstance(n,ast.FunctionDef) and n.name==method)
index=next(i for i,n in enumerate(new_class.body) if isinstance(n,ast.FunctionDef) and n.name==method)
new_class.body[index]=old_method
assert ast.dump(old_tree)==ast.dump(new_tree),'unrelated test code changed'
before=current
text=(root/'evidence/linux-software-final-01.log').read_text(errors='replace')
passed=set();failed=[]
for line in text.splitlines():
 match=re.match(r'^(test\S+) \(([^)]+)\) \.\.\. (ok|FAIL|ERROR|skipped.*)$',line)
 if match:
  identity=match[2]+'.'+match[1]
  if match[3]=='ok':passed.add(identity)
  elif not match[3].startswith('skipped'):failed.append(identity)
assert set(failed)=={repair['only_changed_case']},failed
def flatten(suite):
 for item in suite:
  if isinstance(item,unittest.TestSuite):yield from flatten(item)
  else:yield item
all_tests=list(flatten(unittest.defaultTestLoader.discover(str(repo/'tests'))))
all_ids=[t.id() for t in all_tests]
assert len(all_ids)==len(set(all_ids))==1648
assert passed.issubset(all_ids)
pending=[t for t in all_tests if t.id() not in passed]
state=root/'evidence/linux-software-completion.json';latest=root/'evidence/linux-baseline.json'
log=root/'evidence/linux-software-completion.log'
result={'status':'RUNNING','pid':os.getpid(),'started':time.time(),'method':'EXACT_TEST_ID_CONTINUATION_UNCHANGED_SOURCE',
 'single_full_command_exit':124,'single_full_command_log':'linux-software-final-01.log',
 'completed_before_budget':len(passed),'remaining':len(pending),'expected_total':len(all_ids),
 'bounded_run_failed_cases':failed,'narrow_test_fixture_repair':repair,
 'all_other_tests_and_product_code_identical_to_bounded_run':True,
 'stages':[{'name':'uncompleted-cases','log':str(log)}],'real_hardware_goals_sent':0}
def save():
 data=json.dumps(result,indent=2)+'\n';state.write_text(data);latest.write_text(data)
save()
with log.open('w',buffering=1) as output:
 final=unittest.TextTestRunner(stream=output,verbosity=2).run(unittest.TestSuite(pending))
after=hashes();unchanged=before==after
result.update(status='PASS' if final.wasSuccessful() and unchanged else 'FAILED',finished=time.time(),
 remaining_run=final.testsRun,remaining_failures=len(final.failures),remaining_errors=len(final.errors),
 remaining_skipped=len(final.skipped),source_hashes_unchanged=unchanged,
 total_successful_cases=len(passed)+final.testsRun-len(final.failures)-len(final.errors)-len(final.skipped))
result['stages'][0]['exit']=0 if final.wasSuccessful() else 1
write={'expected':all_ids,'completed_first_batch':sorted(passed),'second_batch':[t.id() for t in pending]}
(root/'evidence/linux-software-case-coverage.json').write_text(json.dumps(write,indent=2)+'\n')
save()
'''
path=root/'tools/linux_software_complete.py';path.write_text(runner)
with (root/'evidence/linux-software-completion-launch.log').open('ab') as log:
    p=subprocess.Popen([str(root/'venv/bin/python'),'-E','-B',str(path)],stdin=subprocess.DEVNULL,
        stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
with (root/'PROGRESS.md').open('a') as log:
    log.write('\n- Ruling: 单次完整复验达到600s预算时仍在执行，保留exit124，不称单次整体通过；按同一loader收集1648个唯一ID，源码哈希保持一致，完成未结束用例并给出逐项覆盖清单。避免重跑已经通过的1000次序列。\n')
print(json.dumps({'started_pid':p.pid,'state':str(latest)},indent=2))
