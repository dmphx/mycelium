"""The start record is retried without repeating the maintenance action."""
from contextlib import contextmanager
import sqlite3
import sys
from types import SimpleNamespace

import pytest

import maintenance


@pytest.fixture
def database(monkeypatch, tmp_path):
    path = tmp_path / "test.db"
    conn = sqlite3.connect(path, isolation_level=None, timeout=0)
    conn.execute("CREATE TABLE maintenance_runs (id INTEGER PRIMARY KEY, job_id TEXT, source TEXT, started_at TEXT, status TEXT DEFAULT 'running', finished_at TEXT, duration_seconds REAL, result_json TEXT, note_code TEXT)")
    @contextmanager
    def connect():
        yield conn
    monkeypatch.setitem(sys.modules, "db", SimpleNamespace(_connect=connect))
    yield path, conn
    conn.close()


@pytest.mark.parametrize("job", maintenance.JOBS)
def test_start_record_retries_a_released_database_lock(database, monkeypatch, job):
    path, conn = database
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    pauses = []
    calls = []
    def release(delay):
        pauses.append(delay)
        blocker.execute("ROLLBACK")
    monkeypatch.setattr(maintenance.time, "sleep", release)
    try:
        result = maintenance.run(job, lambda: calls.append(job) or {"scanned": 1})
        assert result["run_status"] == "succeeded"
        assert calls == [job]
        assert len(pauses) == 1
        assert conn.execute("SELECT COUNT(*) FROM maintenance_runs WHERE job_id=?", (job,)).fetchone()[0] == 1
    finally:
        blocker.close()


def test_start_record_gives_up_after_bounded_lock_retries(database, monkeypatch):
    path, conn = database
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    pauses = []
    calls = []
    monkeypatch.setattr(maintenance.time, "sleep", pauses.append)
    try:
        with pytest.raises(sqlite3.OperationalError) as exc:
            maintenance.run("repair_strms", lambda: calls.append(1) or {})
        assert exc.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert len(pauses) == 4
        assert pauses == sorted(pauses)
        assert sum(pauses) <= 35
        assert calls == []
        assert conn.execute("SELECT COUNT(*) FROM maintenance_runs").fetchone()[0] == 0
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_non_lock_start_failure_is_not_retried(database, monkeypatch):
    _, conn = database
    conn.execute("DROP TABLE maintenance_runs")
    pauses = []
    monkeypatch.setattr(maintenance.time, "sleep", pauses.append)
    with pytest.raises(sqlite3.OperationalError):
        maintenance.run("repair_strms", lambda: {})
    assert pauses == []


def test_task_failure_is_not_retried(database, monkeypatch):
    pauses = []
    calls = []
    monkeypatch.setattr(maintenance.time, "sleep", pauses.append)
    def fail():
        calls.append(1)
        raise RuntimeError("synthetic")
    with pytest.raises(maintenance.MaintenanceFailed):
        maintenance.run("repair_strms", fail)
    assert calls == [1]
    assert pauses == []


def test_final_attempt_can_start_after_four_busy_results(database, monkeypatch):
    path, conn = database
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    pauses = []
    calls = []
    def release_on_fourth(delay):
        pauses.append(delay)
        if len(pauses) == 4:
            blocker.execute("ROLLBACK")
    monkeypatch.setattr(maintenance.time, "sleep", release_on_fourth)
    try:
        assert maintenance.run("repair_strms", lambda: calls.append(1) or {})["run_status"] == "succeeded"
        assert pauses == [1, 2, 3, 4]
        assert calls == [1]
        assert conn.execute("SELECT COUNT(*) FROM maintenance_runs").fetchone()[0] == 1
    finally:
        blocker.close()


def test_finish_lock_does_not_repeat_the_task(database, monkeypatch):
    path, _ = database
    blocker = sqlite3.connect(path, isolation_level=None)
    pauses = []
    calls = []
    monkeypatch.setattr(maintenance.time, "sleep", pauses.append)
    def task():
        calls.append(1)
        blocker.execute("BEGIN IMMEDIATE")
        return {}
    try:
        with pytest.raises(sqlite3.OperationalError):
            maintenance.run("repair_strms", task)
        assert calls == [1]
        assert pauses == []
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
