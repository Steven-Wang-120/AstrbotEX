from pathlib import Path
import hashlib,json,tarfile
root=Path(__file__).resolve().parent
receipt=json.loads((root/'22_export.stdout.log').read_text(encoding='utf-8'))
archive=root/'B03_LINUX_RESULTS_20261201.tar.gz'
sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
assert sha(archive)==receipt['sha256']
target=root/'export'
assert not target.exists()
target.mkdir()
with tarfile.open(archive,'r:gz') as tar:
 for member in tar.getmembers():
  assert member.isfile(),member.name
  assert (target/member.name).resolve().is_relative_to(target.resolve()),member.name
 tar.extractall(target,filter='data')
files=json.loads((target/'EXPORT_SHA256.json').read_text())['files']
for name,digest in files.items():assert sha(target/name)==digest,name
assert len(files)==receipt['files']
print(json.dumps({'files_verified':len(files),'archive_sha256':receipt['sha256'],'bytes':archive.stat().st_size},indent=2))
