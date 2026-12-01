from pathlib import Path
root=Path.home()/'b03-fullflow-20261201'
lines=(root/'evidence/cancel-debug.log').read_text().splitlines()
for line in lines:
 if line.startswith(('FAILURE_DIAGNOSTICS','ERROR_DIAGNOSTICS')):print(line)
