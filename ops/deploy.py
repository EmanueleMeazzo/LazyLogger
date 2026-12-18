#!/usr/bin/env python3
"""Operator-driven desktop deployment. Authentication belongs to OpenSSH and Google.

Start from a trusted desktop terminal. No SSH key is installed and no previous
login is reused. The initial migration sends a new Restic recovery key to a private user
file outside the checkout and through SSH stdin, never argv, a log or the tar.
The --drive follow-up neither generates a key nor starts an OAuth connection.
"""
from __future__ import annotations

import argparse
import io
import os
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_FILES = (
    'docker-compose.yml', 'compose.standalone.yml',
    'agent/.dockerignore', 'agent/Dockerfile', 'agent/uv.lock', 'agent/pyproject.toml',
    'agent/system_prompt.md', 'obsidian-sync/Dockerfile', 'obsidian-sync/entrypoint.sh',
    'ops/archive.py', 'ops/rollout.py', 'ops/lazylogger-backup.service', 'ops/lazylogger-backup.timer',
)
DRIVE_FILES = (
    'ops/archive.py', 'ops/rollout.py', 'ops/drive_content.py', 'ops/drive.py', 'ops/drive_install.py',
    'ops/lazylogger-drive@.service', 'ops/lazylogger-drive@publish.timer', 'ops/lazylogger-drive@zip.timer',
)
CONSENT = re.compile(r'http://127\.0\.0\.1:53682/auth\?state=[a-zA-Z0-9_%=-]{8,256}')

# New, exclusive release directory. Only the initial migration follows the
# fixed-size archive with a fresh recovery password, never stored in the build.
RECEIVE = '''
import io,os,pathlib,re,sys,tarfile
version,size=sys.argv[1:]
if not re.fullmatch('[0-9a-f]{12}',version) or not 0<int(size)<20*1024*1024:
    raise SystemExit(2)
os.umask(0o077)
base=pathlib.Path('/opt/lazylogger-v2')
if base.is_symlink() or (base.exists() and (base.stat().st_uid or base.stat().st_mode & 0o022)):
    raise SystemExit('Untrusted deployment directory')
release=base/'releases'/version
release.mkdir(mode=0o700,parents=True,exist_ok=False)
stream=sys.stdin.buffer
with tarfile.open(fileobj=io.BytesIO(stream.read(int(size))),mode='r:gz') as package:
    if not all(entry.isfile() for entry in package):
        raise SystemExit('Only regular files can be deployed')
    package.extractall(release,filter='data')
sys.path.insert(0,str(release/'ops'))
print('LazyLogger: SSH connected and release staged',flush=True)
import runpy
runpy.run_path(str(release/'ops/rollout.py'),run_name='__main__')
'''


def bundle(*, drive: bool = False) -> bytes:
    payload = io.BytesIO()
    files = [ROOT / name for name in (DRIVE_FILES if drive else RELEASE_FILES)]
    if not drive:
        files += sorted((ROOT / 'agent/src').glob('*.py'))
    with tarfile.open(fileobj=payload, mode='w:gz') as tar:
        for path in files:
            if not path.is_file() or path.is_symlink():
                raise ValueError('Missing or indirect release file')
            tar.add(path, arcname=path.relative_to(ROOT).as_posix(), recursive=False)
    return payload.getvalue()


def connect(target: str, version: str, size: int, *, drive: bool = False) -> list[str]:
    if not re.fullmatch(r'[\w.]+@[\w.-]+', target):
        raise ValueError('Expected user@host')
    # Rclone's documented headless setup. Loopback only, no remote forwarding,
    # no login sharing, no key or agent forwarding. Fail on host key changes.
    program = RECEIVE.replace('ops/rollout.py', 'ops/drive_install.py') if drive else RECEIVE
    forwarding = ['-o', 'ClearAllForwardings=yes'] if drive else ['-L', '127.0.0.1:53682:127.0.0.1:53682']
    return [
        '/usr/bin/ssh', '-T', '-o', 'StrictHostKeyChecking=yes',
        '-o', 'ControlPath=none', '-o', 'ControlMaster=no', '-o', 'ForwardAgent=no',
        '-o', 'ForwardX11=no', '-o', 'ExitOnForwardFailure=yes', '-o', 'IdentitiesOnly=yes',
        '-o', 'NumberOfPasswordPrompts=1', '-o', 'ConnectTimeout=15',
        '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=6',
        *forwarding, target,
        shlex.join(['/usr/bin/python3', '-c', program, version, str(size)]),
    ]


