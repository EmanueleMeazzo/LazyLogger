"""Host-side, one-way Drive publication for a standalone installation (Python 3.12+).

Use the existing, restricted rclone remote outside the bot. This process never
mounts /data, opens an application database, or reads a Google credential.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from drive_content import SOURCES, documents, make_zip, select
from rollout import AGENT, PRIVATE, TOOLS, event, inspect, label, require, run, volumes

LIBRARY = 'LazyLogger'
BACKUPS = 'LazyLogger-Backups'
REMOTE = 'lazylogger:'
STATE = PRIVATE / 'drive-state.json'
DOC_MIME = 'application/vnd.google-apps.document'
FOLDER_MIME = 'application/vnd.google-apps.folder'
SHORTCUT_MIME = 'application/vnd.google-apps.shortcut'
# Only return an opaque change token, the two archive paths, and timezone. An
# unchanged poll does not copy attachment bytes or make any calls to Google.
PROBE = '''
import hashlib, json, os
from pathlib import Path
from src.config import Settings
config = Settings()
h = hashlib.sha256()
def fail(e): raise e
for parent, dirs, names in Path('/vault').walk(on_error=fail):
    dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
    for name in sorted(names):
        if name.startswith('.'): continue
        path = parent / name
        s = path.stat(follow_symlinks=False)
        h.update(repr((str(path),s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode)).encode())
print(json.dumps([h.hexdigest(),config.attachments_folder,config.tasks_moc_path,config.user_timezone]))
'''


def source() -> tuple[str, str, str, date]:
    project = label(AGENT, 'project')
    require(project and volumes() == {'/vault': project + '_vault-data', '/data': project + '_agent-data'},
            'Unexpected agent volumes')
    require(inspect(AGENT, '{{.State.Health.Status}}') == 'healthy', 'Agent not healthy')
    token, attachments, tasks, zone = json.loads(run(
        'docker', 'exec', AGENT, '/app/.venv/bin/python', '-c', PROBE))
    for path in (attachments, tasks):
        require(path and not Path(path).is_absolute() and '..' not in Path(path).parts and
                not path.startswith('.') and path == Path(path).as_posix(), 'Unexpected capture folders')
    return token, attachments, tasks, datetime.now(ZoneInfo(zone)).date()


def cloud(*args) -> str:
    # Pace the shared Drive client and retry only *read-only* queries here.
    # Rclone itself handles per-transfer retries. Never blindly replay a write.
    read = args[:2] == ('backend', 'query') or args[0] == 'check'
    for delay in ((0, 30, 60, 120, 240) if read else (0,)):
        if delay:
            event(f'Drive rate limited a read. Waiting {delay} seconds before retrying')
            time.sleep(delay)
        proc = subprocess.run([TOOLS / 'rclone', *args, '--drive-skip-shortcuts',
                               '--tpslimit', '3', '--tpslimit-burst', '1', '--retries', '3',
                               '--retries-sleep', '10s', '--low-level-retries', '6'],
                              env=dict(os.environ, RCLONE_CONFIG=str(PRIVATE / 'drive.conf')),
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=3600)
        err = proc.stderr.lower()
        if b'search result incomplete' in err:
            raise RuntimeError('Drive returned a partial listing')
        if not proc.returncode:
            return proc.stdout.decode()
        # Limit diagnostics to fixed labels: error text may include private
        # names, URLs, or opaque IDs that happen to contain three digits.
        if b'storagequotaexceeded' in err or b'no space left' in err:
            label = 'storage full'
            break
        if any(hint in err for hint in (b'ratelimit', b'rate limit', b'429 too many',
                                        b'error 429', b'quota exceeded', b'quotaexceeded')):
            label = 'rate limit'
            continue
        for label, hints in (
            ('configuration', (b'config file', b'section in config', b'config into struct', b'config password')),
            ('Drive authorization', (b'invalid_grant', b'oauth2', b'expired', b'error 401', b'invalid credentials')),
            ('Drive permissions', (b'error 403', b'forbidden', b'insufficient', b'permission denied')),
            ('missing file or folder', (b'not found', b'error 404')),
            ('conversion', (b'import format', b'mime type', b'export format', b'convert')),
            ('options', (b'argument', b'unknown flag', b'invalid flag', b'unknown command')),
            ('network', (b'timeout', b'connection', b'dial tcp', b'lookup ', b'tls handshake')),
            ('Drive request', (b'error 400', b'bad request', b'invalid field')),
            ('transfer comparison', (b'differences found', b'checksums', b'hashes differ')),
        ):
            if any(hint in err for hint in hints):
                break
        else:
            label = 'unclassified failure'
        break
    raise RuntimeError(f'rclone {args[0]} exit {proc.returncode}: {label}')


def private(item: dict) -> None:
    # Native files.list fields, not lsjson's transformed export name or
    # metadata (which drops My Drive owner permissions and may issue extra GETs).
    require(re.fullmatch('[a-zA-Z0-9_-]+', item.get('id', '')) and item.get('mimeType') and
            item['mimeType'] != SHORTCUT_MIME and not item.get('trashed'),
            'Expected an ordinary Drive object, not a shortcut')
    owners = item.get('owners') or []
    require(len(owners) == 1 and owners[0].get('me') is True,
            'Could not verify Drive destination ownership')
    permissions = item.get('permissions') or []
    ids = item.get('permissionIds') or []
    require((permissions or ids) and all(p.get('role') == 'owner' for p in permissions)
            and all(uid == owners[0].get('permissionId') for uid in ids),
            'Drive destination is shared or permissions unavailable. Keep the archive private')


def query(condition: str) -> list[dict]:
    # backend query returns the original file records (null for no matches).
    # --metadata requests owners, permissions and permissionIds on files.list.
    rows = json.loads(cloud('backend', 'query', REMOTE, 'trashed=false and ' + condition,
                            '--json', '--metadata'))
    require(rows is None or isinstance(rows, list), 'Unexpected Drive query result')
    return rows or []


def listing(folder_id: str = '', *, knowledge_only: bool = False) -> list[dict]:
    if not folder_id:
        return query(f"'root' in parents and (name = '{LIBRARY}' or name = '{BACKUPS}')")
    # Before writing raw files, validate every destination. After publication,
    # only check the Knowledge folder and its immediate children. A source-ID
    # check must not refetch years of notes and attachments with permissions.
    pending = [(folder_id, '')]
    seen = {folder_id}
    entries = []
    while pending:
        batch = dict(pending[:25])
        del pending[:25]
        require(all(re.fullmatch('[a-zA-Z0-9_-]+', k) for k in batch), 'Invalid Drive folder ID')
        parents = ' or '.join(f"'{uid}' in parents" for uid in batch)
        predicate = '(' + parents + ')'
        if knowledge_only and folder_id in batch:
            predicate += " and name = 'Knowledge'"
        for item in query(predicate):
            private(item)
            ancestry = item.get('parents') or []
            name = item.get('name')
            require(len(ancestry) == 1 and ancestry[0] in batch and name and '/' not in name
                    and name not in ('.', '..') and item['id'] not in seen, 'Unexpected Drive path')
            seen.add(item['id'])
            path = batch[ancestry[0]] + name
            entries.append(dict(item, path=path))
            if item['mimeType'] == FOLDER_MIME:
                require(not knowledge_only or path == 'Knowledge', 'Unexpected folder in Knowledge')
                pending.append((item['id'], path + '/'))
    return entries


def save(state: dict) -> None:
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(state), encoding='utf-8')
    tmp.replace(STATE)


def destinations(state: dict, *, create: bool, zip_only: bool = False) -> None:
    """Only create a fresh library. Never adopt a same-named personal folder."""
    roots = listing()
    # A renamed library or a moved Doc must not stop the nightly recovery job.
    for name in ((BACKUPS,) if zip_only else (BACKUPS, LIBRARY)):
        found = [r for r in roots if r['name'] == name]
        if name == LIBRARY and not found and not state.get(name) and create:
            cloud('mkdir', REMOTE + name)
            found = [r for r in listing() if r['name'] == name]
        require(len(found) == 1, 'Expected a unique private Drive destination')
        root = found[0]
        private(root)
        require(root['mimeType'] == FOLDER_MIME, 'Expected a Drive folder')
        if create and name not in state:
            if name == LIBRARY:
                require(not any(r['name'] == name for r in roots), 'Drive library already exists')
            state[name] = root['id']
        require(root['id'] == state.get(name), 'Drive folder identity changed')
    if create:
        save(state)


def doc_ids(folder_id: str, *, full_check: bool = False) -> dict[str, str]:
    found = {}
    paths = set()
    for item in listing(folder_id, knowledge_only=not full_check):
        path = item['path']
        require(path not in paths, 'Duplicate Drive paths in generated library')
        paths.add(path)
        if path == 'Knowledge':
            require(item['mimeType'] == FOLDER_MIME, 'Expected Knowledge folder')
        if not path.startswith('Knowledge/'):
            continue
        key = path[len('Knowledge/'):]
        require(key in SOURCES and key not in found and item['mimeType'] == DOC_MIME,
                'Expected only generated Google Docs in Knowledge')
        found[key] = item['id']
    return found


def publish(state: dict, tree: Path, docs: dict[str, str], *, verify: bool) -> None:
    before = doc_ids(state[LIBRARY], full_check=True)
    expected = state.get('doc_ids', {})
    require(all(before.get(k) == v for k, v in expected.items()), 'A linked Google Doc was moved or replaced')
    # copy, not sync: never propagate deletion. Conversion applies to our
    # generated sources only; never convert captured .txt files or Markdown.
    if verify:
        event('Copying readable files to the private Drive library')
    cloud('copy', tree, REMOTE + LIBRARY, '--checksum', '--fast-list', '--drive-skip-gdocs')
    if verify:
        event('Readable files copied. Comparing the Drive and local archives')
        cloud('check', tree, REMOTE + LIBRARY, '--one-way', '--fast-list', '--drive-skip-gdocs')
        event('Readable archive verified against the local copy')
    hashes = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in docs.items()}
    changed = [k for k in docs if k not in before or state.get('docs', {}).get(k) != hashes[k]]
    if changed:
        source_dir = tree.parent / 'docs'
        source_dir.mkdir()
        for title in changed:
            (source_dir / (title + '.txt')).write_text(docs[title], encoding='utf-8')
        cloud('copy', source_dir, REMOTE + LIBRARY + '/Knowledge', '--ignore-times',
              '--drive-import-formats', 'txt', '--drive-export-formats', 'txt')
    if verify:
        event('Checking the five native Docs in Knowledge')
    after = doc_ids(state[LIBRARY]) if changed or verify else before
    require(set(after) == set(SOURCES) and len(set(after.values())) == len(SOURCES)
            and all(after.get(k) == v for k, v in before.items()),
            'Native Docs conversion or source identity check failed')
    state.update(docs=hashes, doc_ids=after)
    event(f'Verified {len(after)} native Google Docs, {len(changed)} refreshed')


def portable(files: dict[str, Path], tmp: Path, *, resume_folder: str | None = None) -> None:
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    name = stamp + '-' + secrets.token_hex(4) + '.zip'
    archive, download = tmp / name, tmp / 'restored.zip'
    make_zip(files, archive)
    with archive.open('rb') as saved:
        digest = hashlib.file_digest(saved, 'sha256').hexdigest()
    reuse = []
    if resume_folder:
        # A failed first install can have completed the ZIP already. Only
        # consider today's exact replay, never adopt an older or shared file.
        require(re.fullmatch('[A-Za-z0-9_-]+', resume_folder), 'Invalid backup folder ID')
        day = stamp[:10]
        for item in query(f"'{resume_folder}' in parents and name contains '{day}T'"):
            if (re.fullmatch(day + r'T[0-9]{6}Z-[a-f0-9]{8}\.zip', item.get('name', ''))
                    and item.get('parents') == [resume_folder] and item.get('sha256Checksum') == digest):
                private(item)
                reuse.append(item['name'])
    if reuse:
        name = max(reuse)
        event('Found an identical ZIP. Rechecking the download instead of uploading again')
    remote = REMOTE + BACKUPS + '/' + name
    if not reuse:
        cloud('copyto', archive, remote, '--immutable')
    cloud('copyto', remote, download)
    with download.open('rb') as restored:
        require(digest == hashlib.file_digest(restored, 'sha256').hexdigest(),
                'Downloaded ZIP differs from the verified original')
    event(f'ZIP downloaded and verified: {name}')


def execute(mode: str) -> dict[str, str]:
    require(mode in ('initial', 'publish', 'zip'), 'Invalid Drive operation')
    os.umask(0o077)
    require(not PRIVATE.is_symlink() and PRIVATE.stat().st_uid == 0 and not PRIVATE.stat().st_mode & 0o077,
            'Private settings directory required')
    with (PRIVATE / 'drive.lock').open('a') as lock:
        # Serialize both timers and installation. A ZIP is never skipped if
        # the publication timer ran at the same moment.
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(STATE.read_text()) if STATE.exists() else {}
        current = source()
        token, attachments, tasks, today = current
        generation = [token, attachments, tasks, today.isoformat()]
        if mode == 'publish' and state.get('published') == generation:
            return state['doc_ids']
        resume_folder = state.get(BACKUPS) if mode == 'initial' and LIBRARY in state else None
        destinations(state, create=mode == 'initial', zip_only=mode == 'zip')
        if mode == 'initial':
            event('Private library folder ID: ' + state[LIBRARY])
            event('Private backup folder ID: ' + state[BACKUPS])
            event('Confirmed private Drive folders, preparing portable ZIP')
        with tempfile.TemporaryDirectory(prefix='lazylogger-drive-') as folder:
            tmp = Path(folder)
            vault, tree = tmp / 'vault', tmp / 'tree'
            vault.mkdir()
            run('docker', 'cp', f'{AGENT}:/vault/.', vault, timeout=1800)
            # No stop/start of the agent. Never acknowledge a mixed copy.
            require(source() == current, 'Capture in progress. Retry when the vault is stable')
            files = select(vault, tree, attachments)
            if mode != 'publish':
                portable(files, tmp, resume_folder=resume_folder)
            if mode != 'zip':
                if mode == 'initial':
                    event(f'Checking the destination for {len(files)} captured files')
                publish(state, tree, documents(files, today, tasks), verify=mode == 'initial')
                state.update(published=generation, count=len(files))
            save(state)
            event(f'Verified {len(files)} captured files')
            return state.get('doc_ids', {})


if __name__ == '__main__':
    try:
        execute(sys.argv[1])
    except Exception as exc:
        # No tracebacks: the command may contain local paths or note metadata.
        detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            detail += f' ({Path(exc.cmd[0]).name} {exc.cmd[1]} exit {exc.returncode})'
        event('Stopped: ' + detail)
        sys.exit(1)
