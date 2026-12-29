import monitor
from torrentio import TorrentioStream


def _stream(title, *, usenet=True):
    return TorrentioStream(
        name=title,
        title=title,
        info_hash=("a" if usenet else "b") * 40,
        quality="1080p",
        seeders=1,
        size_gb=1.0,
        is_season_pack=False,
        source="test",
        protocol="usenet" if usenet else "torrent",
        nzb_url="https://example.invalid/item.nzb" if usenet else None,
    )


def test_ambiguous_nzb_requires_current_episode_title_after_sanity_failure():
    classic = _stream("Bleach S02E01 1080p BluRay")
    current = _stream("Bleach S02E01 The Blood Warfare 1080p WEB-DL")

    assert monitor._safe_episode_nzbs(
        [classic, current], "The Blood Warfare", True, "Bleach S02E01"
    ) == [current]


def test_nzb_numbering_remains_available_without_a_sanity_conflict():
    numbered = _stream("Example Show S03E04 1080p WEB-DL")

    assert monitor._safe_episode_nzbs(
        [numbered], "An Episode Title", False, "Example Show S03E04"
    ) == [numbered]


def test_number_collision_requires_title_when_no_candidate_has_current_title():
    classic = _stream("Bleach S02E01 1080p BluRay")

    assert monitor._episode_requires_title_verification(
        [classic], "The Blood Warfare", False
    )


def test_matching_current_title_resolves_number_collision_without_sanity_failure():
    current = _stream("Bleach S02E01 The Blood Warfare 1080p WEB-DL")

    assert not monitor._episode_requires_title_verification(
        [current], "The Blood Warfare", False
    )


def test_cached_fallback_without_current_title_is_removed_after_sanity_failure():
    generic = _stream("Bleach S02E20 1080p WEB-DL", usenet=False)
    current = _stream("Bleach S02E20 I AM THE EDGE 1080p WEB-DL", usenet=False)

    assert monitor._episode_title_verified_candidates(
        [generic, current], "I AM THE EDGE", True
    ) == [current]


def test_cached_fallbacks_remain_available_without_identity_ambiguity():
    generic = _stream("Example Show S03E04 1080p WEB-DL", usenet=False)

    assert monitor._episode_title_verified_candidates(
        [generic], "An Episode Title", False
    ) == [generic]


def test_episode_exists_in_zero_padded_season_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "MEDIA_PATH", str(tmp_path))
    monitor.db.get_virtual_item_by_episode.return_value = None
    episode = tmp_path / "series" / "Example Show" / "Season 01" / "Example Show S01E05.strm"
    episode.parent.mkdir(parents=True)
    episode.write_text("https://example.invalid/stream", encoding="utf-8")

    assert monitor.strm_exists_episode("Example Show", 1, 5, imdb_id="tt1234567")


import pytest


@pytest.mark.parametrize("present,asked,expected", [
    ("Bleach S01E100.strm", 10, False),   # used to match by substring
    ("Bleach S01E104.strm", 10, False),
    ("Bleach S01E1001.strm", 100, False),
    ("Bleach S01E10.strm", 10, True),
    ("Bleach S01E104.strm", 104, True),
    ("Bleach S01E1001.strm", 1001, True),
])
def test_episode_file_match_is_exact_not_a_prefix(tmp_path, monkeypatch, present, asked, expected):
    monkeypatch.setattr(monitor, "MEDIA_PATH", str(tmp_path))
    monitor.db.get_virtual_item_by_episode.return_value = None
    episode = tmp_path / "series" / "Bleach" / "Season 01" / present
    episode.parent.mkdir(parents=True)
    episode.write_text("https://example.invalid/stream", encoding="utf-8")

    assert monitor.strm_exists_episode("Bleach", 1, asked, imdb_id="tt0434665") is expected


