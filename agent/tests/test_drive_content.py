"""Only user-visible content belongs in Drive; no network access in tests."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from zipfile import ZipFile

import pytest


@pytest.fixture
def content(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops'))
    import drive_content
    return drive_content


def put(base, rel, text='note'):
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')
    return p


def test_scoped_tree_and_zip_preserve_paths_no_symlinks_or_configs(content, tmp_path):
    vault, tree = tmp_path / 'vault', tmp_path / 'tree'
    files = {'2026/12/20261217.md': 'caffè', 'Links/2026/12/ai-key-findings.md': 'summary',
             'Attachments/2026/12/photo.jpg': 'picture', 'Entities/Projects/Car.md': 'notes',
             'Attachments/2026/12/minutes.pdf': 'attachment'}
    for rel, text in files.items():
        put(vault, rel, text)
    for rel in ['.obsidian/config.md', '.trash/private.md', 'Attachments/.env',
                'Attachments/drive.conf', 'Attachments/backup.key', 'Attachments/vault.sqlite-wal',
                '.env', '.secrets.md', 'app/queue.sqlite', 'other/bot.json', 'data/checkpoints.sqlite']:
        put(vault, rel, 'private')
    private = put(tmp_path, 'private/personal.md', 'private')
    (vault / 'Attachments/bad.pdf').symlink_to(private)
    (vault / 'Attachments/external').symlink_to(private.parent, target_is_directory=True)
    selected = content.select(vault, tree, 'Attachments')
    assert selected.keys() == files.keys()
    assert (tree / 'Daily Notes/2026/12/20261217.md').read_text() == 'caffè'
    target = tmp_path / 'archive.zip'
    content.make_zip(selected, target)
    with ZipFile(target) as archive:
        assert archive.testzip() is None
        assert {i.filename for i in archive.infolist()} == {'vault/' + rel for rel in files}
        for item in archive.infolist():
            assert not item.flag_bits & 1
            assert archive.read(item) == files[item.filename.removeprefix('vault/')].encode()
    with pytest.raises(FileExistsError):
        content.make_zip(selected, target)


def test_daily_capture_windows_and_minutes_not_transcripts(content, tmp_path):
    saved = {
        '2016/01/20160103.md': '## Links\n- Ancient',
        '2026/11/20261118.md': '## Links\n- Outside time window',
        '2026/11/20261119.md': '## 🔗 Links\n- First day in range',
        '2026/12/20261211.md': '## 💡 Ideas\n- Idea outside week',
        '2026/12/20261212.md': '## ✍️ Notes\n- First day in week',
        '2026/12/20261218.md': '## 🔗 Links\n- [10:45] [[2016|Example]] — My comment — https://example.org\n'
                                '## ✍️ Notes\n- [11:00] Italian: caffè\n  > Private original\n## ✅ Tasks\n- [ ] buy coffee',
        '2026/12/20261219.md': '## Notes\n- Tomorrow',
        'Tasks/Tasks.md': '## Open\n- [ ] Meeting with [[Gianna]]\n- [x] Done',
        'Meetings/2026/12/20261218-1000-meeting-abc.md': '# Title\n\n## Minutes\nDecision\n\n## Transcript\n> Secret\n> ## Minutes\n> not a decision',
        'Meetings/2026/12/20261218-1100-meeting-other.md': '# Title\n## Minutes\nIncomplete record',
    }
    files = {r: put(tmp_path, r, t) for r, t in saved.items()}
    docs = content.documents(files, date(2026, 12, 18), 'Tasks/Tasks.md')
    all_text = ''.join(docs.values())
    assert len(docs) == 5 and 'Ancient' not in all_text and 'Secret' not in all_text
    assert 'Private original' not in all_text and 'Incomplete record' not in all_text and 'Tomorrow' not in all_text
    assert 'First day in range' in docs['Recent Reading'] and 'Outside time window' not in all_text
    assert 'Example — My comment — https://example.org' in docs['Recent Reading']
    assert 'Idea outside week' in docs['Recent Notes'] and 'Idea outside week' not in docs['Weekly Review']
    assert 'First day in week' in docs['Weekly Review'] and 'buy coffee' in docs['Weekly Review']
    assert 'Meeting with Gianna' in docs['Open Tasks'] and 'Done' not in docs['Open Tasks']
    assert 'Decision' in docs['Meeting Minutes'] and 'Decision' not in docs['Recent Reading']
    assert 'caffè' in docs['Recent Notes']


def test_sources_bounded_even_for_a_single_huge_note(content, tmp_path):
    rel = '2026/12/20261218.md'
    raw = '## Links\n' + ('- reading\n' * 1300) + '## Notes\n- ' + ('A' * 400000)
    files = {rel: put(tmp_path, rel, raw)}
    docs = content.documents(files, date(2026,12,18), 'Tasks/Tasks.md')
    assert 'Limited selection' in docs['Recent Reading']
    assert 'Limited selection' in docs['Recent Notes']
    assert max(map(len, docs.values())) < 181_000
    assert files[rel].read_text() == raw


def test_empty_and_ambiguous_archives_refused(content, tmp_path):
    vault = tmp_path / 'vault'
    put(vault, 'Attachments/file.doc')
    with pytest.raises(RuntimeError, match='empty'):
        content.select(vault, tmp_path / 'empty', 'Attachments')
    put(vault, '2026/12/20261218.md')
    put(vault, 'Daily Notes/2026/12/20261218.md')
    with pytest.raises(RuntimeError, match='Ambiguous'):
        content.select(vault, tmp_path / 'duplicate', 'Attachments')
