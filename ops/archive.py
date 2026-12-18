#!/usr/bin/env python3
"""Cold snapshots of the current Compose project's two data volumes (host Python 3.10+)."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNCED = 'docker-compose.yml'
STANDALONE = 'compose.standalone.yml'
TAG = 'lazylogger'


def compose(*args: str, file: str = SYNCED) -> str:
    return subprocess.check_output(
        ['docker', 'compose', '-f', file, *args], cwd=ROOT, text=True
    ).strip()


def snapshot(target: Path) -> None:
    # Discover existing containers only. Never create a fresh volume by running
    # a helper service under the wrong Compose project name.
    agent = compose('ps', '--all', '--quiet', 'agent').splitlines()
    if len(agent) != 1:
        raise RuntimeError('Expected one existing agent. Check COMPOSE_PROJECT_NAME.')
    if compose('ps', '--services', '--status', 'restarting', '--status', 'paused'):
        raise RuntimeError('Resolve restarting or paused containers before taking a snapshot.')
    running = set(compose('ps', '--services', '--status', 'running').splitlines())
    services = [s for s in ('agent', 'obsidian-sync') if s in running]
    try:
        if services:
            compose('stop', *services)
        for name in ('vault', 'data'):
            destination = target / name
            destination.mkdir()
            subprocess.run(['docker', 'cp', f'{agent[0]}:/{name}/.', str(destination)], check=True)
    finally:
        if services:
            # Use the standalone definition if Sync wasn't running. Don't bring
            # an intentionally stopped service back via depends_on.
            file = SYNCED if 'obsidian-sync' in services else STANDALONE
            compose('start', '--wait', '--wait-timeout', '120', *services, file=file)


def validate(directory: Path) -> None:
    vault = directory / 'vault'
    if not any(p.is_file() and not p.is_symlink() for p in vault.rglob('*.md')):
        raise RuntimeError('No Markdown notes found; check that the original vault is mounted.')
    for name in ('captures.sqlite', 'checkpoints.sqlite'):
        path = directory / 'data' / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f'Missing or empty {name}')
        with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as db:
            if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError(f'{name} failed quick_check')
    print('Found Markdown and verified both SQLite databases.', flush=True)


def manifest(directory: Path) -> dict[str, bytes]:
    """Compare a cold copy and a restore without printing any filenames or contents."""
    checksums = {}
    for path in directory.rglob('*'):
        if path.is_symlink():
            raise RuntimeError('Snapshot contains a symbolic link; review it before cutover.')
        # The SQLite shared-memory cache can be rebuilt by the read-only check.
        if not path.is_file() or (path.parent == directory / 'data' and path.name.endswith('-shm')):
            continue
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        checksums[path.relative_to(directory).as_posix()] = digest.digest()
    return checksums


def backup(target: Path) -> str:
    # Fail before any downtime if storage is unreachable or not initialized.
    subprocess.run(['restic', 'cat', 'config'], stdout=subprocess.DEVNULL, check=True)
    snapshot(target)
    validate(target)
    # Relative paths give snapshots stable /vault and /data roots. Upload only
    # after the bot is running again. No project .env or Sync login files.
    output = subprocess.check_output(
        ['restic', 'backup', '--json', '--tag', TAG, '--group-by', 'host,tags', 'vault', 'data'],
        cwd=target, text=True,
    )
    summary = json.loads(output.splitlines()[-1])
    if summary.get('message_type') != 'summary' or not summary.get('snapshot_id'):
        raise RuntimeError('No completed snapshot reported by Restic.')
    return summary['snapshot_id']


def checked_backup(directory: Path) -> str:
    source = directory / 'source'
    source.mkdir()
    snapshot_id = backup(source)
    restored = directory / 'restored'
    restore(restored, snapshot_id)
    if manifest(source) != manifest(restored):
        raise RuntimeError('Restored archive or bot state differs from the staged copy.')
    return snapshot_id


def restore(target: Path, snapshot_id: str) -> None:
    # Exclusive mkdir: don't let restic overwrite ANY existing directory.
    target.mkdir(mode=0o700)
    subprocess.run(['restic', 'restore', snapshot_id, '--tag', TAG, '--target', str(target),
                    '--verify'], check=True)
    validate(target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['backup', 'checked-backup', 'verify', 'restore'])
    parser.add_argument('--snapshot', default='latest')
    parser.add_argument('--target', type=Path, help='New directory for restore only')
    args = parser.parse_args()
    if (args.operation == 'restore') != bool(args.target):
        parser.error('Use --target only and always with restore.')
    if not os.getenv('RESTIC_REPOSITORY') or not os.path.isabs(os.getenv('RESTIC_PASSWORD_FILE', '')):
        parser.error('Set RESTIC_REPOSITORY and an absolute RESTIC_PASSWORD_FILE outside the repo.')
    if ':' not in os.environ['RESTIC_REPOSITORY'] and not os.path.isabs(os.environ['RESTIC_REPOSITORY']):
        parser.error('Use an absolute path or a remote Restic repository.')
    os.umask(0o077)
    with open(__file__, 'rb') as lock, tempfile.TemporaryDirectory(prefix='lazylogger-') as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.operation == 'backup':
            print('Snapshot:', backup(Path(tmp)))
        elif args.operation == 'checked-backup':
            print('Verified snapshot:', checked_backup(Path(tmp)))
        else:
            destination = args.target.absolute() if args.target else Path(tmp) / 'check'
            restore(destination, args.snapshot)


if __name__ == '__main__':
    main()
