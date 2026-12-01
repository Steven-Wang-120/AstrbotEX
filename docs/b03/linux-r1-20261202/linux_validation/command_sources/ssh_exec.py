import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import base64
import subprocess
import sys

parser = argparse.ArgumentParser()
parser.add_argument('script')
parser.add_argument('--log', required=True)
parser.add_argument('--timeout', type=int, default=120)
args = parser.parse_args()
source = Path(args.script).read_bytes()
program = "import sys;exec(compile(sys.stdin.buffer.read(),'<b03-remote>','exec'))"
command = ['ssh', '-F', 'C:/Users/33235/.ssh/jetmax_codex_config',
           '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=12', '-o', 'ConnectionAttempts=1',
           '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2',
           'jetmax-codex', 'python3 -u -c ' + shlex.quote(program)]
started = datetime.now(timezone.utc).isoformat()
log = Path(args.log)
log.parent.mkdir(parents=True, exist_ok=True)
try:
    result = subprocess.run(command, input=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=args.timeout)
except subprocess.TimeoutExpired as error:
    log.with_suffix('.stdout.log').write_bytes(error.stdout or b'')
    log.with_suffix('.stderr.log').write_bytes(error.stderr or b'')
    print('SSH operation timed out; partial output saved:', log)
    sys.exit(124)
log.with_suffix('.stdout.log').write_bytes(result.stdout)
log.with_suffix('.stderr.log').write_bytes(result.stderr)
log.with_suffix('.json').write_text(json.dumps({
    'script': str(Path(args.script).resolve()), 'started_utc': started,
    'finished_utc': datetime.now(timezone.utc).isoformat(), 'exit': result.returncode,
    'remote_alias': 'jetmax-codex', 'timeout': args.timeout}, indent=2) + '\n', encoding='utf-8')
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
sys.exit(result.returncode)
