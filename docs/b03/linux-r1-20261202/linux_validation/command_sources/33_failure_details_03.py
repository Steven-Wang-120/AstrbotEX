from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
print((root/'evidence/linux-full-final-03.json').read_text())
lines=(root/'evidence/linux-full-final-03.log').read_text(errors='replace').splitlines()
start=next((i for i,s in enumerate(lines) if s.startswith(('FAIL:','ERROR:'))),None)
print('\n'.join(lines[max(0,start-1):] if start is not None else lines[-20:]))
