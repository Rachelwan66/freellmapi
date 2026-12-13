"""Run local regression checks with a non-blocking single-run lock and evidence."""
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'evidence' / 'scheduled'

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / 'runner.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 3
        started = datetime.datetime.now(datetime.timezone.utc)
        name = started.strftime('%Y%m%dT%H%M%S.%fZ')
        cmd = [sys.executable, '-X', 'dev', '-X', 'tracemalloc=5', '-W', 'always::ResourceWarning', str(ROOT / 'test_lab.py')]
        try:
            run = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)
            stdout, stderr, code = run.stdout, run.stderr, run.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or b''; stderr = exc.stderr or b''
            stdout = stdout.decode(errors='replace') if isinstance(stdout, bytes) else stdout
            stderr = stderr.decode(errors='replace') if isinstance(stderr, bytes) else stderr
            code = 124
        combined = stdout + stderr
        count = re.search(r'Ran (\d+) tests?', combined)
        tested = int(count.group(1)) if count else 0
        passed = code == 0 and tested == 8 and '\nOK\n' in combined and 'ResourceWarning:' not in combined
        (OUT / (name + '.stdout.log')).write_text(stdout)
        (OUT / (name + '.stderr.log')).write_text(stderr)
        result = dict(started_at_utc=started.isoformat(), started_at_local=started.astimezone().isoformat(),
                      finished_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                      host=platform.node(), platform=platform.platform(), python=sys.version, cwd=str(ROOT),
                      command=cmd, pid=os.getpid(), parent_pid=os.getppid(),
                      launch_job=os.environ.get('INSPECTION_LAUNCH_JOB'), exit_code=code, test_count=tested,
                      resource_warning='ResourceWarning:' in combined, passed=passed,
                      source_sha256=hashlib.sha256((ROOT / 'test_lab.py').read_bytes()).hexdigest())
        (OUT / (name + '.json')).write_text(json.dumps(result, indent=2))
        tmp = OUT / 'latest.json.tmp'
        tmp.write_text(json.dumps(result, indent=2)); tmp.replace(OUT / 'latest.json')
        return 0 if passed else 1

if __name__ == '__main__':
    raise SystemExit(main())
