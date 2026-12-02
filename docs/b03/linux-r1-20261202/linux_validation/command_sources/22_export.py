import hashlib
import json
from pathlib import Path
import tarfile
import re

root=Path.home()/'b03-fullflow-20261201'
final=json.loads((root/'evidence/linux-full-final-06.json').read_text())
assert final['status']=='PASS' and final['tests_run']==1654
native=json.loads((root/'evidence/native-ros.json').read_text())
assert native['status']=='PASS' and native['tests_run']==12
for stage in final['stages']+native['stages']:
    assert stage['exit']==0
    log=Path(stage['log']).read_text(errors='strict')
    assert re.search(r'^OK$',log,re.MULTILINE),stage['log']
    assert not re.search(r'^OK \(skipped=',log,re.MULTILINE),stage['log']
baseline=root/'input/B03_FULLFLOW_20261201/repo'
work=root/'work/repo'
expected={
 'astrbot_ex/core/actions/dispatcher.py','astrbot_ex/core/actions/ledger.py',
 'astrbot_ex/core/decision/backends/jev.py','astrbot_ex/core/decision/backends/laya.py',
 'astrbot_ex/core/environments/target_registry.py','tests/segment_crash_helper.py',
 'tests/test_action_dispatcher.py','tests/test_action_ledger.py','tests/test_provider_connection.py',
 'tests/test_terminal_snapshot.py','tests/test_target_registry.py',
 'astrbot_ex/core/plugin_actor.py','astrbot_ex/core/plugin_registry.py','tests/test_action_runtime_integration.py','astrbot_ex/core/decision/config.py','tests/test_decision_management_http.py','tests/test_snapshot_integration_review.py','tests/wiring_fixture.py','tests/test_decision_cancel_lease.py','tests/test_decision_journal.py','tests/test_decision_replanning.py','tests/test_b07_shadow_acceptance.py'}
changed=set()
for path in work.rglob('*'):
    if not path.is_file() or '__pycache__' in path.parts:continue
    relative=path.relative_to(work).as_posix();old=baseline/relative
    if not old.is_file() or path.read_bytes()!=old.read_bytes():changed.add(relative)
assert changed==expected,{'unexpected':sorted(changed-expected),'missing':sorted(expected-changed)}
tested=json.loads((root/'evidence/final-tested-source-hashes-06.json').read_text())
for relative,sha in tested.items():assert hashlib.sha256((work/relative).read_bytes()).hexdigest()==sha,relative
manifest={'workspace':str(root),'source_base':'G05 / 6fc2ebce7471e46016843ee10ee4f6ebd1993d6d',
 'acceptance':'LINUX_SOFTWARE_AND_ISOLATED_NATIVE_ROS_ONLY','software':final,'native':native,
 'files':[{'path':n,'sha256':hashlib.sha256((work/n).read_bytes()).hexdigest(),'bytes':(work/n).stat().st_size}
          for n in sorted(changed)],'production_replaced':False,'real_hardware_goals_sent':0}
receipt=root/'evidence/LINUX_DELIVERY_FILES.json';receipt.write_text(json.dumps(manifest,indent=2)+'\n')
archive=root/'B03_LINUX_RESULTS_20261201.tar.gz'
assert not archive.exists()
entries={}
with tarfile.open(archive,'w:gz') as tar:
    for relative in sorted(changed):
        p=work/relative;name='changes/'+relative;tar.add(p,arcname=name,recursive=False);entries[name]=hashlib.sha256(p.read_bytes()).hexdigest()
    for directory in ['evidence','tools']:
        for path in sorted((root/directory).rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:
                name=path.relative_to(root).as_posix();tar.add(path,arcname=name,recursive=False);entries[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    source=root/'work/controller_ws/src'
    for path in sorted(source.rglob('*')):
        if path.is_file():
            name='reference/controller_0.3.0/'+path.relative_to(source).as_posix()
            tar.add(path,arcname=name,recursive=False);entries[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    for name in ['PROGRESS.md','WORKSPACE.json']:
        p=root/name;tar.add(p,arcname=name,recursive=False);entries[name]=hashlib.sha256(p.read_bytes()).hexdigest()
    data=json.dumps({'files':entries},indent=2).encode()
    import io
    info=tarfile.TarInfo('EXPORT_SHA256.json');info.size=len(data)
    tar.addfile(info,io.BytesIO(data))
print(json.dumps({'archive':str(archive),'sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),
                  'bytes':archive.stat().st_size,'files':len(entries),'changed_product_and_test_files':len(changed)},indent=2))
