from pathlib import Path
import os,json
result=[]
for pid in [3213061,3187608,3338305]:
 proc=Path('/proc')/str(pid)
 if not proc.exists():continue
 raw=(proc/'cmdline').read_bytes().split(b'\0')
 args=[x.decode(errors='replace') for x in raw if x]
 fields=(proc/'stat').read_text().rsplit(')',1)[1].split()
 selected=[]
 for i,arg in enumerate(args):
  if arg.endswith('.py') or arg in ('-m','unittest','pytest') or (i and args[i-1]=='-m'):
   selected.append(arg)
 item={'pid':pid,'ppid':fields[1],'start_ticks':fields[19],'cwd':os.readlink(proc/'cwd'),'executable':os.readlink(proc/'exe'),'script_or_module_only':selected}
 result.append(item)
print(json.dumps(result,indent=2))
