import json
import time
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
result={}
for name in ['linux-full-final-06.json','native-ros.json']:
    path=root/'evidence'/name
    if path.is_file():
        state=json.loads(path.read_text());result[name]={k:v for k,v in state.items() if k!='stages'}
        result[name]['elapsed_seconds']=round(time.time()-state['started'],1)
        result[name]['stages']=[]
        for stage in state.get('stages',[]):
            log=Path(stage['log'])
            brief={k:v for k,v in stage.items() if k not in ('command','cwd')}
            if log.is_file():
                lines=log.read_text(errors='replace').splitlines()
                brief['tail']=lines[-7:]
                brief['failures']=[s for s in lines if s.startswith(('FAIL:','ERROR:','FAILED (')) or s.endswith((' ... FAIL',' ... ERROR'))]
            result[name]['stages'].append(brief)
print(json.dumps(result,ensure_ascii=False,indent=2))
