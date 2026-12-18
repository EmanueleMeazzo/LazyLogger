"""Host-only recovery guardrails; no real containers or backup credentials required."""
from __future__ import annotations

import importlib.util
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest


def _archive_module():
    path = Path(__file__).resolve().parents[2] / 'ops/archive.py'
    spec = importlib.util.spec_from_file_location('archive', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive = _archive_module()


def test_empty_or_partial_backup_is_rejected(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'vault').mkdir()
    with pytest.raises(RuntimeError, match='No Markdown'):
        archive.validate(tmp_path)
    (tmp_path / 'vault/note.md').write_text('hello')
    for name in ['captures.sqlite', 'checkpoints.sqlite']:
        (tmp_path / 'data' / name).touch()
        with pytest.raises(RuntimeError, match=name):
            archive.validate(tmp_path)
        with closing(sqlite3.connect(tmp_path / 'data' / name)) as db:
            db.execute('create table fixture (id integer primary key)')
    archive.validate(tmp_path)
    (tmp_path / 'data/captures.sqlite').write_bytes(b'bad database')
    with pytest.raises(sqlite3.DatabaseError):
        archive.validate(tmp_path)


def test_cannot_restore_over_existing_directory(monkeypatch, tmp_path):
    run = Mock()
    monkeypatch.setattr(archive.subprocess, 'run', run)
    with pytest.raises(FileExistsError):
        archive.restore(tmp_path, 'latest')
    run.assert_not_called()


@pytest.mark.parametrize('active,expected', [
    ('agent', archive.STANDALONE),
    ('agent\nobsidian-sync', archive.SYNCED),
    ('', None),
])
def test_snapshot_failure_restarts_only_previously_running_services(monkeypatch, tmp_path, active, expected):
    compose = Mock(side_effect=['fixture', '', active, '', ''])
    monkeypatch.setattr(archive, 'compose', compose)
    monkeypatch.setattr(archive.subprocess, 'run', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError, match='disk full'):
        archive.snapshot(tmp_path)
    if not expected:
        assert compose.call_count == 3
    else:
        services = active.splitlines()
        assert compose.call_args_list[-2].args == ('stop', *services)
        assert compose.call_args.kwargs['file'] == expected
        assert compose.call_args.args == ('start', '--wait', '--wait-timeout', '120', *services)


def test_storage_preflight_failure_never_stops_a_service(monkeypatch, tmp_path):
    compose = Mock()
    monkeypatch.setattr(archive, 'compose', compose)
    monkeypatch.setattr(archive.subprocess, 'run', Mock(side_effect=OSError('not reachable')))
    with pytest.raises(OSError, match='not reachable'):
        archive.backup(tmp_path)
    compose.assert_not_called()


def test_checked_backup_restores_the_matching_id_and_rejects_a_changed_file(monkeypatch, tmp_path):
    def backup(source):
        (source / 'vault').mkdir()
        (source / 'vault' / 'note.md').write_text('saved')
        return 'abc123'

    def restore(destination, snapshot):
        assert snapshot == 'abc123'
        (destination / 'vault').mkdir(parents=True)
        (destination / 'vault' / 'note.md').write_text('changed')

    monkeypatch.setattr(archive, 'backup', backup)
    monkeypatch.setattr(archive, 'restore', restore)
    with pytest.raises(RuntimeError, match='differs'):
        archive.checked_backup(tmp_path)


def test_manifest_ignores_only_sqlite_shared_memory(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data' / 'captures.sqlite-shm').write_bytes(b'cache')
    (tmp_path / 'data' / 'captures.sqlite-wal').write_bytes(b'changes')
    assert list(archive.manifest(tmp_path)) == ['data/captures.sqlite-wal']
    (tmp_path / 'outside').symlink_to('/dev/null')
    with pytest.raises(RuntimeError, match='symbolic link'):
        archive.manifest(tmp_path)
