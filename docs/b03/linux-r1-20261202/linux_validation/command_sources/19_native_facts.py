import json
from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
result={}
for name in ['late_ack_result_retains_original_after_public_timeout','four_real_controller_nodes_types_units_results_and_single_fake_bus']:
    files=sorted((root/'evidence/native-case-facts').glob('*test_'+name+'.json'))
    if not files:continue
    f=json.loads(files[-1].read_text())
    result[name]={'path':str(files[-1]),'accepted':f['accepted'],'query_count':len(f['wire_queries']),
        'targets':f['targets'],'recovery_requests':f['recovery_requests'],
        'segments':[{'id':s['record']['segment_id'],'outcome':s['outcome'],'reason':s['outcome_reason']} for s in f.get('segments',[])]}
print(json.dumps(result,indent=2))
