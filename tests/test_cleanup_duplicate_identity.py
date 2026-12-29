"""Filename similarity alone must not delete files from different folders."""
import ast
import logging
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "cleanup.py"


def load_dedup(tmp_path):
    tree = ast.parse(SOURCE.read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in ("_strm_account_status", "_remove_duplicates")]
    module = ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[]))
    db = SimpleNamespace(delete_virtual_item_by_strm_path=Mock(), insert_repair_item=Mock())
    env = {"Path": Path, "MEDIA_PATH": str(tmp_path), "log": logging.getLogger("synthetic"),
           "_parse_folder_name": lambda _value: ("synthetic", 2020),
           "_normalize_title": lambda _value: "synthetic", "_quality_tier": lambda _path: 2,
           "_EP_FILENAME_RE": re.compile(r"S(\d+)E(\d+)", re.I), "db": db,
           "_extract_torrent_id": lambda text: (re.search(r"torrent_id=(\d+)", text) or [None, None])[1],
           "_is_available_in_mylist": lambda torrent_id, items: any(str(x.get("id")) == torrent_id for x in items),
           "media_servers": SimpleNamespace(mark_deleted=Mock()),
           "strm_generator": SimpleNamespace(_delete_spore_stubs=Mock())}
    exec(compile(module, str(SOURCE), "exec"), env)
    return env["_remove_duplicates"], db


@pytest.mark.parametrize("kind", ["movies", "series"])
def test_different_folders_with_similar_names_are_not_deduplicated(tmp_path, kind):
    paths = []
    for name in ("Synthetic A", "Synthetic B"):
        folder = tmp_path / kind / name
        if kind == "series":
            folder = folder / "Season 01"
        folder.mkdir(parents=True)
        path = folder / ("Episode S01E01.strm" if kind == "series" else "Film.strm")
        path.write_text("synthetic")
        paths.append(path)
    dedup, db = load_dedup(tmp_path)
    removed, survivors = dedup(paths, 1)
    assert removed == 0
    assert set(survivors) == set(paths)
    assert all(path.exists() for path in paths)
    db.delete_virtual_item_by_strm_path.assert_not_called()


def test_same_folder_duplicate_still_resolves(tmp_path):
    folder = tmp_path / "movies" / "Synthetic"
    folder.mkdir(parents=True)
    paths = [folder / "a.strm", folder / "b.strm"]
    for path in paths:
        path.write_text("torrent_id=900")
    dedup, _db = load_dedup(tmp_path)
    removed, survivors = dedup(paths, 1, [{"id": 900}])
    assert removed == 1
    assert len(survivors) == 1 and survivors[0].exists()


@pytest.mark.parametrize("filename", ["Episode.strm", "S01E01E02.strm"])
def test_unrecognized_series_file_remains_available_for_later_checks(tmp_path, filename):
    folder = tmp_path / "series" / "Synthetic" / "Season 01"
    folder.mkdir(parents=True)
    path = folder / filename
    path.write_text("synthetic")
    dedup, db = load_dedup(tmp_path)
    removed, survivors = dedup([path], 1)
    assert removed == 0
    assert survivors == [path]
    assert path.exists()
    db.delete_virtual_item_by_strm_path.assert_not_called()


def test_unknown_link_is_retained_beside_a_known_working_link(tmp_path):
    folder = tmp_path / "movies" / "Synthetic"
    folder.mkdir(parents=True)
    known = folder / "known.strm"
    unknown = folder / "unknown.strm"
    known.write_text("torrent_id=900")
    unknown.write_text("synthetic")
    dedup, db = load_dedup(tmp_path)
    removed, survivors = dedup([known, unknown], 1, [{"id": 900}])
    assert removed == 0 and set(survivors) == {known, unknown}
    db.delete_virtual_item_by_strm_path.assert_not_called()


def test_all_unavailable_links_are_retained(tmp_path):
    folder = tmp_path / "movies" / "Synthetic"
    folder.mkdir(parents=True)
    paths = [folder / "first.strm", folder / "second.strm"]
    for path in paths:
        path.write_text("torrent_id=1")
    dedup, db = load_dedup(tmp_path)
    removed, survivors = dedup(paths, 1, [])
    assert removed == 0 and set(survivors) == set(paths)
    db.delete_virtual_item_by_strm_path.assert_not_called()
