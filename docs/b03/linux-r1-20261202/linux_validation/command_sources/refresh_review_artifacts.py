from pathlib import Path
import ast,difflib,hashlib,json
root=Path(__file__).resolve().parent
baseline=Path('D:/Code/B03_FULLFLOW_20261201/repo')
repo=root/'work/repo'
changed=[]
for path in sorted(repo.rglob('*')):
 if not path.is_file() or '__pycache__' in path.parts:continue
 name=path.relative_to(repo).as_posix()
 if path.read_bytes()!=(baseline/name).read_bytes():
  changed.append({'path':name,'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'bytes':path.stat().st_size})
product=[x['path'] for x in changed if x['path'].startswith('astrbot_ex/')]
assert len(product)==8 and len(changed)==22
diff=[]
for name in product:
 diff.extend(difflib.unified_diff((baseline/name).read_text(encoding='utf-8').splitlines(True),
  (repo/name).read_text(encoding='utf-8').splitlines(True),fromfile='G05/'+name,tofile='Linux_R1/'+name))
(root/'reviews/product.diff').write_text(''.join(diff),encoding='utf-8')
(root/'reviews/round03-changed-files.json').write_text(json.dumps({'base':'G05','files':changed},indent=2)+'\n',encoding='utf-8')
old=ast.parse((root/'reviews/round03_before/tests/test_action_dispatcher.py').read_text(encoding='utf-8'))
new=ast.parse((repo/'tests/test_action_dispatcher.py').read_text(encoding='utf-8'))
def members(tree):
 return {node.name:ast.dump(node,include_attributes=False) for item in tree.body if isinstance(item,ast.ClassDef) and item.name=='DispatcherTests' for node in item.body if isinstance(node,ast.FunctionDef)}
before,after=members(old),members(new)
changed_tests=sorted(n for n in before if before[n]!=after[n])
assert changed_tests==['_slow_deferred_cleanup','test_a01_two_owners_100_each_isolated','test_canceled_deferred_report_does_not_strand_terminal_cleanup']
(root/'reviews/ROUND03_FIXTURE_SCOPE.json').write_text(json.dumps({'functions_changed':changed_tests,'other_dispatcher_tests_ast_unchanged':True,'product_deadlines_relaxed':False},indent=2)+'\n')
for path in root.glob('*.py'):ast.parse(path.read_text(encoding='utf-8'))
print(json.dumps({'product_files':len(product),'delta_files':len(changed),'diff_lines':len(diff),'fixture_scope':changed_tests},indent=2))
