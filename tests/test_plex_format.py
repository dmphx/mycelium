"""The notice that makes Plex read one corrected stub again (plex_format.py)."""
import fcntl
import threading
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

import config
import enrichment
import media_servers
import plex_format
import spore_metadata
import strm_generator

STUB = "/mnt/library/movies/Film (2024)/Film (2024).mkv"


@pytest.fixture
def plex(monkeypatch, tmp_path):
    fake = SimpleNamespace(stored="h264", files=[STUB], playing=[], prefs="never", sent=[], heals=True,
                           code=200, looked=0, node=0, busy=0, shows=1)

    def node(key):
        fake.node += 1
        media = "".join(f'<Media videoCodec="{fake.stored}"><Part file="{f}"/></Media>' for f in fake.files)
        return ET.fromstring(f'<Video ratingKey="{key}">{media}</Video>')

    def request(method, path, **_):
        if method == "PUT":
            fake.sent.append(path)
            if fake.heals and fake.code == 200:
                fake.stored = "hevc"
            fake.busy = fake.shows if fake.code == 200 else 0
            return SimpleNamespace(status_code=fake.code)
        if path == "/activities":
            rows = '<Activity type="media.analyze"/>' if fake.busy else '<Activity type="library.update"/>'
            fake.busy = max(0, fake.busy - 1)
            return SimpleNamespace(status_code=200, content=f"<MediaContainer>{rows}</MediaContainer>".encode())
        assert path == "/status/sessions"
        rows = "".join(f'<Video ratingKey="{k}"/>' for k in fake.playing)
        body = f'<MediaContainer size="{len(fake.playing)}">{rows}</MediaContainer>'.encode()
        return SimpleNamespace(status_code=200, content=body, raise_for_status=lambda: None)

    def resolve(batch):
        fake.looked += 1
        return {batch[0]["token"]: {"rating_key": "592"}}, {}

    monkeypatch.setattr(enrichment, "_candidate_node", node)
    monkeypatch.setattr(enrichment, "_plex_request", request)
    monkeypatch.setattr(enrichment, "_resolve_batch", resolve)
    monkeypatch.setattr(enrichment, "_read_preferences",
                        lambda: {name: fake.prefs for name in enrichment._ANALYSIS_SETTINGS})
    monkeypatch.setattr(enrichment, "_PROCESS_LOCK_PATH", str(tmp_path / "enrichment.lock"))
    monkeypatch.setattr(plex_format.db, "get_virtual_item", lambda token: {"token": token}, raising=False)
    monkeypatch.setattr(config, "PLEX_FORMAT_NOTICE_ENABLED", True)
    monkeypatch.setattr(config, "PLEX_FORMAT_NOTICE_PER_HOUR", 3)
    monkeypatch.setattr(media_servers, "PLEX_MOVIE_ROOT", "/mnt/library/movies")
    monkeypatch.setattr(media_servers, "PLEX_TV_ROOT", "/mnt/library/shows")
    # Its own clock, which only moves when plex_format sleeps: a slow machine changes nothing.
    fake.clock = time.monotonic()
    monkeypatch.setattr(plex_format, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: fake.clock,
        sleep=lambda seconds: setattr(fake, "clock", fake.clock + seconds)))
    # Its own queue thread: one left by an earlier test would wake up and empty this queue.
    monkeypatch.setattr(plex_format, "_wake", threading.Condition())
    monkeypatch.setattr(plex_format, "_worker", None)
    for store in (plex_format._waiting, plex_format._keys, plex_format._sent):
        store.clear()
    fake.lock = tmp_path / "enrichment.lock"
    yield fake
    for store in (plex_format._waiting, plex_format._keys, plex_format._sent):
        store.clear()


def test_one_call_for_exactly_that_title(plex):
    assert plex_format.refresh_one("t", "hevc") == "corrected"
    assert plex.sent == ["/library/metadata/592/analyze"]


def test_the_log_names_the_plex_id_and_never_the_token(plex, caplog):
    caplog.set_level("INFO")
    plex_format._waiting["secret-token"] = ("hevc", plex_format.time.monotonic() + 60)
    plex_format.pass_over_waiting()
    assert "Plex id 592: corrected" in caplog.text and "secret-token" not in caplog.text
    assert not plex_format._waiting and not plex_format._keys


def test_nothing_is_sent_when_plex_already_knows(plex):
    plex.stored = "hevc"
    assert plex_format.refresh_one("t", "hevc") == "already right"
    assert plex.sent == []


