"""Synthetic overlap of manual and scheduled background scans."""
import threading
from types import SimpleNamespace

import pytest
import upgrader


@pytest.mark.parametrize('job', ['auto', 'pack'])
def test_same_scan_cannot_run_twice(monkeypatch, job):
    entered, release = threading.Event(), threading.Event()
    calls, results = [], []
    def work():
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return 1 if job == 'auto' else {}
    monkeypatch.setattr(upgrader, 'playback_guard', SimpleNamespace(defer=lambda _name: False))
    monkeypatch.setattr(upgrader, '_settings', SimpleNamespace(get=lambda key, default=None:
        job == 'auto' if key == 'CATBOX_MODE' else True))
    monkeypatch.setattr(upgrader, 'db', SimpleNamespace(get_all_monitored_series=lambda: []))
    monkeypatch.setattr(upgrader, '_folder_imdb_votes', lambda: {})
    if job == 'auto':
        monkeypatch.setattr(upgrader, '_run_auto_upgrade_catbox', work)
        target = upgrader.run_auto_upgrade
    else:
        monkeypatch.setattr(upgrader, '_group_episode_strms_by_season', work)
        target = upgrader.run_pack_consolidation
    thread = threading.Thread(target=lambda: results.append(target()))
    thread.start()
    try:
        assert entered.wait(5)
        assert target() == 0
        assert calls == [1]
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert len(results) == 1


@pytest.mark.parametrize('job', ['auto', 'pack'])
def test_scan_lock_is_released_when_scan_raises(monkeypatch, job):
    monkeypatch.setattr(upgrader, 'playback_guard', SimpleNamespace(defer=lambda _name: False))
    monkeypatch.setattr(upgrader, '_settings', SimpleNamespace(get=lambda key, default=None:
        job == 'auto' if key == 'CATBOX_MODE' else True))
    monkeypatch.setattr(upgrader, 'db', SimpleNamespace(get_all_monitored_series=lambda: []))
    monkeypatch.setattr(upgrader, '_folder_imdb_votes', lambda: {})
    name, target = (('_run_auto_upgrade_catbox', upgrader.run_auto_upgrade) if job == 'auto'
                    else ('_group_episode_strms_by_season', upgrader.run_pack_consolidation))
    def fail():
        raise RuntimeError('invented')
    monkeypatch.setattr(upgrader, name, fail)
    with pytest.raises(RuntimeError):
        target()
    monkeypatch.setattr(upgrader, name, lambda: 1 if job == 'auto' else {})
    assert target() == (1 if job == 'auto' else 0)
