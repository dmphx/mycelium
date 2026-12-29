"""Synthetic interruption checks for queued work."""
import ast
import logging
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "retry_queue.py"


def setup_queue(monkeypatch):
    tree = ast.parse(SOURCE.read_text())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_due")
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    row = {"id": 1, "title": "synthetic", "media_type": "movie", "imdb_id": "tt1234567", "seasons": "", "attempt": 1}
    pending = {1: row}
    db = SimpleNamespace(get_due_retries=lambda: list(pending.values()),
                         remove_retry=lambda item: pending.pop(item))
    processor = SimpleNamespace(process=lambda *_args, **_kwargs: True)
    quota = SimpleNamespace(createtorrent_usage=lambda: {"count": 0, "resets_in_sec": 0},
                            _CREATETORRENT_LIMIT_HOUR=60)
    monkeypatch.setitem(sys.modules, "processor", processor)
    monkeypatch.setitem(sys.modules, "torbox", quota)
    monkeypatch.setitem(sys.modules, "metrics_prom", SimpleNamespace(
        retry_attempts_total=SimpleNamespace(inc=lambda *_args: None)))
    namespace = {"db": db, "log": logging.getLogger("synthetic"),
                 "MediaRequest": lambda **kwargs: SimpleNamespace(**kwargs),
                 "schedule": lambda *_args: None}
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace, processor, pending


def test_interrupted_processing_leaves_the_original_retry(monkeypatch):
    namespace, processor, pending = setup_queue(monkeypatch)
    def interrupted(*_args, **_kwargs):
        raise SystemExit(1)
    processor.process = interrupted
    with pytest.raises(SystemExit):
        namespace["run_due"]()
    assert list(pending) == [1]
    processor.process = lambda *_args, **_kwargs: True
    assert namespace["run_due"]() == 1
    assert pending == {}


def test_failed_requeue_keeps_original_retry(monkeypatch):
    namespace, processor, pending = setup_queue(monkeypatch)
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic")
    processor.process = fail
    namespace["schedule"] = fail
    namespace["run_due"]()
    assert list(pending) == [1]


def test_replacement_retry_is_saved_before_original_is_removed(monkeypatch):
    namespace, processor, pending = setup_queue(monkeypatch)
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic")
    processor.process = fail
    namespace["schedule"] = lambda *_args: pending.update({2: {"id": 2}})
    assert namespace["run_due"]() == 1
    assert list(pending) == [2]


def test_failed_removal_keeps_work_for_a_later_run(monkeypatch):
    namespace, _processor, pending = setup_queue(monkeypatch)
    def fail(_item):
        raise RuntimeError("synthetic")
    namespace["db"].remove_retry = fail
    assert namespace["run_due"]() == 0
    assert list(pending) == [1]


def test_failed_removal_does_not_block_later_items(monkeypatch):
    namespace, processor, pending = setup_queue(monkeypatch)
    pending[2] = dict(pending[1], id=2, title="second")
    seen = []
    processor.process = lambda request, **_kwargs: seen.append(request.title)
    def remove(item):
        if item == 1:
            raise RuntimeError("invented")
        pending.pop(item)
    namespace["db"].remove_retry = remove
    assert namespace["run_due"]() == 1
    assert seen == ["synthetic", "second"]
    assert list(pending) == [1]
