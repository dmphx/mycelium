"""An inconclusive repair must not delete the original file or its record."""
import ast
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "cleanup.py"


def load_repair(tmp_path, mode):
    tree = ast.parse(SOURCE.read_text())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_repair_strm")
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    stream = SimpleNamespace(info_hash="invented", magnet="invented")
    def add(*_args, **_kwargs):
        if mode == "add_failed":
            raise RuntimeError("synthetic")
    torbox = SimpleNamespace(check_cached=lambda _items: set(), add_magnet=add,
                             wait_until_ready=lambda _hash: {"id": 1})
    def produce(_item):
        (tmp_path / "other.strm").write_text("synthetic replacement")
        return 1
    db = SimpleNamespace(insert_repair_item=Mock(), delete_virtual_item_by_strm_path=Mock())
    sg = SimpleNamespace(process_torrent=produce, _delete_spore_stubs=Mock())
    names = {"Path": Path, "MEDIA_PATH": str(tmp_path), "log": logging.getLogger("synthetic"),
             "db": db, "torbox": torbox, "strm_generator": sg,
             "media_servers": SimpleNamespace(mark_deleted=Mock()),
             "_extract_torrent_id": lambda _value: "1", "_is_available_in_mylist": lambda *_args: False,
             "_parse_folder_name": lambda _value: ("synthetic", None),
             "_resolve_imdb": lambda *_args: None if mode == "unresolved" else "tt1234567",
             "_fetch_candidates": lambda *_args: [] if mode == "empty" else [stream],
             "_RateLimitedError": type("RateLimited", (Exception,), {}), "TorrentioStream": object}
    exec(compile(module, str(SOURCE), "exec"), names)
    return names["_repair_strm"], db


@pytest.mark.parametrize("mode", ["unresolved", "empty", "add_failed", "other_file"])
def test_unverified_replacement_keeps_original_and_record(tmp_path, mode):
    original = tmp_path / "original.strm"
    original.write_text("synthetic original")
    repair, db = load_repair(tmp_path, mode)
    assert repair(original, 1, []) == ("created" if mode == "other_file" else "failed")
    assert original.read_text() == "synthetic original"
    db.delete_virtual_item_by_strm_path.assert_not_called()
