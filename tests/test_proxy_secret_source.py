"""auth: where the proxy sign-in secret comes from, and that an unusable one is loud.

An unreadable secret file refuses every proxy sign-in. Refusing silently looked the
same as a client that sent no identity, so a deployment whose file the app could
not read (root-only file, app running as another user) had a dead feature and no log.
"""
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import auth  # noqa: E402

SECRET = "s" * 40


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_SECRET", raising=False)
    monkeypatch.delenv("TRUSTED_PROXY_SECRET_FILE", raising=False)
    monkeypatch.setattr(auth, "_proxy_secret_complaint", [0.0])


def errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and r.name == "auth"]


def test_a_file_is_read_on_every_call_and_stripped(tmp_path, monkeypatch, caplog):
    path = tmp_path / "secret"
    path.write_text(SECRET + "\n")
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "e" * 40)   # the file wins
    assert auth._proxy_secret() == SECRET
    path.write_text("n" * 40)
    assert auth._proxy_secret() == "n" * 40 and not errors(caplog)


@pytest.mark.parametrize("make,why", [
    (lambda p: None, "FileNotFoundError"),
    (lambda p: p.mkdir(), "IsADirectoryError"),
    (lambda p: p.write_bytes(b"\xff" * 40), "UnicodeDecodeError"),
    (lambda p: p.write_text("short"), "shorter than 32"),
    (lambda p: p.write_text(""), "shorter than 32"),
])
def test_an_unusable_file_is_refused_and_logged_without_its_content(tmp_path, monkeypatch, caplog, make, why):
    path = tmp_path / "secret"
    make(path)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)   # never a fallback for a named file
    with caplog.at_level(logging.ERROR, logger="auth"):
        assert auth._proxy_secret() == ""
    (message,) = errors(caplog)
    assert why in message and "every proxy sign-in is refused" in message
    assert "short" not in message.replace("shorter", "") and SECRET not in message


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_file_the_app_user_cannot_read_is_logged(tmp_path, monkeypatch, caplog):
    path = tmp_path / "secret"
    path.write_text(SECRET)
    path.chmod(0)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    with caplog.at_level(logging.ERROR, logger="auth"):
        assert auth._proxy_secret() == ""
    assert "PermissionError" in errors(caplog)[0]


def test_no_secret_at_all_is_logged_and_the_log_is_throttled(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    with caplog.at_level(logging.ERROR, logger="auth"):
        for _ in range(50):
            assert auth._proxy_secret() == ""
        assert len(errors(caplog)) == 1 and "neither TRUSTED_PROXY_SECRET_FILE nor" in errors(caplog)[0]
        clock[0] += 61
        auth._proxy_secret()
    assert len(errors(caplog)) == 2


def test_the_environment_value_is_used_when_no_file_is_named(monkeypatch, caplog):
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "  " + SECRET + " ")
    assert auth._proxy_secret() == SECRET and not errors(caplog)
