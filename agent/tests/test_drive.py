"""Offline tests for host-side publishing, identity checks and timer handoff."""
from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def publisher(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops'))
    import drive
    monkeypatch.setattr(drive, 'STATE', tmp_path / 'state.json')
    monkeypatch.setattr(drive, 'cloud', Mock())
    return drive


def remote(path, uid, content_type='application/vnd.google-apps.folder', role='owner'):
    return {'id': uid, 'name': path.rsplit('/', 1)[-1], 'path': path,
            'mimeType': content_type, 'owners': [{'me': True, 'permissionId': 'one'}],
            'permissions': [{'role': role}], 'permissionIds': ['one']}


def test_fixed_private_destinations_and_independent_zip(publisher, monkeypatch):
    drive = publisher
    state = {}
    roots = [remote(drive.BACKUPS, 'backup')]
    library = remote(drive.LIBRARY, 'library')
    listing = Mock(side_effect=[roots, roots + [library], roots, roots, roots + [remote(drive.LIBRARY, 'other')]])
    monkeypatch.setattr(drive, 'listing', listing)
    drive.destinations(state, create=True)
    drive.cloud.assert_called_once_with('mkdir', 'lazylogger:LazyLogger')
    assert state == json.loads(drive.STATE.read_text()) == {drive.LIBRARY: 'library', drive.BACKUPS: 'backup'}
    drive.destinations(state, create=False, zip_only=True)
    with pytest.raises(RuntimeError, match='unique'):
        drive.destinations(state, create=False)
    with pytest.raises(RuntimeError, match='identity'):
        drive.destinations(state, create=False)


@pytest.mark.parametrize('problem', ['personal', 'duplicate', 'shared', 'no-metadata'])
def test_never_adopt_ambiguous_drive_folder(publisher, monkeypatch, problem):
    drive = publisher
    roots = [remote(drive.BACKUPS, 'backup'), remote(drive.LIBRARY, 'user')]
    if problem == 'duplicate':
        roots.append(remote(drive.LIBRARY, 'duplicate'))
    elif problem == 'shared':
        roots[0] = remote(drive.BACKUPS, 'shared', role='reader')
    elif problem == 'no-metadata':
        del roots[0]['owners']
    monkeypatch.setattr(drive, 'listing', Mock(return_value=roots))
    with pytest.raises(RuntimeError):
        drive.destinations({}, create=True)
    drive.cloud.assert_not_called()
    assert not drive.STATE.exists()


def test_only_changed_native_docs_upload_and_ids_are_stable(publisher, monkeypatch, tmp_path):
    drive = publisher
    tree = tmp_path / 'first/tree'
    tree.mkdir(parents=True)
    docs = dict.fromkeys(drive.SOURCES, 'first content')
    items = [remote(f'Knowledge/{name}', f'doc{i}', drive.DOC_MIME) for i, name in enumerate(docs)]
    monkeypatch.setattr(drive, 'listing', Mock(side_effect=[[],items,items,items,items]))
    state = {drive.LIBRARY: 'library'}
    drive.publish(state, tree, docs, verify=True)
    assert set(state['doc_ids']) == set(docs)
    assert [call.args[0] for call in drive.cloud.call_args_list] == ['copy','check','copy']
    assert '--drive-import-formats' not in drive.cloud.call_args_list[0].args
    assert '--drive-import-formats' in drive.cloud.call_args_list[-1].args
    drive.cloud.reset_mock()
    drive.publish(state, tree, docs, verify=False)
    assert drive.cloud.call_count == 1  # no second Docs conversion
    second = tmp_path / 'second/tree'
    second.mkdir(parents=True)
    docs['Recent Reading'] = 'one more link'
    drive.publish(state, second, docs, verify=False)
    assert [p.name for p in (second.parent / 'docs').iterdir()] == ['Recent Reading.txt']
    assert all(c.args[0] == 'copy' for c in drive.cloud.call_args_list)


@pytest.mark.parametrize('bad', ['duplicate', 'shared', 'different-id', 'text'])
def test_changed_or_shared_doc_stops_before_upload(publisher, monkeypatch, tmp_path, bad):
    drive = publisher
    doc = 'Knowledge/Recent Notes'
    entries = [remote(doc, 'replaced' if bad == 'different-id' else 'registered',
                      'text/plain' if bad == 'text' else drive.DOC_MIME,
                      'writer' if bad == 'shared' else 'owner')]
    if bad == 'duplicate':
        entries.append(remote(doc, 'another', drive.DOC_MIME))
    monkeypatch.setattr(drive, 'query', Mock(side_effect=[
        [dict(remote('Knowledge', 'folder'), parents=['library'])],
        [dict(e, parents=['folder']) for e in entries],
    ]))
    state = {drive.LIBRARY: 'library', 'doc_ids': {'Recent Notes': 'registered'}}
    with pytest.raises(RuntimeError):
        drive.publish(state, tmp_path, {}, verify=False)
    drive.cloud.assert_not_called()


def test_portable_zip_download_mismatch_detected(publisher, tmp_path):
    note = tmp_path / 'sample.md'
    note.write_text('saved')
    def copy(*args):
        if isinstance(args[2], Path):
            args[2].write_bytes(b'bad download')
    publisher.cloud.side_effect = copy
    with pytest.raises(RuntimeError, match='Downloaded ZIP'):
        publisher.portable({'sample.md': note}, tmp_path)
    upload, download = publisher.cloud.call_args_list
    assert upload.args[2] == download.args[1]
    assert '--immutable' in upload.args


def test_drive_package_only_includes_publishing_software(publisher):
    import deploy
    with tarfile.open(fileobj=io.BytesIO(deploy.bundle(drive=True))) as package:
        assert set(package.getnames()) == set(deploy.DRIVE_FILES)
        assert all(p.name.startswith('ops/') and p.isfile() for p in package)
    run = deploy.connect('operator@example.com','abcdef123456',1024,drive=True)
    assert 'ops/drive_install.py' in run[-1] and 'ops/rollout.py' not in run[-1]
    assert 'ClearAllForwardings=yes' in run and '-L' not in run


@pytest.mark.parametrize('fail', ['snapshot', 'identity', 'timer', None])
def test_timer_replacement_requires_verified_export_and_source_ids(publisher, tmp_path, monkeypatch, fail):
    import drive_install as install
    root = tmp_path / 'releases/abcdef123456'
    root.mkdir(parents=True)
    (root / 'ops').symlink_to(Path(__file__).resolve().parents[2] / 'ops')
    (root / 'compose.yaml').touch()
    (tmp_path / 'current').symlink_to(root)
    for name in ('drive.conf','rclone'):
        (tmp_path / name).touch()
    for key in ('BASE','TOOLS','PRIVATE','UNITS'):
        monkeypatch.setattr(install, key, tmp_path)
    monkeypatch.setattr(install, 'ROOT', root)
    monkeypatch.setattr(install.os, 'umask', lambda mask: None)
    ids = {title: f'file{i}' for i, title in enumerate(publisher.SOURCES)}
    publisher.save({publisher.LIBRARY: 'library', publisher.BACKUPS: 'backup'})
    monkeypatch.setattr(publisher, 'destinations', Mock())
    monkeypatch.setattr(publisher, 'execute', Mock(return_value=ids))
    monkeypatch.setattr(publisher, 'doc_ids', Mock(return_value=ids.copy()))
    calls = []
    def systemctl(command, *args, **kwargs):
        assert command == 'systemctl'
        calls.append(args)
        if fail == 'timer' and args == ('is-active', install.TIMERS[1]):
            raise RuntimeError('timer failed')
    monkeypatch.setattr(install, 'run', systemctl)
    if fail == 'snapshot':
        publisher.execute.side_effect = RuntimeError('verification failed')
    if fail == 'identity':
        publisher.doc_ids.return_value['Weekly Review'] = 'different'
    if fail:
        with pytest.raises(RuntimeError):
            install.install()
        assert not (tmp_path / 'drive').exists()
        assert ('disable', '--now', install.PREVIOUS) not in calls
        if fail == 'timer':
            assert ('enable', '--now', install.PREVIOUS) in calls
            assert not list(tmp_path.glob('*.timer'))
    else:
        install.install()
        assert (tmp_path / 'drive').resolve() == root
        assert calls[-1] == ('disable', '--now', install.PREVIOUS)
        assert ('is-active', install.TIMERS[1]) in calls


def test_native_list_checks_parents_and_empty_query(publisher):
    drive = publisher
    library = remote('LazyLogger', 'library')
    folder = dict(remote('Knowledge', 'knowledge'), parents=['library'])
    note = dict(remote('Recent Notes', 'doc', drive.DOC_MIME), parents=['knowledge'])
    drive.cloud.side_effect = ['null', json.dumps([library]), json.dumps([folder]), json.dumps([note])]
    assert drive.listing() == []
    assert drive.listing() == [library]
    assert drive.doc_ids('library') == {'Recent Notes': 'doc'}
    for call in drive.cloud.call_args_list:
        assert call.args[:3] == ('backend', 'query', 'lazylogger:')
        assert '--metadata' in call.args and 'trashed=false' in call.args[3]
    assert "'root' in parents" in drive.cloud.call_args_list[0].args[3]
    assert "'knowledge' in parents" in drive.cloud.call_args_list[-1].args[3]


@pytest.mark.parametrize('bad', [
    {'owners': [{'me': False}]}, {'permissionIds': ['one', 'two']},
    {'permissionIds': [], 'permissions': []}, {'mimeType': 'application/vnd.google-apps.shortcut'},
    {'permissions': [{'role': 'owner'}, {'role': 'reader'}]}, {'parents': ['unexpected']},
    {'name': 'a/b'}, {'id': 'library'},
])
def test_invalid_objects_abort_generated_library_query(publisher, bad):
    item = dict(remote('Knowledge', 'folder'), parents=['library'])
    item.update(bad)
    publisher.cloud.return_value = json.dumps([item])
    with pytest.raises(RuntimeError):
        publisher.doc_ids('library')
    assert publisher.cloud.call_count == 1


@pytest.mark.parametrize(('error','label'), [
    ('googleapi: Error 403', 'Drive permissions'), ('invalid_grant', 'Drive authorization'),
    ('access denied', 'unclassified failure'), ('search result INCOMPLETE', 'partial listing'),
])
def test_rclone_redacts_diagnostics(monkeypatch, error, label):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops'))
    import drive
    command = Mock(return_value=Mock(stderr=(error + ' /sensitive/path').encode(), returncode=1))
    monkeypatch.setattr(drive.subprocess, 'run', command)
    with pytest.raises(RuntimeError, match=label) as exc:
        drive.cloud('backend', 'query', 'lazylogger:', 'filtered')
    assert 'sensitive' not in str(exc.value)
    assert command.call_args.kwargs['env']['RCLONE_CONFIG'] == str(drive.PRIVATE / 'drive.conf')


def test_report_copy_before_comparison_without_filenames(publisher, tmp_path, monkeypatch):
    milestones = []
    monkeypatch.setattr(publisher, 'event', milestones.append)
    monkeypatch.setattr(publisher, 'doc_ids', lambda _uid, **kwargs: {})
    publisher.cloud.side_effect = [None, RuntimeError('simulated comparison failure')]
    with pytest.raises(RuntimeError, match='comparison failure'):
        publisher.publish({publisher.LIBRARY: 'library'}, tmp_path / 'private-path', {}, verify=True)
    assert len(milestones) == 2 and 'Comparing' in milestones[-1]
    assert all('verified' not in msg and 'private-path' not in msg for msg in milestones)


def test_doc_identity_only_queries_the_generated_folder(publisher):
    drive = publisher
    folder = dict(remote('Knowledge', 'sources'), parents=['library'])
    docs = [dict(remote(name, f'id{i}', drive.DOC_MIME), parents=['sources'])
            for i, name in enumerate(drive.SOURCES)]
    drive.cloud.side_effect = [json.dumps([folder]), json.dumps(docs)]
    assert len(drive.doc_ids('library')) == 5
    first, second = drive.cloud.call_args_list
    assert "name = 'Knowledge'" in first.args[3]
    assert "'sources' in parents" in second.args[3]


def test_copy_preflight_still_checks_every_destination(publisher, tmp_path):
    folder = dict(remote('Links', 'links'), parents=['library'])
    shared = dict(remote('old.md', 'item', 'text/markdown', 'reader'), parents=['links'])
    publisher.cloud.side_effect = [json.dumps([folder]), json.dumps([shared])]
    with pytest.raises(RuntimeError, match='shared'):
        publisher.publish({publisher.LIBRARY:'library'}, tmp_path, {}, verify=False)
    for call in publisher.cloud.call_args_list:
        assert call.args[0] == 'backend' and 'Knowledge' not in call.args[3]


def test_throttled_read_resumes_without_replaying_uploads(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops'))
    import drive
    error = Mock(returncode=1, stderr=b'googleapi: Error 403: userRateLimitExceeded private')
    success = Mock(returncode=0, stderr=b'', stdout=b'[]')
    cmd = Mock(side_effect=[error, error, success, error])
    sleep = Mock()
    monkeypatch.setattr(drive.subprocess, 'run', cmd)
    monkeypatch.setattr(drive.time, 'sleep', sleep)
    assert drive.query('example') == []
    assert [c.args[0] for c in sleep.call_args_list] == [30, 60]
    with pytest.raises(RuntimeError, match='rate limit'):
        drive.cloud('copyto', 'file', 'remote:')
    assert cmd.call_count == 4 and '--tpslimit' in cmd.call_args.args[0]


@pytest.mark.parametrize('message,category,attempts', [
    (b'googleapi: Error 429: quota exceeded', 'rate limit', 5),
    (b'googleapi: Error 403: storageQuotaExceeded', 'storage full', 1),
    (b'ID: abc429error: googleapi: Error 400', 'Drive request', 1),
])
def test_bounded_retries_only_for_transient_throttling(monkeypatch, message, category, attempts):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops'))
    import drive
    command = Mock(return_value=Mock(returncode=1, stderr=message))
    monkeypatch.setattr(drive.subprocess, 'run', command)
    monkeypatch.setattr(drive.time, 'sleep', Mock())
    with pytest.raises(RuntimeError, match=category):
        drive.query('unused')
    assert command.call_count == attempts


@pytest.mark.parametrize('same', [True, False])
def test_resume_only_reuses_identical_verified_zip_and_downloads_again(publisher, tmp_path, monkeypatch, same):
    import hashlib
    from shutil import copyfile
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date().isoformat()
    old = tmp_path / (today+'T010000Z-01234567.zip')
    note = tmp_path / 'note.md'
    note.write_text('first')
    files = {'note.md': note}
    publisher.make_zip(files, old)
    info = dict(remote(old.name, 'old', 'application/zip'), parents=['backup'],
                sha256Checksum=hashlib.sha256(old.read_bytes()).hexdigest())
    monkeypatch.setattr(publisher, 'query', Mock(return_value=[info]))
    if not same:
        note.write_text('a new capture')
    def copy(*args):
        if isinstance(args[2], Path):
            copyfile(tmp_path / args[1].rsplit('/', 1)[1], args[2])
    publisher.cloud.side_effect = copy
    publisher.portable(files, tmp_path, resume_folder='backup')
    assert publisher.cloud.call_count == (1 if same else 2)
    assert publisher.cloud.call_args.args[2] == tmp_path / 'restored.zip'
    assert publisher.cloud.call_args.args[1].endswith(old.name) == same
