"""Host-side migration of one existing, synced LazyLogger Compose installation.

Run on a staged copy, never in the live checkout. The desktop launcher supplies
only a *new* dedicated backup key and starts the normal Google browser consent.
"""
from __future__ import annotations

import bz2
import fcntl
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from zipfile import ZipFile
from shutil import copyfileobj

import archive

ROOT = Path(__file__).resolve().parents[1]
BASE = Path('/opt/lazylogger-v2')
PRIVATE = Path('/etc/lazylogger-v2')
TOOLS = BASE / 'bin'
SERVICE = 'lazylogger-backup'
AGENT = 'lazylogger-agent'
SYNC = 'obsidian-sync'
VERSION = ROOT.name
# Upstream release SHA-256 digests for compressed assets (not floating latest).
DIGESTS = {
    'restic': {
        'amd64': '0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7',
        'arm64': '1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef',
    },
    'rclone': {
        'amd64': '76e009a1d5d9325eeec3f9e0f6140c48f7b06a8cc66cec4d8ce8f1024ffa6c31',
        'arm64': '3eef4b7ed3f71f9d8c37ab63939caafb35f61441819bb91c53b4ce5c1181c698',
    },
}


def event(message: str) -> None:
    try:
        print('LazyLogger: ' + message, flush=True)
    except BrokenPipeError:
        # Losing the desktop must never prevent the rollback itself.
        pass


def require(condition, msg: str) -> None:
    if not condition:
        raise RuntimeError(msg)


def run(*args, timeout=120, cwd=ROOT) -> str:
    # Never send raw Docker output, file names, configuration or logs to chat.
    return subprocess.check_output(args, cwd=cwd, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, text=True, timeout=timeout).strip()


def inspect(container: str, template: str) -> str:
    return run('docker', 'inspect', '--format', template, container)


def label(container: str, name: str) -> str:
    return inspect(container, '{{index .Config.Labels "com.docker.compose.' + name + '"}}')


def volumes() -> dict[str, str]:
    raw = inspect(AGENT, '{{range .Mounts}}{{println .Destination .Name}}{{end}}')
    return dict(line.split() for line in raw.splitlines())


def queue_idle() -> None:
    query = """import sqlite3
c = sqlite3.connect('file:/data/captures.sqlite?mode=ro', uri=True)
print(c.execute("select count(*) from captures where status != 'done'").fetchone()[0])"""
    count = run('docker', 'exec', AGENT, '/app/.venv/bin/python', '-c', query)
    require(count == '0', 'Review pending, processing or failed captures before migration')


def install_tools() -> None:
    arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}[platform.machine()]
    tools = {
        'restic': f'restic/restic/releases/download/v0.20.0/restic_0.20.0_linux_{arch}.bz2',
        'rclone': f'rclone/rclone/releases/download/v1.76.1/rclone-v1.76.1-linux-{arch}.zip',
    }
    TOOLS.mkdir(mode=0o700, exist_ok=True)
    for name, asset in tools.items():
        with tempfile.TemporaryDirectory(dir=TOOLS) as temp:
            downloaded = Path(temp) / asset.rsplit('/', 1)[-1]
            with urllib.request.urlopen('https://github.com/' + asset, timeout=100) as response:
                with downloaded.open('xb') as out:
                    copyfileobj(response, out)
            with downloaded.open('rb') as file:
                digest = hashlib.file_digest(file, 'sha256').hexdigest()
            require(digest == DIGESTS[name][arch], f'Unexpected {name} digest')
            binary = Path(temp) / name
            if name == 'restic':
                with bz2.open(downloaded) as data, binary.open('xb') as out:
                    copyfileobj(data, out)
            else:
                with ZipFile(downloaded) as zf:
                    binary.write_bytes(zf.read(f'{downloaded.stem}/rclone'))
            binary.chmod(0o700)
            binary.replace(TOOLS / name)
            run(TOOLS / name, 'version')


