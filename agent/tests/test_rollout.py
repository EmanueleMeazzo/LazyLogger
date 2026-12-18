"""Deployment preconditions and rollback. No desktop, network or Docker access."""
from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def ops(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops'))
    import deploy
    import rollout
    return deploy, rollout


def test_operator_session_is_new_and_upload_is_code_only(ops):
    desktop, _ = ops
    payload = desktop.bundle()
    with tarfile.open(fileobj=io.BytesIO(payload)) as package:
        assert all(member.isfile() for member in package)
        entries = set(package.getnames())
        assert {'agent/src/main.py', 'agent/src/briefings.py', 'ops/rollout.py'} <= entries
        assert not any('.env' in file or 'venv' in file or 'key' in file for file in entries)
    ssh = desktop.connect('operator@example.com', 'abcdef123456', len(payload))
    assert 'StrictHostKeyChecking=yes' in ssh and 'ControlPath=none' in ssh
    assert '127.0.0.1:53682:127.0.0.1:53682' in ssh
    assert 'ForwardAgent=no' in ssh
    assert not desktop.CONSENT.fullmatch('https://example.com:53682/auth?state=abcdefgh')
    assert not desktop.CONSENT.fullmatch('http://127.0.0.1:53682/auth?state=abcdefgh#url')
    assert desktop.CONSENT.fullmatch('http://127.0.0.1:53682/auth?state=abcdefABC123')
    with pytest.raises(ValueError):
        desktop.connect('-oProxyCommand=test', 'abcdef123456', len(payload))


def test_receive_release_without_writing_a_backup_key_in_it(ops, tmp_path):
    desktop, _ = ops
    version = 'a123b456c789'
    code = desktop.RECEIVE.split('import runpy')[0].replace('/opt/lazylogger-v2', str(tmp_path / 'fresh'))
    code += "\nassert sys.stdin.buffer.readline() == b'not-the-release\\n'"
    data = desktop.bundle()
    subprocess.run([sys.executable, '-c', code, version, str(len(data))],
                   input=data+b'not-the-release\n', check=True)
    stage = tmp_path / 'fresh/releases' / version
    assert (stage / 'ops/rollout.py').is_file()
    assert not (stage / '.env').exists()


@pytest.fixture
def staging(ops, tmp_path, monkeypatch):
    _, rollout = ops
    version = 'abc123abc123'
    stage = tmp_path / 'releases' / version
    stage.mkdir(parents=True)
    previous = tmp_path / 'original'
    previous.mkdir()
    (previous / 'docker-compose.yml').touch()
    (previous / '.env').touch()
    monkeypatch.setattr(rollout, 'BASE', tmp_path)
    monkeypatch.setattr(rollout, 'ROOT', stage)
    monkeypatch.setattr(rollout, 'VERSION', version)
    monkeypatch.setenv('COMPOSE_PROJECT_NAME','fixture')
    monkeypatch.setattr(rollout, 'label', lambda c, k: {
        'project': 'fixture', 'project.working_dir': str(previous),
        'project.config_files': str(previous/'docker-compose.yml'),
    }[k])
    monkeypatch.setattr(rollout, 'inspect', lambda c, k: {
        '{{.State.Health.Status}}': 'healthy', '{{.Image}}': 'original-id',
        '{{.Config.Image}}': 'fixture-agent',
    }[k])
    monkeypatch.setattr(rollout, 'volumes', Mock(return_value={
        '/vault':'fixture_vault-data','/data':'fixture_agent-data',
    }))
    def run(*args, **kwargs):
        if args[-1] == '--services':
            return 'agent\nobsidian-sync' if kwargs.get('cwd') == previous else 'agent'
        if args[-1] == '--images':
            return 'fixture-agent:release-' + version
        if args[:2] == ('docker','exec'):
            return '42'
        return 'release-id'
    monkeypatch.setattr(rollout, 'run', Mock(side_effect=run))
    for action in ('queue_idle', 'timer', 'setup_drive', 'install_tools', 'verified_backup', 'validate_live'):
        monkeypatch.setattr(rollout, action, Mock())
    # The host process is private by default; don't change the pytest runner's umask.
    monkeypatch.setattr(rollout.os, 'umask', lambda *_: None)
    return rollout


def test_partial_backup_prevents_service_switch(staging):
    staging.verified_backup.side_effect = RuntimeError('copy incomplete')
    with pytest.raises(RuntimeError, match='copy incomplete'):
        staging.main(b'')
    assert not any('stop' in c.args or 'up' in c.args for c in staging.run.call_args_list)
    staging.validate_live.assert_not_called()
    assert not (staging.BASE / 'current').exists()


def test_failed_health_restores_original_image_and_services(staging):
    staging.validate_live.side_effect = RuntimeError('not ready')
    with pytest.raises(RuntimeError, match='not ready'):
        staging.main(b'')
    assert staging.run.call_args.args[-1] == '240'
    assert staging.run.call_args.kwargs['cwd'] == staging.BASE / 'original'
    assert staging.run.call_args_list[-2].args[-1] == 'fixture-agent:latest'
    assert not (staging.BASE / 'current').exists()


def test_success_requires_restores_on_both_sides_and_identical_volumes(staging):
    staging.main(b'')
    assert staging.verified_backup.call_count == staging.validate_live.call_count == 2
    assert (staging.BASE / 'current').resolve() == staging.ROOT
    staging.timer.assert_called_with(install=True)
    assert (staging.ROOT / '.env').is_symlink()


def test_unknown_volumes_stop_before_install(staging):
    staging.volumes.return_value = {}
    with pytest.raises(RuntimeError, match='Unexpected Docker volumes'):
        staging.main(b'')
    staging.setup_drive.assert_not_called()
    staging.run.assert_not_called()


def test_deployment_waits_for_enter_before_connecting(ops, monkeypatch, tmp_path):
    desktop, _ = ops
    connect = Mock()
    monkeypatch.setattr(desktop.subprocess, 'Popen', connect)
    monkeypatch.setattr(desktop.os, 'umask', lambda *_: None)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr('builtins.input', Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        desktop.deploy('operator@example.com', None)
    connect.assert_not_called()
    assert not list(tmp_path.rglob('*.key'))


def test_browser_checks_callback_and_reports_desktop_failure(ops, monkeypatch):
    desktop, _ = ops
    launch = Mock()
    monkeypatch.setattr(desktop.subprocess, 'Popen', launch)
    with pytest.raises(ValueError):
        desktop.open_browser('https://example.com')
    launch.assert_not_called()
    url = 'http://127.0.0.1:53682/auth?state=abcdefgh'
    launch.return_value.wait.return_value = 1
    assert not desktop.open_browser(url)
    launch.return_value.wait.return_value = 0
    assert desktop.open_browser(url)


@pytest.mark.parametrize('connected', [False, True])
def test_consent_only_after_staging_and_never_in_progress_log(ops, tmp_path, monkeypatch, connected):
    desktop, _ = ops
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr('builtins.input', lambda *_: '')
    monkeypatch.setattr(desktop.os, 'umask', lambda *_: None)
    # Simulate the other end of the launcher pipe without networking or an SSH login.
    def connect(target, version, size):
        if not connected:
            return [sys.executable, '-c', 'raise SystemExit(255)']
        code = desktop.RECEIVE.split('import runpy')[0].replace(
            '/opt/lazylogger-v2', str(tmp_path / 'stage')
        )
        code += "\nassert len(stream.readline()) == 65\n"
        code += "print('Browser: http://127.0.0.1:53682/auth?state=fixtureConsentLink', flush=True)\n"
        return [sys.executable, '-c', code, version, str(size)]

    opener = Mock(return_value=True)
    monkeypatch.setattr(desktop, 'connect', connect)
    monkeypatch.setattr(desktop, 'open_browser', opener)
    status = tmp_path / 'progress'
    assert desktop.deploy('operator@example.com', status) == (0 if connected else 255)
    events = status.read_text()
    assert 'fixtureConsentLink' not in events
    assert bool(list(tmp_path.rglob('*.key'))) == connected
    assert opener.call_count == int(connected)
    if connected:
        assert events.index('release staged') < events.index('Google Drive consent requested')
    else:
        assert 'OpenSSH connection failed' in events and 'Google Drive consent' not in events
