"""A failed item must not indefinitely block later items in a bounded batch."""
import ast
import logging
import os
from pathlib import Path
from types import SimpleNamespace


SOURCE = Path(__file__).resolve().parents[1] / "monitor.py"


def test_repeated_failures_allow_later_items_into_the_batch(monkeypatch):
    tree = ast.parse(SOURCE.read_text())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
              and node.name == "refresh_monitored_series")
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    rows = [{"id": n, "title": "synthetic", "checked": 0} for n in (1, 2, 3)]
    attempts = []
    clock = [0]
    def pending(status, limit):
        return sorted(rows, key=lambda row: (row["checked"], row["id"]))[:limit]
    def mark(item):
        clock[0] += 1
        next(row for row in rows if row["id"] == item)["checked"] = clock[0]
    def check(row):
        attempts.append(row["id"])
        if row["id"] in (1, 2):
            raise RuntimeError("synthetic")
        mark(row["id"])
    env = {"os": os, "log": logging.getLogger("synthetic"), "_check_one_series": check,
           "playback_guard": SimpleNamespace(defer=lambda *_args: False),
           "db": SimpleNamespace(get_monitored_series=pending, update_monitored_series=mark)}
    exec(compile(module, str(SOURCE), "exec"), env)
    monkeypatch.setenv("MONITORED_SERIES_BATCH", "2")
    env["refresh_monitored_series"]()
    env["refresh_monitored_series"]()
    assert attempts == [1, 2, 3, 1]


def test_failed_attempt_record_does_not_abort_the_batch(monkeypatch):
    tree = ast.parse(SOURCE.read_text())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
              and node.name == "refresh_monitored_series")
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    attempts = []
    def check(row):
        attempts.append(row["id"])
        raise RuntimeError("synthetic")
    def fail_record(_item):
        raise RuntimeError("synthetic")
    env = {"os": os, "log": logging.getLogger("synthetic"), "_check_one_series": check,
           "playback_guard": SimpleNamespace(defer=lambda *_args: False),
           "db": SimpleNamespace(get_monitored_series=lambda **_kwargs: [
               {"id": 1, "title": "synthetic"}, {"id": 2, "title": "synthetic"}],
               update_monitored_series=fail_record)}
    exec(compile(module, str(SOURCE), "exec"), env)
    monkeypatch.setenv("MONITORED_SERIES_BATCH", "2")
    env["refresh_monitored_series"]()
    assert attempts == [1, 2]