def setup_drive(new_key: bytes, project: str) -> None:
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    require(not PRIVATE.is_symlink() and PRIVATE.stat().st_uid == 0 and
            PRIVATE.stat().st_mode & 0o077 == 0, 'Backup directory must be private')
    conf, key = PRIVATE / 'drive.conf', PRIVATE / 'backup.key'
    env = {
        'PATH': f'{TOOLS}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
        'COMPOSE_PROJECT_NAME': project,
        'RESTIC_REPOSITORY': 'rclone:lazylogger:LazyLogger-Backups/restic',
        'RESTIC_PASSWORD_FILE': str(key),
        'RCLONE_CONFIG': str(conf),
    }
    os.environ.update(env)
    if not conf.exists():
        # Rclone handles the entire OAuth exchange. Only the local consent link
        # goes to the desktop opener; no authorization codes/config are printed.
        partial = PRIVATE / 'pending.conf'
        require(not partial.exists(), 'Unfinished Drive configuration needs review')
        cmd = ['rclone', 'config', 'create', 'lazylogger', 'drive', 'scope', 'drive.file',
               'config_is_local', 'true', 'config_auth_no_browser', 'true',
               '--config', str(partial), '--no-output']
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as oauth:
            for line in oauth.stdout:
                prompt = re.search(r'http://127\.0\.0\.1:53682/auth\?state=[A-Za-z0-9_%=-]+', line)
                if prompt:
                    print('Browser: ' + prompt[0], flush=True)
            if oauth.wait() != 0:
                partial.unlink(missing_ok=True)
                raise RuntimeError('Drive consent was not completed')
        partial.chmod(0o600)
        partial.replace(conf)
    if key.exists():
        # Don't replace credentials on a retry, even if connectivity has failed.
        run('restic', 'cat', 'config')
        event('Existing backup repository verified; no key replaced')
    else:
        require(re.fullmatch(rb'[0-9a-f]{64}', new_key), 'Missing recovery key')
        require(not run('rclone', 'lsf', 'lazylogger:', '--max-depth', '1', '--dirs-only',
                        '--include', '/LazyLogger-Backups/'), 'Drive backup folder already exists')
        with key.open('xb') as handle:
            handle.write(new_key + b'\n')
        run('restic', 'init', '--quiet')
        event('Created private encrypted Drive repository')
    env_file = PRIVATE / 'backup.env'
    env_file.write_text(''.join(f'{k}={v}\n' for k, v in env.items()))
    env_file.chmod(0o600)


def timer(install: bool) -> None:
    units = Path('/etc/systemd/system')
    for ext in ('service', 'timer'):
        name = SERVICE + '.' + ext
        template = (ROOT / 'ops' / name).read_text()
        content = template.replace('/opt/LazyLogger', str(BASE / 'current')).replace(
            '/etc/lazylogger/', str(PRIVATE) + '/')
        unit = units / name
        require(not unit.is_symlink() and (not unit.exists() or unit.read_text() == content),
                'Backup service name already in use')
        if install and not unit.exists():
            with unit.open('x') as out:
                out.write(content)
            unit.chmod(0o644)
    if install:
        run('systemctl', 'daemon-reload')
        run('systemctl', 'enable', '--now', SERVICE + '.timer')
        run('systemctl', 'is-active', SERVICE + '.timer')


def validate_live(expected_volumes: dict[str, str], image: str) -> None:
    require(volumes() == expected_volumes, 'Agent storage changed')
    require(inspect(AGENT, '{{.Image}}') == image, 'Unexpected agent image')
    # Health HTTP starts before Telegram. Also require completed polling startup.
    for _ in range(24):
        logs = run('docker', 'logs', '--tail', '300', AGENT)
        if 'LazyLogger agent is running' in logs and 'Archive search ready' in logs:
            break
        time.sleep(5)
    else:
        raise RuntimeError('New agent was not ready')
    probe = """import sqlite3
c=sqlite3.connect('file:/data/knowledge.sqlite?mode=ro',uri=True)
assert c.execute('select count(*) from files').fetchone()[0] > 0
assert c.execute('select count(*) from entries').fetchone()[0] > 0
from src.smart_search import KnowledgeIndex
result=KnowledgeIndex('/vault','/data/knowledge.sqlite').search(limit=1)
assert result['hits']
print('ok')"""
    require(run('docker', 'exec', AGENT, '/app/.venv/bin/python', '-c', probe) == 'ok',
            'Archive search failed')
    require(inspect(AGENT, '{{.State.Health.Status}}') == 'healthy', 'Agent not healthy')
    require(inspect(SYNC, '{{.State.Running}}') == 'false', 'Sync still running')


def verified_backup() -> None:
    with tempfile.TemporaryDirectory(prefix='lazylogger-check-') as tmp:
        sid = archive.checked_backup(Path(tmp))
    event('Drive snapshot restored and matched: ' + sid[:12])


