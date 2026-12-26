"""Ensure synthetic stand-ins reference names exposed by the source modules."""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("filename,names", [
    ("db.py", {"get_virtual_item", "get_virtual_item_by_episode", "load_spore_tracks", "record_episode_selection"}),
    ("settings.py", {"get"}),
    ("torbox.py", {"RateLimited", "check_cached_files", "find_by_hash", "_is_ready"}),
    ("mp4_faststart.py", {"MIN_MEDIA_BYTES", "build_and_cache", "load_bound", "load", "serve_bytes", "fetch_range", "probe_size"}),
])
def test_standin_names_exist_in_real_source(filename, names):
    tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
    exported = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            exported.add(node.name)
        elif isinstance(node, ast.Assign):
            exported.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            exported.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            exported.update(alias.asname or alias.name for alias in node.names)
    assert not (names - exported)


@pytest.mark.parametrize('filename,expected', [
    ('db.py', {'get_virtual_item': ('token',), 'get_virtual_item_by_episode': ('imdb_id', 'season', 'episode'),
               'load_spore_tracks': ('token',), 'record_episode_selection': ('run_id', 'content_key', 'info_hash', 'protocol', 'outcome')}),
    ('settings.py', {'get': ('key', 'default')}),
    ('torbox.py', {'check_cached_files': ('hashes', 'timeout'), 'find_by_hash': ('info_hash',), '_is_ready': ('item',)}),
    ('mp4_faststart.py', {'load_bound': ('token', 'expected'), 'load': ('token',),
                          'serve_bytes': ('info', 'cdn_url', 'v_start', 'v_end'),
                          'build_and_cache': ('cdn_url', 'token'), 'probe_size': ('cdn_url',), '_get': ('url', 'start', 'end')}),
])
def test_standin_call_signatures_match_real_source(filename, expected):
    tree = ast.parse((ROOT / filename).read_text(encoding='utf-8'))
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for name, prefix in expected.items():
        args = functions[name].args.posonlyargs + functions[name].args.args
        assert tuple(arg.arg for arg in args[:len(prefix)]) == prefix, name
    if filename == 'mp4_faststart.py':
        assert any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                   and node.value.id == '_get' and any(isinstance(target, ast.Name) and target.id == 'fetch_range'
                   for target in node.targets) for node in tree.body)
    if filename == 'torbox.py':
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'RateLimited')
        assert any(isinstance(base, ast.Name) and base.id == 'Exception' for base in cls.bases)