@pytest.mark.parametrize("folder,present,season,episode,expected", [
    ("Season 157", "House Hunters International S157E01.strm", 157, 1, True),
    ("Season 157", "House Hunters International S157E010.strm", 157, 1, False),
    ("Season 2024", "Daily Show S2024E05.strm", 2024, 5, True),
    ("Season 01", "Show XS01E05.strm", 1, 5, False),
])
def test_long_seasons_are_matched_exactly(tmp_path, monkeypatch, folder, present, season,
                                          episode, expected):
    # The substring test used to find S157E01; a two-digit season group would not.
    monkeypatch.setattr(monitor, "MEDIA_PATH", str(tmp_path))
    monitor.db.get_virtual_item_by_episode.return_value = None
    show = present.rsplit(" S", 1)[0]
    path = tmp_path / "series" / show / folder / present
    path.parent.mkdir(parents=True)
    path.write_text("https://example.invalid/stream", encoding="utf-8")

    assert monitor.strm_exists_episode(show, season, episode, imdb_id="tt0000001") is expected


def test_sync_puts_a_lost_episode_back_to_wanted(tmp_path, monkeypatch):
    """The collapse left E10 'found' beside a surviving E104; the next metadata
    sync must re-derive it as wanted, while the episode that exists stays found."""
    monkeypatch.setattr(monitor, "MEDIA_PATH", str(tmp_path))
    monitor.db.get_virtual_item_by_episode.return_value = None
    season = tmp_path / "series" / "Bleach" / "Season 01"
    season.mkdir(parents=True)
    (season / "Bleach S01E104.strm").write_text("https://example.invalid/stream", encoding="utf-8")
    monkeypatch.setattr(monitor.tmdb, "get_season_episodes", lambda *a: [
        {"episode_number": 10, "air_date": "2005-01-01"},
        {"episode_number": 104, "air_date": "2007-01-01"}])
    monitor.db.mark_episode_status.reset_mock()

    monitor._sync_wanted("tt0434665", 30984, "Bleach", [1])

    marks = {c.args[2]: c.args[3] for c in monitor.db.mark_episode_status.call_args_list}
    assert marks == {10: "wanted", 104: "found"}


def test_renumbered_episode_with_item_at_its_absolute_number_stays_found(monkeypatch):
    """episode_scheme's renumber moves the item to the absolute episode and marks
    that row found; the exact-key item lookup keeps it found."""
    monitor.db.get_virtual_item_by_episode.side_effect = (
        lambda imdb_id, season, episode: {"token": "renumbered"} if (season, episode) == (1, 1001) else None)
    try:
        assert monitor.strm_exists_episode("No Folder Show", 1, 1001, imdb_id="tt0388629") is True
        assert monitor.strm_exists_episode("No Folder Show", 1, 100, imdb_id="tt0388629") is False
    finally:
        monitor.db.get_virtual_item_by_episode.side_effect = None


def test_virtual_episode_is_authoritative_without_matching_folder(monkeypatch):
    monitor.db.get_virtual_item_by_episode.return_value = {"token": "already-registered"}

    assert monitor.strm_exists_episode("Renamed Show", 1, 2, imdb_id="tt7654321")


def test_add_series_canonicalizes_placeholder_title_before_wanted_sync(monkeypatch):
    import strm_generator

    monitor.db.upsert_monitored_series.reset_mock()
    monkeypatch.setattr(monitor.tmdb, "find_by_imdb", lambda *_args, **_kwargs: 71795)
    monkeypatch.setattr(
        strm_generator,
        "_canonical_series_folder",
        lambda _imdb_id: "Criminal Minds (2017)",
    )
    sync_calls = []
    monkeypatch.setattr(
        monitor,
        "_sync_wanted",
        lambda imdb_id, tmdb_id, title, seasons: sync_calls.append(
            (imdb_id, tmdb_id, title, seasons)
        ),
    )

    monitor.add_series("tt6568694", "tt6568694", [1])

    monitor.db.upsert_monitored_series.assert_called_once_with(
        "tt6568694", 71795, "Criminal Minds (2017)", [1], merge=monitor.shared_processed
    )
    assert sync_calls == [("tt6568694", 71795, "Criminal Minds (2017)", [1])]