def open_browser(url: str) -> bool:
    """Start the standard browser locally; don't log the one-time link."""
    if not CONSENT.fullmatch(url):
        raise ValueError('Unexpected authorization endpoint')
    try:
        opener = subprocess.Popen(['xdg-open', url], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        return opener.wait(timeout=3) == 0
    except subprocess.TimeoutExpired:
        return True  # Some browser launchers stay alive with the browser.
    except OSError:
        return False


def deploy(target: str, status: Path | None, *, drive: bool = False) -> int:
    os.umask(0o077)
    payload = bundle(drive=drive)
    version = secrets.token_hex(6)
    if drive:
        command = connect(target, version, len(payload), drive=True)
    else:
        command = connect(target, version, len(payload))
        desktop = Path.home() / '.local/share/lazylogger'
        desktop.mkdir(exist_ok=True, parents=True, mode=0o700)
        if desktop.is_symlink() or desktop.stat().st_mode & 0o077 or desktop.stat().st_uid != os.getuid():
            raise RuntimeError('Expected a private recovery directory')
        recovery = desktop / f'recovery-{version}.key'

    def report(line: str) -> None:
        print(line, flush=True)
        if status:
            with status.open('a', encoding='utf-8') as file:
                print(line, file=file)

    report(f'LazyLogger release {version} — {target}')
    if drive:
        print('Approving publishes existing and future Markdown notes (including complete meeting\n'
              'transcripts) and attachments to your connected Google Drive as readable files.\n'
              'Generates five Docs and normal ZIPs without passwords. No raw bot databases.\n'
              'New ZIPs cover content only, not Telegram history or pending jobs.\n'
              'Replaces the old nightly job only after verification. Existing snapshots remain.\n'
              'No browser is needed. Press Ctrl-C before sign-in to cancel.')
    else:
        print('Sign in only at the OpenSSH prompt. Google will request access to files rclone creates.\n'
              'Approval authorizes an encrypted backup, two short service pauses, migration to the\n'
              'standalone bot, private recaps if eligible, and nightly backups. Ctrl-C cancels before sign-in.')
    report('Waiting for Enter. No SSH connection yet.')
    input('Press ENTER only when ready. Do NOT type a password here. ')
    report('Connecting. Sign in only at the OpenSSH prompt below.')
    env = dict(os.environ, SSH_ASKPASS_REQUIRE='never')
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as ssh:
        try:
            ssh.stdin.write(payload)
            ssh.stdin.flush()
        except BrokenPipeError:
            pass
        for raw in ssh.stdout:
            line = raw.decode(errors='replace').strip()
            if line == 'LazyLogger: SSH connected and release staged':
                report(line)
                if drive:
                    ssh.stdin.close()
                    continue
                # Don't create a recovery file for a failed SSH login. A valid
                # release waits for a single, new backup key after extraction.
                key = secrets.token_hex(32).encode() + b'\n'
                try:
                    with recovery.open('xb') as file:
                        file.write(key)
                        file.flush()
                        os.fsync(file.fileno())
                    ssh.stdin.write(key)
                finally:
                    ssh.stdin.close()
            elif not drive and line.startswith('Browser: '):
                url = line.removeprefix('Browser: ')
                if open_browser(url):
                    report('Google Drive consent requested in the local browser.')
                else:
                    report('Default browser could not start. Use the local link in this window.')
                print('If the browser did not open, Ctrl-click this local link: ' + url, flush=True)
            elif re.fullmatch(r'LazyLogger: [A-Za-z0-9 .,:;()/_-]{1,180}', line):
                report(line)
                if drive:
                    continue
                if line.endswith('Created private encrypted Drive repository'):
                    print('Keep an independent copy of this recovery file: ' + str(recovery), flush=True)
                if line.endswith('Existing backup repository verified; no key replaced'):
                    recovery.unlink(missing_ok=True)  # This unused, newly generated file only.
        rc = ssh.wait()
    if rc == 255:
        report('OpenSSH connection failed or was interrupted. Check its error above.')
    report('Process exit: ' + str(rc))
    return rc


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target')
    parser.add_argument('--drive', action='store_true', help='Publish to an existing private Drive remote')
    parser.add_argument('--status', type=Path, help='Only progress events; no login, code or URL')
    opts = parser.parse_args()
    if not sys.stderr.isatty() or not sys.stdin.isatty():
        parser.error('Use a visible terminal for login')
    if opts.status:
        opts.status.touch(mode=0o600, exist_ok=False)
    sys.exit(deploy(opts.target, opts.status, drive=opts.drive))