def main(new_key: bytes) -> None:
    os.umask(0o077)
    require(ROOT.parent == BASE / 'releases', 'Run from an isolated release')
    require(re.fullmatch('[0-9a-f]{12}', VERSION), 'Invalid version')
    require(not (BASE / 'current').exists(), 'Standalone already activated')
    project = label(AGENT, 'project')
    require(re.fullmatch('[a-z0-9][a-z0-9_-]*', project) and project == label(SYNC, 'project'),
            'Different Compose projects')
    os.environ['COMPOSE_PROJECT_NAME'] = project
    expected = {'/data': project + '_agent-data', '/vault': project + '_vault-data'}
    require(volumes() == expected, 'Unexpected Docker volumes')
    for service in (AGENT, SYNC):
        require(inspect(service, '{{.State.Health.Status}}') == 'healthy', 'Unhealthy service')
    old = Path(label(AGENT, 'project.working_dir'))
    require(old.is_absolute() and (old / '.env').is_file(), 'Original env file not found')
    prev = old / 'docker-compose.yml'
    require(label(AGENT, 'project.config_files') == str(prev) and prev.is_file(),
            'Nonstandard deployment; inspect the original Compose config')
    require(not (ROOT / '.env').exists(), 'Staging must not contain credentials')
    (ROOT / '.env').symlink_to(old / '.env')
    queue_idle()
    timer(install=False)
    old_image = inspect(AGENT, '{{.Image}}')
    require(inspect(AGENT, '{{.Config.Image}}') in {project + '-agent', project + '-agent:latest'},
            'Custom agent image')
    rollback_image = f'{project}-agent:before-{VERSION}'
    run('docker', 'image', 'tag', old_image, rollback_image)
    image = f'{project}-agent:release-{VERSION}'
    # Read only the pre-authorized recipient within Docker. Never expose an ID
    # in the desktop report. Multiple or username-only accounts stay opt-in.
    recipient = run('docker', 'exec', AGENT, '/app/.venv/bin/python', '-c',
                    'from src.config import Settings; ids=Settings().get_authorized_user_ids(); '
                    'print(next(iter(ids)) if len(ids)==1 else 0)')
    require(recipient.isdecimal(), 'Private recipient check failed')
    override = {'services': {'agent': {'image': image, 'environment': {
        'BRIEFING_USER_ID': recipient, 'BRIEFING_TIME': '19:00',
    }}}}
    (ROOT / 'release.json').write_text(json.dumps(override))
    (ROOT / 'compose.yaml').write_text(
        f'name: {project}\ninclude:\n  - path: [compose.standalone.yml, release.json]\n'
    )
    compose = ['docker', 'compose', '-p', project, '-f', archive.STANDALONE, '-f', 'release.json']
    previous = ['docker', 'compose', '-p', project, '-f', str(prev)]
    require(run(*compose, 'config', '--services') == 'agent', 'Unexpected release services')
    require(run('docker','compose','-f','compose.yaml','config','--images') == image,
            'Incorrect standalone entry point')
    require(set(run(*previous, 'config', '--services', cwd=old).splitlines()) == {'agent','obsidian-sync'},
            'Unexpected original services')
    event('Preflight passed; installing verified backup tools in the app directory')
    install_tools()
    event('Preparing private Google Drive access')
    setup_drive(new_key, project)
    event('Building the isolated application image while the old agent runs')
    run('docker','build','-t',image,'agent',timeout=1200)
    image_id = run('docker','image','inspect','--format','{{.Id}}',image)
    run('docker','run','--rm','--network','none',image,'/app/.venv/bin/python','-c',
        'import src.main,sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")')
    queue_idle()
    event('Taking the pre-migration backup; pausing writers for the local copy only')
    verified_backup()
    queue_idle()
    require(volumes() == expected and inspect(AGENT, '{{.Image}}') == old_image, 'Stack changed')
    event('Switching to the standalone agent on the same volumes')
    try:
        run(*previous, 'stop', 'agent', 'obsidian-sync', cwd=old)
        run(*compose, 'up', '-d', '--no-build', '--wait', '--wait-timeout', '180', timeout=200)
        validate_live(expected, image_id)
        event('Telegram startup, health, original volumes and archive search verified')
        verified_backup()
        validate_live(expected, image_id)
        (BASE / 'current').symlink_to(ROOT, target_is_directory=True)
        timer(install=True)
    except BaseException:
        event('Post-switch check failed; restoring the previous agent and Sync')
        if (BASE / 'current').is_symlink():
            (BASE / 'current').unlink()
        run(*compose, 'stop', 'agent')
        run('docker', 'image', 'tag', rollback_image, project + '-agent:latest')
        run(*previous, 'up', '-d', '--no-build', '--wait', '--wait-timeout', '240', cwd=old, timeout=270)
        require(inspect(AGENT, '{{.Image}}') == old_image and volumes() == expected,
                'Rollback needs review')
        event('Rollback verified; original agent and Sync are healthy')
        raise
    event('Briefings enabled for the sole authorized ID at 19:00 local time' if int(recipient) else
          'Scheduled briefings off: no single authorized numeric user')
    event('Standalone live; nightly Drive timer active at 04:15 server time')


if __name__ == '__main__':
    try:
        with (BASE / '.rollout.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            main(sys.stdin.buffer.readline(66).strip())
    except Exception as exc:
        # Only print our own static diagnostics, never command arguments or data.
        message = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            message += f' ({Path(exc.cmd[0]).name} exit {exc.returncode})'
        event('Stopped: ' + message)
        sys.exit(1)
