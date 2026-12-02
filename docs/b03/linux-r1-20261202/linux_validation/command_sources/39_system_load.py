from pathlib import Path
import os,json,subprocess,time
root=Path.home()/'b03-fullflow-20261201'
memory={}
for line in Path('/proc/meminfo').read_text().splitlines():
 if line.split(':')[0] in ('MemTotal','MemAvailable','SwapTotal','SwapFree','Dirty','Writeback'):
  key,value=line.split(':',1);memory[key]=value.strip()
result={'time':time.time(),'load':os.getloadavg(),'memory':memory,
 'pressure':{p.name:p.read_text() for p in Path('/proc/pressure').iterdir()} if Path('/proc/pressure').is_dir() else 'not exposed by this kernel',
 'cpu_processes':subprocess.run(['ps','-eo','pid,comm,pcpu,pmem','--sort=-pcpu'],capture_output=True,text=True).stdout.splitlines()[:16]}
(root/'evidence/system-load-after-04.json').write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps(result,indent=2))
