import threading
import time

import pytest

import spore_readthrough as cache


class _CdnError(Exception):
    """What mp4_faststart.fetch_range raises, as far as the cache looks at it."""

    def __init__(self, status, own_time_limit):
        self.status = status
        self.own_time_limit = own_time_limit


def _until(ready):
    limit = time.monotonic() + 5
    while not ready():
        assert time.monotonic() < limit, "the expected state never came"
        time.sleep(0.005)


def _reset(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_root", tmp_path)
    monkeypatch.setattr(cache, "_enabled", True)
    monkeypatch.setattr(cache, "BLOCK_SIZE", 16)
    monkeypatch.setattr(cache, "BUDGET", 1024)
    with cache._state_lock:
        cache._flights.clear()
        cache._title_locks.clear()
    cache.init(tmp_path)


def test_second_reader_reuses_completed_block(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    calls = []

    def fetch(start, end):
        calls.append((start, end))
        return bytes(range(start, end + 1))

    first = cache.read_range("title-a", 3, 10, 32, fetch)
    second = cache.read_range("title-a", 4, 9, 32, fetch)

    assert first == bytes(range(3, 11))
    assert second == bytes(range(4, 10))
    assert calls == [(0, 15)]


def test_concurrent_same_block_has_one_upstream_fetch(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    results = []

    def fetch(start, end):
        calls.append((start, end))
        entered.set()
        assert release.wait(2)
        return b"X" * (end - start + 1)

    def reader():
        results.append(cache.read_range("title-b", 2, 7, 32, fetch))

    one = threading.Thread(target=reader)
    two = threading.Thread(target=reader)
    one.start()
    assert entered.wait(1)
    two.start()
    time.sleep(0.05)
    release.set()
    one.join(2)
    two.join(2)

    assert results == [b"X" * 6, b"X" * 6]
    assert calls == [(0, 15)]


def test_different_blocks_for_one_title_are_serialized(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    state_lock = threading.Lock()
    active = 0
    peak = 0

    def fetch(start, end):
        nonlocal active, peak
        with state_lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return b"Y" * (end - start + 1)

    threads = [
        threading.Thread(target=cache.read_range,
                         args=("title-c", start, start + 3, 48, fetch))
        for start in (0, 16, 32)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)

    assert peak == 1


def test_wait_capacity_returns_retryable_error_instead_of_starving_threads(
        tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    monkeypatch.setattr(cache, "_request_slots", threading.BoundedSemaphore(1))
    entered = threading.Event()
    release = threading.Event()
    errors = []

    def fetch(start, end):
        entered.set()
        assert release.wait(2)
        return b"Z" * (end - start + 1)

    leader = threading.Thread(
        target=cache.read_range,
        args=("title-d", 0, 3, 32, fetch),
    )
    leader.start()
    assert entered.wait(1)
    try:
        cache.read_range("title-d", 0, 3, 32, fetch)
    except Exception as exc:
        errors.append(exc)
    release.set()
    leader.join(2)

    assert len(errors) == 1
    assert isinstance(errors[0], cache.CacheWaitError)
    assert errors[0].status == 503


@pytest.mark.parametrize("second", [(0, 3), (20, 23)])
def test_reader_with_a_time_limit_does_not_wait_out_a_slow_fetch(tmp_path, monkeypatch, second):
    # The same block (shared fetch) and another block (the title's turn).
    _reset(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def slow(start, end):
        entered.set()
        assert release.wait(5)
        return b"X" * (end - start + 1)

    patient = threading.Thread(target=cache.read_range, args=("title-e", 0, 3, 32, slow))
    patient.start()
    try:
        assert entered.wait(1)
        before = time.monotonic()
        with pytest.raises(cache.CacheWaitError) as busy:
            cache.read_range("title-e", *second, 32, slow, give_up_at=before + 0.1)
        assert time.monotonic() - before < 2
        assert busy.value.status == 503 and busy.value.retry_after > 0
    finally:
        release.set()
        patient.join(5)
    # Nothing stays locked behind the reader that gave up.
    assert cache.read_range("title-e", *second, 32, slow, give_up_at=time.monotonic() + 1) == b"X" * 4
    assert cache.status()["inflight"] == 0


@pytest.mark.parametrize("stops_at", ["rate limit", "title turn"])
def test_patient_reader_takes_over_when_an_impatient_leader_gives_up(tmp_path, monkeypatch, stops_at):
    # A running stream must not end because a second viewer had no more time.
    _reset(tmp_path, monkeypatch)
    monkeypatch.setattr(cache, "_request_slots", threading.BoundedSemaphore(2))
    leading, give_up = threading.Event(), threading.Event()
    outcome, patient_calls = {}, []
    block = (cache._safe_key("title-f"), 0)

    def limited(start, end):
        leading.set()
        assert give_up.wait(5)
        raise _CdnError(429, own_time_limit=True)

    def patient(start, end):
        patient_calls.append((start, end))
        return b"P" * (end - start + 1)

    def read(name, fetch, limit):
        try:
            outcome[name] = cache.read_range("title-f", 0, 3, 32, fetch, give_up_at=limit)
        except Exception as exc:
            outcome[name] = exc

    gate = cache._title_lock(block[0])
    if stops_at == "title turn":
        gate.acquire()  # Another block of this title is being fetched.
    limit = time.monotonic() + (0.5 if stops_at == "title turn" else 60)
    first = threading.Thread(target=read, args=("impatient", limited, limit))
    second = threading.Thread(target=read, args=("patient", patient, None))
    first.start()
    try:
        if stops_at == "rate limit":
            assert leading.wait(2)
        else:
            _until(lambda: block in cache._flights)
        flight = cache._flights[block]
        second.start()
        _until(lambda: flight.done._cond._waiters)
        # Both places are taken, and the patient reader keeps its own.
        with pytest.raises(cache.CacheWaitError):
            cache.read_range("title-f", 16, 19, 32, patient)
        give_up.set()
        first.join(5)
        if stops_at == "title turn":
            assert second.is_alive()  # It waits for its turn, without a limit.
    finally:
        give_up.set()
        if stops_at == "title turn":
            gate.release()
        second.join(5)
    assert outcome["impatient"].status == (429 if stops_at == "rate limit" else 503)
    assert outcome["patient"] == b"PPPP"
    assert patient_calls == [(0, 15)]
    assert cache.status()["inflight"] == 0


@pytest.mark.parametrize("own_limit, follower_limit", [
    (False, None),   # A real CDN error is the answer for everybody.
    (True, -30.0),   # The follower has even less time than the leader had.
])
def test_leader_error_is_shared_when_taking_over_cannot_help(tmp_path, monkeypatch, own_limit, follower_limit):
    _reset(tmp_path, monkeypatch)
    leading, fail = threading.Event(), threading.Event()
    calls, outcome = [], []
    block = (cache._safe_key("title-g"), 0)
    limit = time.monotonic() + 60

    def broken(start, end):
        calls.append(start)
        leading.set()
        assert fail.wait(5)
        raise _CdnError(429 if own_limit else 502, own_time_limit=own_limit)

    def read(give_up_at):
        try:
            cache.read_range("title-g", 0, 3, 32, broken, give_up_at=give_up_at)
        except Exception as exc:
            outcome.append(exc)

    first = threading.Thread(target=read, args=(limit,))
    second = threading.Thread(target=read, args=(follower_limit and limit + follower_limit,))
    first.start()
    assert leading.wait(2)
    flight = cache._flights[block]
    second.start()
    try:
        _until(lambda: flight.done._cond._waiters)
    finally:
        fail.set()
        first.join(5)
        second.join(5)
    assert len(outcome) == 2 and outcome[0] is outcome[1]
    assert calls == [0]