def _add_series_with_row(monkeypatch, row):
    """add_series against a store that holds `row` and applies the merge the way db does."""
    written = []

    def upsert(imdb_id, tmdb_id, title, seasons, monitor_mode="all", added_at_date=None, merge=None):
        mode, merged, _date, future_from = merge(row, monitor_mode, seasons, added_at_date)
        written.append((mode, merged))
        return {"status": "active", "monitor_mode": mode, "seasons": ",".join(map(str, merged)),
                "added_at_date": (row or {}).get("added_at_date"), "future_from": future_from}
    monkeypatch.setattr(monitor.db, "upsert_monitored_series", upsert, raising=False)
    monkeypatch.setattr(monitor.tmdb, "find_by_imdb", lambda *_args, **_kwargs: 4242)
    synced = []
    monkeypatch.setattr(monitor, "_sync_wanted", lambda *args, **kwargs: synced.append((args, kwargs)))
    monitor.add_series("tt0424242", "Synthetic Show", [2])
    return written, synced


@pytest.mark.parametrize("mode,stored,since", [("selected", "2,4", None), ("future", "1,2,3", "2026-10-21"),
                                               ("selected", "4", None)])
def test_processing_a_release_keeps_a_chosen_monitoring_scope(monkeypatch, mode, stored, since):
    row = {"status": "active", "monitor_mode": mode, "seasons": stored, "added_at_date": since}
    written, synced = _add_series_with_row(monkeypatch, row)
    seasons = sorted({int(s) for s in stored.split(",")} | {2})

    assert written == [(mode, seasons)]
    assert synced == [(("tt0424242", 4242, "Synthetic Show", seasons), {"monitor_mode": mode, "since": since})]


@pytest.mark.parametrize("row,seasons", [
    (None, [2]),
    ({"status": "ended", "monitor_mode": "selected", "seasons": "4"}, [2]),
    # A shared all row keeps every season it has: processing season 2 for one request drops none.
    ({"status": "active", "monitor_mode": "all", "seasons": "1,2,3,4,5"}, [1, 2, 3, 4, 5]),
    ({"status": "active", "monitor_mode": "all", "seasons": "1"}, [1, 2]),
])
def test_processing_a_release_on_an_unscoped_row_adds_and_never_drops_seasons(monkeypatch, row, seasons):
    written, synced = _add_series_with_row(monkeypatch, row)

    assert written == [("all", seasons)]
    assert synced == [(("tt0424242", 4242, "Synthetic Show", seasons), {})]


@pytest.mark.parametrize("existing,mode,seasons,expected", [
    (None, "selected", [2], ("selected", [2])),
    ({"status": "active", "monitor_mode": "selected", "seasons": "1"}, "selected", [3, 2], ("selected", [1, 2, 3])),
    ({"status": "active", "monitor_mode": "all", "seasons": "1,2,3"}, "selected", [2], ("all", [1, 2, 3])),
    # A future row lists every season; a selected request keeps only its own in full, and
    # shared_future_from keeps the future coverage.
    ({"status": "active", "monitor_mode": "future", "seasons": "1,2"}, "selected", [1], ("selected", [1])),
    ({"status": "ended", "monitor_mode": "all", "seasons": "1,2,3"}, "selected", [2], ("selected", [2])),
    ({"status": "active", "monitor_mode": "selected", "seasons": "2"}, "all", [1, 2, 3], ("all", [1, 2, 3])),
    ({"status": "active", "monitor_mode": "future", "seasons": "1,2"}, "all", [1, 2, 3], ("all", [1, 2, 3])),
    # A future request leaves an all or selected row exactly as it is.
    ({"status": "active", "monitor_mode": "all", "seasons": "1,2"}, "future", [1, 2, 3], ("all", [1, 2])),
    ({"status": "active", "monitor_mode": "selected", "seasons": "2"}, "future", [1, 2, 3], ("selected", [2])),
    ({"status": "active", "monitor_mode": "future", "seasons": "1,2"}, "future", [1, 2, 3], ("future", [1, 2, 3])),
    ({"status": "ended", "monitor_mode": "all", "seasons": "1,2"}, "future", [1, 2, 3], ("future", [1, 2, 3])),
    (None, "future", [1, 2], ("future", [1, 2])),
])
def test_a_request_adds_to_shared_monitoring_and_never_narrows_it(existing, mode, seasons, expected):
    assert monitor.shared_policy(existing, mode, seasons) == expected


