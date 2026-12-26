"""
Unit tests for the stco/co64 offset rewriting in mp4_faststart.py.

Covers the dual-mdat bug fix: for CDN files laid out as
[ftyp][mdat1][moov][mdat2], only chunk offsets pointing into mdat1 (before
moov) may be shifted by +moov_size. Offsets pointing into mdat2 (after moov)
must stay untouched, and a 32-bit stco offset that would overflow must raise
instead of silently wrapping/corrupting the file.
"""
import os
import struct
import sys

import pytest

os.environ.setdefault("TORBOX_API_KEY", "test")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# test_strm_generator.py replaces sys.modules["mp4_faststart"] with a MagicMock
# at collection time and only restores it once its own tests run. Grab a real
# import for our own use, then put back whatever was there so we don't
# accidentally bind that file's torbox_mod-style references to the real
# module for the rest of the session, regardless of file collection order.
_prior_mp4_faststart = sys.modules.get("mp4_faststart")
sys.modules.pop("mp4_faststart", None)
import mp4_faststart as fs  # noqa: E402
if _prior_mp4_faststart is not None:
    sys.modules["mp4_faststart"] = _prior_mp4_faststart
else:
    sys.modules.pop("mp4_faststart", None)


def _box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def _stco(offsets: list[int]) -> bytes:
    payload = struct.pack(">II", 0, len(offsets))  # version/flags, entry_count
    for off in offsets:
        payload += struct.pack(">I", off)
    return _box(b"stco", payload)


def _co64(offsets: list[int]) -> bytes:
    payload = struct.pack(">II", 0, len(offsets))
    for off in offsets:
        payload += struct.pack(">Q", off)
    return _box(b"co64", payload)


def _wrap_to_moov(inner: bytes) -> bytes:
    stbl = _box(b"stbl", inner)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", minf)
    trak = _box(b"trak", mdia)
    return _box(b"moov", trak)


def _read_stco_offsets(moov: bytes) -> list[int]:
    i = moov.find(b"stco")
    n = struct.unpack_from(">I", moov, i + 8)[0]
    return [struct.unpack_from(">I", moov, i + 12 + k * 4)[0] for k in range(n)]


def _read_co64_offsets(moov: bytes) -> list[int]:
    i = moov.find(b"co64")
    n = struct.unpack_from(">I", moov, i + 8)[0]
    return [struct.unpack_from(">Q", moov, i + 12 + k * 8)[0] for k in range(n)]


def test_stco_offsets_before_moov_are_shifted():
    moov_offset = 1000
    moov_size = 500
    moov = bytearray(_wrap_to_moov(_stco([100, 900])))  # both point into mdat1
    fs._rewrite_offsets(moov, moov_size, moov_offset)
    assert _read_stco_offsets(bytes(moov)) == [100 + moov_size, 900 + moov_size]


def test_stco_offsets_after_moov_are_untouched():
    moov_offset = 1000
    moov_size = 500
    mdat2_offset = moov_offset + moov_size + 42  # points into mdat2
    moov = bytearray(_wrap_to_moov(_stco([100, mdat2_offset])))
    fs._rewrite_offsets(moov, moov_size, moov_offset)
    offsets = _read_stco_offsets(bytes(moov))
    assert offsets[0] == 100 + moov_size          # mdat1: shifted
    assert offsets[1] == mdat2_offset             # mdat2: unchanged


def test_co64_offsets_split_correctly():
    moov_offset = 5_000_000_000
    moov_size = 1000
    moov = bytearray(_wrap_to_moov(_co64([10, moov_offset + moov_size + 10])))
    fs._rewrite_offsets(moov, moov_size, moov_offset)
    offsets = _read_co64_offsets(bytes(moov))
    assert offsets[0] == 10 + moov_size
    assert offsets[1] == moov_offset + moov_size + 10  # mdat2: unchanged


def test_stco_overflow_raises_instead_of_wrapping():
    moov_offset = 1000
    delta = 0xFFFFFFF0  # pushes the offset just past the 32-bit boundary
    moov = bytearray(_wrap_to_moov(_stco([100])))
    with pytest.raises(ValueError):
        fs._rewrite_offsets(moov, delta, moov_offset)


class _CdnReply:
    def __init__(self, status, body=b"", after=None):
        self.status_code = status
        self.headers = {"X-Ratelimit-After": after} if after else {}
        self._body = body

    def iter_content(self, size):
        yield self._body

    def close(self):
        pass


@pytest.fixture()
def busy_cdn(monkeypatch):
    """A CDN that answers from a list, and a clock that only sleeping moves."""
    state = {"now": 1000.0, "replies": [], "requests": 0, "sleeps": []}

    def get(url, **kwargs):
        state["requests"] += 1
        return state["replies"].pop(0) if state["replies"] else _CdnReply(429, after="9.5")

    def sleep(seconds):
        state["sleeps"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(fs.req_lib, "get", get)
    monkeypatch.setattr(fs.time, "sleep", sleep)
    monkeypatch.setattr(fs.time, "monotonic", lambda: state["now"])
    return state


def test_429_wait_ends_before_the_time_limit(busy_cdn, caplog):
    with caplog.at_level("INFO", logger=fs.__name__), pytest.raises(fs.SporeFetchError) as busy:
        fs.fetch_range("https://cdn.test/secret", 0, 9, rate_waits_max=40, give_up_at=1025.0)
    assert busy.value.status == 429 and busy.value.retry_after == 10
    assert busy.value.own_time_limit  # A reader with more time may go on.
    assert busy_cdn["sleeps"] == [10.0, 10.0]
    assert busy_cdn["requests"] == 3
    waits = [r.getMessage() for r in caplog.records if "rate-limited" in r.getMessage()]
    assert len(waits) == 2
    assert "secret" not in caplog.text


def test_429_without_a_limit_keeps_waiting(busy_cdn):
    busy_cdn["replies"] = [_CdnReply(429, after="9.5")] * 30 + [_CdnReply(206, b"0123456789")]
    assert fs.fetch_range("https://cdn.test/x", 0, 9, rate_waits_max=40) == b"0123456789"
    assert busy_cdn["sleeps"] == [10.0] * 30


def test_429_after_the_last_wait_sends_no_further_request(busy_cdn):
    with pytest.raises(fs.SporeFetchError) as busy:
        fs.fetch_range("https://cdn.test/x", 0, 9, rate_waits_max=3)
    assert not busy.value.own_time_limit
    assert busy_cdn["requests"] == 4
    assert len(busy_cdn["sleeps"]) == 3
