import base64,hashlib,json,sys
from pathlib import Path
root=Path(__file__).resolve().parent
before={n:[v] for n,v in json.loads((root/'reviews/round03_before/hashes.json').read_text()).items()}
for snapshot in root.glob('reviews/round0[456]_before/hashes.json'):
 for n,v in json.loads(snapshot.read_text()).items():
  before.setdefault(n,[]).append(v)
for log in root.glob('28_sync*.stdout.log'):
 for line in log.read_text().splitlines():
  pieces=line.split()
  if len(pieces)==2 and pieces[0] in before and len(pieces[1])==64:
   before[pieces[0]].append(pieces[1])
names=sys.argv[1:]
payload={n:{'before':before[n],'data':base64.b64encode((root/'work/repo'/n).read_bytes()).decode()} for n in names}
code='''from pathlib import Path
import base64,hashlib,json
root=Path.home()/'b03-fullflow-20261201'
assert json.loads((root/'evidence/linux-full-final-02.json').read_text())['status']!='RUNNING'
state=root/'evidence/linux-full-final-03.json'
assert not state.exists() or json.loads(state.read_text())['status']!='RUNNING'
state=root/'evidence/linux-full-final-04.json'
assert not state.exists() or json.loads(state.read_text())['status']!='RUNNING'
state=root/'evidence/linux-full-final-05.json'
assert not state.exists() or json.loads(state.read_text())['status']!='RUNNING'
state=root/'evidence/linux-full-final-06.json'
assert not state.exists() or json.loads(state.read_text())['status']!='RUNNING'
payload=PAYLOAD
for name,item in payload.items():
 path=root/'work/repo'/name;data=base64.b64decode(item['data'])
 sha=hashlib.sha256(data).hexdigest()
 assert hashlib.sha256(path.read_bytes()).hexdigest() in item['before']+[sha],name
 path.write_bytes(data)
 print(name,sha)
'''.replace('PAYLOAD',repr(payload))
(root/'28_sync_round03.py').write_text(code,encoding='utf-8')
print('Prepared',len(names),'guarded source updates')