@pytest.mark.parametrize("existing,mode,starts_on,expected", [
    (None, "future", "2031-05-06", "2031-05-06"),
    ({"status": "active", "monitor_mode": "future", "added_at_date": "2031-01-02"}, "future", "2031-05-06", "2031-01-02"),
    ({"status": "active", "monitor_mode": "future", "added_at_date": "2031-09-09"}, "future", "2031-05-06", "2031-05-06"),
    ({"status": "ended", "monitor_mode": "future", "added_at_date": "2031-01-02"}, "future", "2031-05-06", "2031-05-06"),
    ({"status": "active", "monitor_mode": "future", "added_at_date": "2031-01-02"}, "selected", None, None),
])
def test_a_future_request_never_moves_a_shared_start_date_later(existing, mode, starts_on, expected):
    assert monitor.shared_start(existing, mode, starts_on) == expected


@pytest.mark.parametrize("existing,mode,starts_on,expected", [
    (None, "future", "2031-05-06", None),
    ({"status": "ended", "monitor_mode": "selected", "future_from": "2031-01-02"}, "selected", None, None),
    # A future request on a selected row is kept beside the chosen seasons; the earliest date wins.
    ({"status": "active", "monitor_mode": "selected"}, "future", "2031-05-06", "2031-05-06"),
    ({"status": "active", "monitor_mode": "selected"}, "future", None, "2030-02-03"),
    ({"status": "active", "monitor_mode": "selected", "future_from": "2031-01-02"}, "future", "2031-05-06", "2031-01-02"),
    ({"status": "active", "monitor_mode": "selected", "future_from": "2031-09-09"}, "future", "2031-05-06", "2031-05-06"),
    ({"status": "active", "monitor_mode": "selected", "future_from": "2031-01-02"}, "selected", None, "2031-01-02"),
    ({"status": "active", "monitor_mode": "selected"}, "selected", None, None),
    # A selected request on a future row keeps the row's own start.
    ({"status": "active", "monitor_mode": "future", "added_at_date": "2031-03-04"}, "selected", None, "2031-03-04"),
    ({"status": "active", "monitor_mode": "future", "added_at_date": None}, "selected", None, "2030-02-03"),
    # All covers everything, and a future row carries its own date.
    ({"status": "active", "monitor_mode": "selected", "future_from": "2031-01-02"}, "all", None, None),
    ({"status": "active", "monitor_mode": "all"}, "future", "2031-05-06", None),
    ({"status": "active", "monitor_mode": "future", "added_at_date": "2031-03-04"}, "future", "2031-05-06", None),
])
def test_a_selected_row_keeps_a_future_request_beside_it(monkeypatch, existing, mode, starts_on, expected):
    monkeypatch.setattr(monitor, "_TODAY", lambda: "2030-02-03")
    assert monitor.shared_future_from(existing, mode, starts_on) == expected
    assert monitor.shared_request(existing, mode, [1], starts_on)[3] == expected


def test_processing_leaves_a_selected_row_with_future_coverage_as_it_is(monkeypatch):
    row = {"status": "active", "monitor_mode": "selected", "seasons": "1,4", "added_at_date": "2029-01-01",
           "future_from": "2031-05-06"}
    assert monitor.shared_processed(row, "all", [2], None) == ("selected", [1, 4], None, "2031-05-06")
    monkeypatch.setattr(monitor.tmdb, "get_show_info", lambda _id: {"number_of_seasons": 5})
    written, synced = _add_series_with_row(monkeypatch, row)

    assert written == [("selected", [1, 4])]
    # Chosen seasons in full, with the row's own terms; every other season only from the date.
    assert synced == [
        (("tt0424242", 4242, "Synthetic Show", [1, 4]), {"monitor_mode": "selected", "since": "2029-01-01"}),
        (("tt0424242", 4242, "Synthetic Show", [2, 3, 5]), {"monitor_mode": "future", "since": "2031-05-06"}),
    ]