@pytest.mark.parametrize("files", [
    [STUB, "/spore-nfs-media/movies/Film (2024)/Film (2024).mkv"],
    ["/spore-nfs-media/movies/Film (2024)/Film (2024).mkv"],
    ["/mnt/library/movies/../real/Film.mkv"], ["/mnt/library/movies2/Film.mkv"], [],
])
def test_a_title_with_a_real_file_is_never_analyzed(plex, files):
    plex.files = files
    assert plex_format.refresh_one("t", "hevc") == "left alone"
    assert plex.sent == []


@pytest.mark.parametrize("prefs", ["asap", "scheduled", None])
def test_nothing_is_sent_while_plex_makes_markers(plex, prefs):
    plex.prefs = prefs
    assert plex_format.refresh_one("t", "hevc") == "all wait"
    assert plex.sent == [] and plex.looked == 0


def test_nothing_is_sent_while_the_marker_job_works(plex):
    with open(plex.lock, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert plex_format.refresh_one("t", "hevc") == "all wait"
    assert plex.sent == [] and plex_format.refresh_one("t", "hevc") == "corrected"


def test_the_title_being_played_waits_and_is_looked_up_once(plex):
    plex.playing = ["592"]
    plex_format._waiting["t"] = ("hevc", plex_format.time.monotonic() + 100)
    plex_format.pass_over_waiting()
    plex_format.pass_over_waiting()
    assert plex.sent == [] and "t" in plex_format._waiting and plex.looked == 1
    plex.playing = ["77"]
    plex_format.pass_over_waiting()
    assert len(plex.sent) == 1 and not plex_format._waiting and not plex_format._keys


@pytest.mark.parametrize("reason", ["played", "markers", "right"])
def test_a_title_that_only_waits_never_takes_the_marker_jobs_lock(plex, monkeypatch, reason):
    """The enrichment job skips a whole run when it meets the lock."""
    plex.playing = ["592"] if reason == "played" else []
    plex.prefs = "asap" if reason == "markers" else "never"
    plex.stored = "hevc" if reason == "right" else "h264"
    monkeypatch.setattr(plex_format.fcntl, "flock", lambda *_: pytest.fail("lock taken"))
    expected = {"played": "wait", "markers": "all wait", "right": "already right"}[reason]
    assert plex_format.refresh_one("t", "hevc") == expected
    assert plex.sent == [] and not plex.lock.exists()


@pytest.mark.parametrize("change, outcome", [
    ({"playing": ["592"]}, "wait"), ({"prefs": "asap"}, "all wait"), ({"stored": "hevc"}, "already right"),
    ({"files": ["/spore-nfs-media/movies/Film (2024)/Film (2024).mkv"]}, "left alone"),
])
def test_everything_is_looked_at_again_under_the_lock(plex, monkeypatch, change, outcome):
    real = fcntl.flock

    def flock(*args):
        real(*args)
        vars(plex).update(change)

    monkeypatch.setattr(plex_format.fcntl, "flock", flock)
    assert plex_format.refresh_one("t", "hevc") == outcome
    assert plex.sent == []


@pytest.mark.parametrize("probed, notices", [("hevc", 1), ("HEVC", 1), ("vc1", 0), (None, 0)])
def test_a_format_the_stub_table_does_not_know_is_not_announced(monkeypatch, tmp_path, probed, notices):
    """The stub then holds a guess, which Plex's answer could never match."""
    told = []
    monkeypatch.setattr(plex_format, "notice", lambda token, video_format: told.append(video_format))
    monkeypatch.setattr(media_servers, "request_reanalyze", lambda _path: None)
    monkeypatch.setattr(spore_metadata, "assert_current", lambda _token: None)
    strm = tmp_path / "Film (2024).strm"
    stub = tmp_path / "Film (2024).mkv"
    stub.write_bytes(strm_generator.make_stub_mkv("Film", "1080p", codec_id="V_MPEG4/ISO/AVC"))
    monkeypatch.setattr(strm_generator, "_spore_stub_dir", lambda _path: tmp_path)
    monkeypatch.setattr(strm_generator, "update_nfo_streamdetails", lambda *_: None)
    monkeypatch.setattr(strm_generator.db, "get_virtual_item",
                        lambda _token: {"strm_path": str(strm), "title": "Film", "quality": "2160p"}, raising=False)
    assert strm_generator.update_stub_from_probe("t", [], [], video_codec=probed) is True
    assert b"V_MPEGH/ISO/HEVC" in stub.read_bytes()     # corrected or guessed: the format did change
    assert len(told) == notices


def test_a_title_that_waits_too_long_is_dropped(plex):
    plex.playing = ["592"]
    plex_format._waiting["t"] = ("hevc", plex_format.time.monotonic() - 1)
    plex_format.pass_over_waiting()
    assert plex.sent == [] and not plex_format._waiting


def test_a_refused_call_is_not_repeated(plex):
    plex.code = 500
    plex_format._waiting["t"] = ("hevc", plex_format.time.monotonic() + 100)
    plex_format.pass_over_waiting()
    assert len(plex.sent) == 1 and not plex_format._waiting
    assert plex.lock.read_text().startswith("592 hevc ")        # after a 500 Plex may still do it


def test_a_refusal_leaves_nothing_open(plex):
    plex.code = 404
    with pytest.raises(RuntimeError, match="HTTP 404"):
        plex_format.refresh_one("t", "hevc")
    assert plex.lock.read_text() == ""


def test_nothing_is_sent_while_plex_analyzes_something_else(plex):
    plex.busy = 1
    assert plex_format.refresh_one("t", "hevc") == "all wait"
    assert plex.sent == [] and not plex.lock.exists()


def _marker_job(monkeypatch):
    """The enrichment job up to the point where it would take titles to put real files in."""
    taken = []
    monkeypatch.setattr(enrichment, "enabled", lambda: True)
    monkeypatch.setattr(enrichment, "_runtime_ready", True)
    monkeypatch.setattr(enrichment, "_prepare_safe_runtime", lambda: 0)
    monkeypatch.setattr(enrichment, "_set_analysis", lambda _mode: None)
    monkeypatch.setattr(enrichment, "_cleanup_dead_letter_staged_media", lambda: 0)
    monkeypatch.setattr(enrichment.playback_guard, "defer", lambda _name: False)
    monkeypatch.setattr(enrichment.db, "claim_enrichment_batch", lambda *_a, **_k: taken.append(1) or [], raising=False)
    return lambda: (enrichment.run_once()["status"], len(taken))


def test_a_late_call_keeps_the_marker_job_out_until_plex_has_done_it(plex, monkeypatch):
    """Plex took the call but shows nothing: it may only be waiting there."""
    run = _marker_job(monkeypatch)
    plex.heals, plex.shows = False, 0
    assert plex_format.refresh_one("t", "hevc") == "unclear"
    assert run() == ("deferred-format-call", 0) == run()            # an empty list proves nothing
    assert plex_format.refresh_one("other", "hevc") == "all wait" and len(plex.sent) == 1
    plex.busy = 1                                                   # now Plex does it
    assert run() == ("deferred-format-call", 0)
    plex.stored = "hevc"
    assert run() == ("idle", 1) and plex.lock.read_text() == ""


@pytest.mark.parametrize("stored, busy, prove", [("hevc", 1, True), ("hevc", 0, True), ("h264", 1, True),
                                                 ("h264", 0, False)])
def test_what_proves_that_a_call_is_finished(plex, stored, busy, prove):
    plex.heals, plex.shows = False, 0
    assert plex_format.refresh_one("t", "hevc") == "unclear"
    plex.stored, plex.busy = stored, busy
    with open(plex.lock, "a+") as lock:
        first = plex_format.settle(lock, 0)
        assert (first == "unclear") is (bool(busy) or not prove)
        last = plex_format.settle(lock, 0)
    assert (last == "unclear") is not prove


def test_the_call_is_written_down_before_it_is_sent(plex, monkeypatch):
    real, written = enrichment._plex_request, []

    def request(method, path, **kwargs):
        if method == "PUT":
            written.append(plex.lock.read_text())
        return real(method, path, **kwargs)

    monkeypatch.setattr(enrichment, "_plex_request", request)
    assert plex_format.refresh_one("t", "hevc") == "corrected"
    assert len(written) == 1 and written[0].startswith("592 hevc ") and written[0].endswith("\n")


def test_the_right_format_of_a_real_file_proves_nothing(plex):
    plex.heals, plex.shows = False, 0
    plex_format.refresh_one("t", "hevc")
    plex.stored, plex.files = "hevc", [STUB, "/spore-nfs-media/movies/Film (2024)/Film (2024).mkv"]
    with open(plex.lock, "a+") as lock:
        assert plex_format.settle(lock, 0) == "unclear"


def test_plex_that_cannot_be_read_proves_nothing(plex, monkeypatch):
    plex.heals, plex.shows = False, 0
    plex_format.refresh_one("t", "hevc")
    plex.stored = "hevc"
    monkeypatch.setattr(enrichment, "_analysis_activities", lambda: 1 / 0)
    with open(plex.lock, "a+") as lock:
        assert plex_format.settle(lock, 0) == "unclear"


def test_a_call_without_an_answer_stays_open(plex, monkeypatch):
    real = enrichment._plex_request

    def request(method, path, **kwargs):
        if method == "PUT":
            raise TimeoutError
        return real(method, path, **kwargs)

    monkeypatch.setattr(enrichment, "_plex_request", request)
    with pytest.raises(TimeoutError):
        plex_format.refresh_one("t", "hevc")
    assert _marker_job(monkeypatch)() == ("deferred-format-call", 0)


@pytest.mark.parametrize("hours, busy, status", [(23, 0, "deferred-format-call"), (25, 0, "idle"),
                                                 (25, 1, "deferred-format-call")])
def test_a_day_old_call_is_forgotten_but_not_during_an_analysis(plex, monkeypatch, hours, busy, status):
    plex.lock.write_text(f"592 hevc {int(time.time()) - hours * 3600}\n")
    plex.busy = busy
    assert _marker_job(monkeypatch)()[0] == status


def test_a_short_pause_of_an_analysis_is_not_its_end(plex, monkeypatch):
    plex.heals, plex.shows = False, 0
    plex_format.refresh_one("t", "hevc")
    shown = iter([[1], [], [1], [], [], []])
    monkeypatch.setattr(enrichment, "_analysis_activities", lambda: next(shown))
    with open(plex.lock, "a+") as lock:
        assert plex_format.settle(lock, 60) == "still wrong"
    assert len(list(shown)) == 1


def test_half_a_line_was_never_sent(plex, monkeypatch):
    plex.lock.write_text("592 he")
    assert _marker_job(monkeypatch)() == ("idle", 1) and plex.lock.read_text() == ""


def test_a_title_that_stays_wrong_is_not_asked_again(plex):
    plex.heals = False
    plex_format._waiting["t"] = ("hevc", plex_format.time.monotonic() + 100)
    plex_format.pass_over_waiting()
    plex_format.pass_over_waiting()
    assert len(plex.sent) == 1


def test_at_most_so_many_calls_an_hour(plex):
    plex.heals = False
    outcomes = [plex_format.refresh_one(str(n), "hevc") for n in range(5)]
    assert outcomes == ["still wrong"] * 3 + ["left alone"] * 2 and len(plex.sent) == 3
    plex_format._sent[0] -= 3601
    assert plex_format.refresh_one("x", "hevc") == "still wrong"


def test_an_unreadable_session_list_sends_nothing(plex, monkeypatch):
    real = enrichment._plex_request
    monkeypatch.setattr(enrichment, "_plex_request", lambda m, p, **k: (
        SimpleNamespace(status_code=200, content=b'<MediaContainer size="1"/>', raise_for_status=lambda: None)
        if p == "/status/sessions" else real(m, p, **k)))
    plex_format._waiting["t"] = ("hevc", plex_format.time.monotonic() + 100)
    plex_format.pass_over_waiting()
    assert plex.sent == []


def test_the_queue_works_through_its_own_thread(plex):
    assert plex_format.notice("t", "HEVC") is True
    end = time.monotonic() + 60
    while plex_format._waiting and time.monotonic() < end:
        time.sleep(0.01)
    # Done, not only sent: the thread must not go on working after this test.
    assert not plex_format._waiting and plex.sent == ["/library/metadata/592/analyze"]


def test_off_by_default_and_the_queue_has_a_limit(plex, monkeypatch):
    monkeypatch.setattr(plex_format.threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(plex_format, "MAX_WAITING", 2)
    assert [plex_format.notice(t, "hevc") for t in ("a", "b", "c", "a")] == [True, True, False, True]
    assert plex_format.notice("a", None) is False and plex_format.notice("", "hevc") is False
    monkeypatch.setattr(config, "PLEX_FORMAT_NOTICE_ENABLED", False)
    assert plex_format.notice("a", "hevc") is False


def test_playback_starting_at_last_check_prevents_call(plex, monkeypatch):
    original = plex_format._playing
    checks = []

    def playing():
        checks.append(1)
        if len(checks) == 3:
            plex.playing = ["592"]
        return original()

    monkeypatch.setattr(plex_format, "_playing", playing)
    assert plex_format.refresh_one("t", "hevc") == "wait"
    assert plex.sent == []


def test_playback_starting_during_call_is_unclear_and_not_retried(plex, monkeypatch, caplog):
    original = enrichment._plex_request

    def request(method, path, **kwargs):
        result = original(method, path, **kwargs)
        if method == "PUT":
            plex.playing = ["592"]
        return result

    monkeypatch.setattr(enrichment, "_plex_request", request)
    caplog.set_level("INFO")
    plex_format._waiting["t"] = ("hevc", plex_format.time.monotonic() + 100)
    plex_format.pass_over_waiting()
    assert len(plex.sent) == 1 and not plex_format._waiting
    assert "Plex id 592: unclear" in caplog.text
    plex_format.pass_over_waiting()
    assert len(plex.sent) == 1


@pytest.mark.parametrize("body", ["<Video/>", "<Video><Media videoCodec='hevc'/></Video>"])
def test_missing_parts_after_call_are_not_success(plex, monkeypatch, body):
    original = enrichment._candidate_node
    monkeypatch.setattr(enrichment, "_candidate_node", lambda key: (
        ET.fromstring(body) if plex.sent else original(key)))
    assert plex_format.refresh_one("t", "hevc") == "still wrong"
    assert len(plex.sent) == 1


def test_unreadable_session_list_after_call_is_unclear(plex, monkeypatch):
    original = plex_format._playing
    calls = []

    def playing():
        calls.append(1)
        if len(calls) == 4:
            raise RuntimeError("unreadable")
        return original()

    monkeypatch.setattr(plex_format, "_playing", playing)
    assert plex_format.refresh_one("t", "hevc") == "unclear"
    assert len(plex.sent) == 1


def test_playback_starting_before_success_confirmation_is_unclear(plex, monkeypatch):
    original = plex_format._playing
    calls = []

    def playing():
        calls.append(1)
        if len(calls) == 5:
            plex.playing = ["592"]
        return original()

    monkeypatch.setattr(plex_format, "_playing", playing)
    assert plex_format.refresh_one("t", "hevc") == "unclear"
    assert len(plex.sent) == 1


@pytest.mark.parametrize("session", ["<Video/>", "<Video ratingKey='' />",
                                      "<Video ratingKey='bad-id' />", "<Video ratingKey='１２' />"])
def test_unidentifiable_active_session_prevents_call(plex, monkeypatch, session):
    original = enrichment._plex_request
    body = f'<MediaContainer size="1">{session}</MediaContainer>'.encode()

    def request(method, path, **kwargs):
        if path == "/status/sessions":
            return SimpleNamespace(status_code=200, content=body, raise_for_status=lambda: None)
        return original(method, path, **kwargs)

    monkeypatch.setattr(enrichment, "_plex_request", request)
    with pytest.raises(RuntimeError, match="unidentifiable session"):
        plex_format.refresh_one("t", "hevc")
    assert not plex.sent


@pytest.mark.parametrize("session", ["<Video/>", "<Video ratingKey='' />",
                                      "<Video ratingKey='bad-id' />", "<Video ratingKey='１２' />"])
def test_unidentifiable_session_after_call_is_unclear(plex, monkeypatch, session):
    original = enrichment._plex_request
    body = f'<MediaContainer size="1">{session}</MediaContainer>'.encode()

    def request(method, path, **kwargs):
        if path == "/status/sessions" and plex.sent:
            return SimpleNamespace(status_code=200, content=body, raise_for_status=lambda: None)
        return original(method, path, **kwargs)

    monkeypatch.setattr(enrichment, "_plex_request", request)
    assert plex_format.refresh_one("t", "hevc") == "unclear"
    assert len(plex.sent) == 1


@pytest.mark.parametrize("code, shows, note", [(200, 1, ""), (200, 0, "592 hevc "), (404, 0, "")])
def test_playback_during_the_call_decides_the_outcome_not_the_note(plex, monkeypatch, code, shows, note):
    """The note for the enrichment job closes only when Plex is done or refused."""
    plex.code, plex.shows, plex.heals = code, shows, False
    original = enrichment._plex_request

    def request(method, path, **kwargs):
        result = original(method, path, **kwargs)
        if method == "PUT":
            plex.playing = ["592"]
        return result

    monkeypatch.setattr(enrichment, "_plex_request", request)
    if code == 404:
        with pytest.raises(RuntimeError, match="HTTP 404"):
            plex_format.refresh_one("t", "hevc")
    else:
        assert plex_format.refresh_one("t", "hevc") == "unclear"
    left = plex.lock.read_text()
    assert left.startswith(note) if note else left == ""


def test_playback_starting_at_last_check_leaves_no_note(plex, monkeypatch):
    checks = iter([set(), set(), {"592"}])
    monkeypatch.setattr(plex_format, "_playing", lambda: next(checks))
    assert plex_format.refresh_one("t", "hevc") == "wait"
    assert plex.sent == [] and plex.lock.read_text() == ""
