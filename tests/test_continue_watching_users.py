"""Synthetic Jellyfin responses for the resume scheduler."""
from types import SimpleNamespace

import pytest
import requests

import continue_watching as cw

USER1 = '11111111111141118111111111111111'
USER2 = '22222222222242228222222222222222'
BASE = 'https://media.example.test'


def result(payload, status=200):
    def check():
        if status >= 400:
            raise requests.HTTPError('synthetic')
    return SimpleNamespace(status_code=status, json=lambda: payload, raise_for_status=check)


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(cw, '_settings', SimpleNamespace(get=lambda k, default='': {
        'JELLYFIN_URL': BASE, 'JELLYFIN_API_KEY': 'synthetic-key'}.get(k, default)))
    monkeypatch.setattr(cw, 'jellyfin', SimpleNamespace(
        auth_header=lambda key: {'Authorization': f'MediaBrowser Token="{key}"'}))


def test_each_enabled_user_uses_a_valid_explicit_id(settings, monkeypatch):
    calls = []
    users = [{'Id': USER1, 'Policy': {'IsDisabled': False}},
             {'Id': '22222222-2222-4222-8222-222222222222', 'Policy': {'IsDisabled': False}},
             {'Id': USER1, 'Policy': {'IsDisabled': False}},
             {'Id': '33333333333343338333333333333333', 'Policy': {'IsDisabled': True}},
             {'Id': '../bad', 'Policy': {'IsDisabled': False}},
             {'Id': '44444444444444448444444444444444'}]
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return result(users if url.endswith('/Users') else {'Items': [{'Type': 'Episode'}]})
    monkeypatch.setattr(cw.requests, 'get', get)
    assert len(cw._jellyfin_resume_items()) == 2
    assert [u for u, _ in calls] == [BASE + '/Users', BASE + '/Users/' + USER1 + '/Items/Resume', BASE + '/Users/' + USER2 + '/Items/Resume']
    assert all(k['headers'] == {'Authorization': 'MediaBrowser Token="synthetic-key"'} and k['allow_redirects'] is False for _, k in calls)


@pytest.mark.parametrize('payload', [None, {}, 'bad', [None] * 101])
def test_bad_user_inventory_fails_closed(settings, monkeypatch, payload):
    monkeypatch.setattr(cw.requests, 'get', lambda *a, **k: result(payload))
    assert cw._jellyfin_resume_items() == []


def test_failed_user_does_not_prevent_other_user(settings, monkeypatch):
    def get(url, **kwargs):
        if url.endswith('/Users'):
            return result([{'Id': x, 'Policy': {'IsDisabled': False}} for x in (USER1, USER2)])
        if USER1 in url:
            raise requests.Timeout('private detail')
        return result({'Items': [{'Type': 'Episode'}]})
    monkeypatch.setattr(cw.requests, 'get', get)
    assert cw._jellyfin_resume_items() == [{'Type': 'Episode'}]


def test_redirect_is_not_treated_as_user_inventory(settings, monkeypatch):
    monkeypatch.setattr(cw.requests, 'get', lambda *a, **k: result([], 302))
    assert cw._jellyfin_resume_items() == []


def test_duplicate_series_does_not_start_duplicate_search(monkeypatch):
    monkeypatch.setattr(cw, '_jellyfin_resume_items', lambda: [{'Type': 'Episode', 'SeriesName': 'Example'}] * 2)
    monkeypatch.setattr(cw.db, 'get_all_monitored_series', lambda: [{'title': 'Example', 'imdb_id': 'tt1234567'}])
    monkeypatch.setattr(cw.db, 'get_wanted_episodes', lambda: [{'imdb_id': 'tt1234567', 'season': 1, 'episode': 2}])
    calls = []
    monkeypatch.setattr(cw.monitor, 'search_episode_now', lambda *a: calls.append(a))
    assert cw.prioritize_next_episodes() == 1
    assert len(calls) == 1
