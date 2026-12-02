import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import zipfile

root = Path.home()/'b03-fullflow-20261201'
archive = root/'incoming/B03_FULLFLOW_20261201.zip'
sha = hashlib.sha256(archive.read_bytes()).hexdigest()
assert sha == 'a0a7481b4316d7a9aeb038eb55562dbb3b1efab1017c67efcc1b1b92f570adfb'
package = root/'input/B03_FULLFLOW_20261201'
if not package.exists():
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None
        for name in z.namelist():
            p=(root/'input'/name).resolve()
            assert p.is_relative_to((root/'input').resolve()), name
        z.extractall(root/'input')
hashes = json.loads((package/'PACKAGE_SHA256.json').read_text())
for relative, expected in hashes.items():
    assert hashlib.sha256((package/relative).read_bytes()).hexdigest() == expected, relative
for name in ('repo','delivery'):
    target=root/'work'/name
    if not target.exists(): shutil.copytree(package/name,target)
venv=root/'venv'
if not (venv/'bin/python').is_file():
    subprocess.run(['python3','-m','venv','--system-site-packages',str(venv)],check=True)
controller = Path('/home/jetmax/astrex/jetmax-control/releases/0.3.0-0d2cb7b/source.tar.gz')
receipt = {'workspace':str(root),'package_hash':sha,'verified_files':len(hashes),
    'work_repo':str(root/'work/repo'),'venv':str(venv),
    'controller_source_sha256':hashlib.sha256(controller.read_bytes()).hexdigest(),
    'controller_source_bytes':controller.stat().st_size,'source_python_modules':{
        name:importlib.util.find_spec(name) is not None for name in ['zmq','websockets','yaml','pytest']},
    'original_services_modified':False,'real_goals_sent':0}
(root/'evidence/package-receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
print(json.dumps(receipt,indent=2))