@pytest.mark.parametrize("show", [None, {"number_of_seasons": 2}])
def test_the_periodic_check_monitors_other_seasons_from_the_future_date(monkeypatch, show):
    series = {"id": 7, "imdb_id": "tt0424242", "title": "Synthetic Show", "tmdb_id": 4242, "seasons": "1,2",
              "monitor_mode": "selected", "added_at_date": "2029-01-01", "future_from": "2031-05-06"}
    monkeypatch.setattr(monitor.tmdb, "get_show_info", lambda _id: show and {"number_of_seasons": 4})
    updates, synced = [], []
    monkeypatch.setattr(monitor.db, "update_monitored_series", lambda *args, **kwargs: updates.append(kwargs), raising=False)
    monkeypatch.setattr(monitor, "_sync_wanted", lambda *args, **kwargs: synced.append((args[3], kwargs)))
    monitor._check_one_series(series)

    chosen = ([1, 2], {"monitor_mode": "selected", "since": "2029-01-01"})
    later = ([3, 4], {"monitor_mode": "future", "since": "2031-05-06"})
    assert synced == ([chosen, later] if show else [chosen])
    # The stored seasons stay the chosen ones.
    assert all("seasons" not in kwargs for kwargs in updates)


def test_code_that_does_not_read_the_future_date_sees_a_plain_selected_row(monkeypatch):
    """What a rollback to the earlier image does with such a row: the chosen seasons only.

    The earlier monitor reads mode, seasons and added_at_date, and nothing else. The row a
    future request shares with a selected one keeps mode selected, so that reader never
    discovers seasons and never fetches a back-catalog nobody chose."""
    stored = monitor.shared_request({"status": "active", "monitor_mode": "selected", "seasons": "2"},
                                    "future", [1, 2, 3, 4], "2031-05-06")
    assert stored == ("selected", [2], "2031-05-06", "2031-05-06")
    earlier_columns = {"id": 7, "imdb_id": "tt0424242", "title": "Synthetic Show", "tmdb_id": 4242,
                       "seasons": "2", "monitor_mode": stored[0], "added_at_date": "2029-01-01"}
    monkeypatch.setattr(monitor.tmdb, "get_show_info",
                        lambda _id: pytest.fail("a selected row must not look for other seasons"))
    updates, synced = [], []
    monkeypatch.setattr(monitor.db, "update_monitored_series", lambda *args, **kwargs: updates.append(kwargs), raising=False)
    monkeypatch.setattr(monitor, "_sync_wanted", lambda *args, **kwargs: synced.append((args[3], kwargs)))
    monitor._check_one_series(earlier_columns)

    assert synced == [([2], {"monitor_mode": "selected", "since": "2029-01-01"})]
    assert all("seasons" not in kwargs for kwargs in updates)


def test_wanted_search_promotes_aired_rows_before_reconciling(monkeypatch):
    monitor.db.reset_mock()
    monitor.db.promote_aired_episodes.return_value = 3
    monitor.db.reconcile_wanted_episodes.return_value = 0
    monitor.db.get_fresh_wanted_episodes.return_value = []
    monkeypatch.setattr(monitor, "_TODAY", lambda: "2026-09-30")

    monitor._search_wanted_episodes_locked(fresh_only=True)

    names = [call[0] for call in monitor.db.method_calls]
    assert names.index("promote_aired_episodes") < names.index("reconcile_wanted_episodes")
    monitor.db.promote_aired_episodes.assert_called_once_with("2026-09-30")


def test_sync_marks_episode_rows_removed_from_current_metadata(monkeypatch):
    monitor.db.reset_mock()
    monkeypatch.setattr(
        monitor.tmdb,
        "get_season_episodes",
        lambda *_args, **_kwargs: [
            {"episode_number": 1, "air_date": "2024-01-01"},
            {"episode_number": 2, "air_date": "2024-01-08"},
        ],
    )
    monkeypatch.setattr(monitor, "strm_exists_episode", lambda *_args, **_kwargs: False)
    monitor.db.mark_metadata_removed_episodes.return_value = 2

    monitor._sync_wanted("tt15599734", 291212, "Murder Drones", [1])

    monitor.db.mark_metadata_removed_episodes.assert_called_once_with(
        "tt15599734", 1, [1, 2]
    )
