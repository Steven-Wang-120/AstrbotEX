import ast
import json
from pathlib import Path
path=Path('/opt/ros/humble/local/lib/python3.10/dist-packages/rclpy/action/server.py')
source=path.read_text();lines=source.splitlines();tree=ast.parse(source)
result={}
for cls in tree.body:
    if isinstance(cls,ast.ClassDef) and cls.name=='ActionServer':
        for method in cls.body:
            if isinstance(method,(ast.FunctionDef,ast.AsyncFunctionDef)) and method.name in (
                '_execute_cancel_request','_execute_get_result_request','__init__'):
                result[method.name]='\n'.join(lines[method.lineno-1:min(method.end_lineno,method.lineno+34)])
print(json.dumps(result,indent=2))
