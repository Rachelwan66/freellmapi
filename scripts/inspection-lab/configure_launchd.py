"""Generate a local launchd plist; never installs or loads a job."""
from pathlib import Path
import os
import plistlib
import shlex
import sys

ROOT = Path(__file__).resolve().parent
LABEL = 'com.rachel.inspection.lab-acceptance'

def main():
    out = ROOT / 'evidence'
    out.mkdir(exist_ok=True)
    job = dict(Label=LABEL, ProgramArguments=[sys.executable, str(ROOT / 'acceptance_runner.py')],
               WorkingDirectory=str(ROOT), EnvironmentVariables={'INSPECTION_LAUNCH_JOB': LABEL},
               StartCalendarInterval=[{'Weekday':1,'Hour':9,'Minute':0},{'Weekday':5,'Hour':9,'Minute':0}],
               StandardOutPath=str(out / 'launchd.stdout.log'), StandardErrorPath=str(out / 'launchd.stderr.log'))
    path = out / (LABEL + '.plist')
    path.write_bytes(plistlib.dumps(job))
    print('Generated:', path)
    print('Load for the current login only:')
    print('launchctl bootstrap gui/' + str(os.getuid()) + ' ' + shlex.quote(str(path)))
    print('Unload: launchctl bootout gui/' + str(os.getuid()) + '/' + LABEL)
    print('Not installed at login; actual scheduled run remains unverified.')

if __name__ == '__main__':
    main()
