"""Collision deferral must not hide an unsuccessful queue write."""
import ast
from contextlib import contextmanager
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "processor.py"


def load_process(enqueue):
    tree = ast.parse(SOURCE.read_text())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "process")
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    @contextmanager
    def occupied(*_args, **_kwargs):
        yield False
    env = {"MediaRequest": object, "locks": SimpleNamespace(imdb_mutex=occupied),
           "db": SimpleNamespace(enqueue_retry=enqueue), "log": logging.getLogger("synthetic")}
    exec(compile(module, str(SOURCE), "exec"), env)
    return env["process"]


def test_failed_collision_requeue_is_not_hidden():
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic")
    request = SimpleNamespace(imdb_id="tt1234567", title="synthetic", media_type="movie", seasons=[])
    with pytest.raises(RuntimeError):
        load_process(fail)(request, _retry_attempt=1)


def test_successful_collision_requeue_returns_false():
    calls = []
    request = SimpleNamespace(imdb_id="tt1234567", title="synthetic", media_type="movie", seasons=[])
    assert load_process(lambda *a, **kw: calls.append((a, kw)))(request, _retry_attempt=1) is False
    assert len(calls) == 1
