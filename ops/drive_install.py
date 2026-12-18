"""Add Drive jobs to the existing standalone installation without restarting it."""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import drive
from rollout import BASE, PRIVATE, ROOT, SERVICE, TOOLS, event, require, run

UNITS = Path('/etc/systemd/system')
TIMERS = ('lazylogger-drive@publish.timer', 'lazylogger-drive@zip.timer')
PREVIOUS = SERVICE + '.timer'


def install() -> None:
    os.umask(0o077)
    require(ROOT.parent == BASE / 'releases' and re.fullmatch('[0-9a-f]{12}', ROOT.name),
            'Expected a staged release')
    require((BASE / 'current').is_symlink() and (BASE / 'current/compose.yaml').is_file(),
            'Standalone release is required')
    require((TOOLS / 'rclone').is_file() and (PRIVATE / 'drive.conf').is_file(),
            'Existing Drive setup required')
    link = BASE / 'drive'
    require(not link.exists() and not link.is_symlink(), 'Drive release already installed')
    units = ('lazylogger-drive@.service', *TIMERS)
    for name in units:
        require(not (UNITS / name).exists() and not (UNITS / name).is_symlink(),
                'Drive service name already used')
    run('systemctl', 'is-active', PREVIOUS)
    run('systemctl', 'is-enabled', PREVIOUS)
    event('Verifying private Drive destinations and staging user files only')
    expected = drive.execute('initial')
    event('Running a second pass to verify linked Google Doc identities')
    # Verify a second listing before retiring the existing timer, even when
    # no captures have arrived since the first publication.
    state = json.loads(drive.STATE.read_text())
    drive.destinations(state, create=False)
    require(set(expected) == set(drive.SOURCES) and drive.doc_ids(state[drive.LIBRARY]) == expected,
            'Linked Google Doc identities changed during verification')
    installed = []
    try:
        link.symlink_to(ROOT, target_is_directory=True)
        for name in units:
            path = UNITS / name
            with path.open('x') as out:
                installed.append(path)
                out.write((ROOT / 'ops' / name).read_text())
            path.chmod(0o644)
        run('systemctl', 'daemon-reload')
        run('systemctl', 'start', 'lazylogger-drive@publish.service', timeout=3600)
        run('systemctl', 'enable', '--now', *TIMERS)
        for timer in TIMERS:
            run('systemctl', 'is-active', timer)
            run('systemctl', 'is-enabled', timer)
        run('systemctl', 'disable', '--now', PREVIOUS)
        event('Drive publishing every 2 minutes and nightly ZIP at 04:15 server time enabled')
        event('Old Restic schedule disabled; existing encrypted snapshots retained')
    except BaseException:
        event('Timer check failed; retaining previous backup schedule')
        run('systemctl', 'enable', '--now', PREVIOUS)
        if len(installed) == len(units):
            run('systemctl', 'disable', '--now', *TIMERS)
        for path in installed:
            path.unlink(missing_ok=True)
        if link.is_symlink() and link.resolve() == ROOT:
            link.unlink()
        run('systemctl', 'daemon-reload')
        raise


if __name__ == '__main__':
    try:
        with (BASE / '.rollout.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            install()
    except Exception as exc:
        detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            detail += f' ({Path(exc.cmd[0]).name} {exc.cmd[1]} exit {exc.returncode})'
        event('Stopped: ' + detail)
        sys.exit(1)
