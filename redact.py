"""Mask API keys and tokens in log output.

Used by log_buffer to scrub every log record (message and traceback) before it reaches the
in-memory buffer or stdout, and by call sites that log exceptions from HTTP clients, whose text
often contains the full request URL, with credentials in its query string or its path.
"""
import logging
import re

MASK = "***"

# name=value in a query string or form body. Names are matched as whole words.
_PARAM_RE = re.compile(
    r"(?i)\b(token|access_token|auth_token|apikey|api_key|api-key|key|secret|password|passwd)=([^&\s'\"<>]+)"
)
# The quoted form in Jellyfin's Authorization header: MediaBrowser Token="...". An error text can
# escape the quotes. The key itself never holds one, so everything up to the next quote goes.
_QUOTED_TOKEN_RE = re.compile(r"""(?i)\b(token)=\\?"[^"]*"?""")
# Authorization headers and bare bearer tokens.
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization)\s*[:=]\s*(?!bearer\b)[^\s,'\"]+")
# Services that take their credential as a path segment. requests puts the path into its error
# text with or without the host, so these match on the path alone.
_BOT_PATH_RE = re.compile(r"(?i)/bot\d+(?::|%3A)[\w-]+")
_WEBHOOK_PATH_RE = re.compile(r"(?i)(/webhooks/)\d+/[\w-]+")
# A Stremio addon's settings are everything between the host and its resource name.
_WORD_RE = re.compile(r"[^\s'\"<>]+")
_ADDON_RESOURCE_RE = re.compile(r"(?i)/stream/(?:movie|series)/|/manifest\.json\b")


def _mask_addon_path(match: re.Match) -> str:
    # One word can hold a list of addresses, and settings can hold commas and addresses. So each
    # part runs from the end of the resource name before it, not from a separator.
    word, masked, start = match.group(0), "", 0
    for resource in _ADDON_RESOURCE_RE.finditer(word):
        scheme = word.find("://", start, resource.start())
        path = word.find("/", scheme + 3 if scheme >= 0 else start, resource.start())
        masked += word[start:resource.start()] if path < 0 else f"{word[start:path]}/{MASK}"
        masked += resource.group(0)
        start = resource.end()
    return masked + word[start:]


def redact(text: str) -> str:
    """Return text with credential values replaced by ***."""
    if not text:
        return text
    text = _QUOTED_TOKEN_RE.sub(lambda m: f'{m.group(1)}="{MASK}"', text)
    text = _PARAM_RE.sub(lambda m: f"{m.group(1)}={MASK}", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {MASK}", text)
    text = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}: {MASK}", text)
    text = _BOT_PATH_RE.sub(f"/bot{MASK}", text)
    text = _WEBHOOK_PATH_RE.sub(lambda m: f"{m.group(1)}{MASK}", text)
    text = _WORD_RE.sub(_mask_addon_path, text)
    return text


def safe_exc(exc: BaseException) -> str:
    """Exception text that is safe to log (requests errors echo the URL with its token)."""
    return redact(str(exc))


_installed = False


def install_logging_redaction() -> None:
    """Scrub every LogRecord at creation, so all handlers (buffer, stdout, files) see clean text."""
    global _installed
    if _installed:
        return
    _installed = True
    old_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = old_factory(*args, **kwargs)
        try:
            message = record.getMessage()
            clean = redact(message)
            if clean != message:
                record.msg = clean
                record.args = ()
            if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
                record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        except Exception:
            pass
        return record

    logging.setLogRecordFactory(factory)
