"""Shared network helpers: bounded retries for short upstream outages.

Only transient failures are retried (timeouts, dropped connections, HTTP 408/429/5xx).
A wrong checksum, schema or address is never retried: those are real data problems.
"""
import functools
import http.client
import os
import socket
import time
import urllib.error

RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
ATTEMPTS = int(os.environ.get('SYNC_RETRY_ATTEMPTS', '4'))
BASE_DELAY = float(os.environ.get('SYNC_RETRY_DELAY', '3'))


def is_transient(exc):
    """True when trying again later could succeed."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRYABLE_HTTP
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason
    if isinstance(exc, (TimeoutError, ConnectionError, http.client.IncompleteRead,
                        http.client.RemoteDisconnected)):
        return True
    return isinstance(exc, socket.gaierror) and exc.errno == socket.EAI_AGAIN


def with_retry(func=None, *, attempts=None, base_delay=None):
    """Decorator: call `func` again after 3 s, 6 s, 12 s ... when it fails transiently."""
    if func is None:
        return functools.partial(with_retry, attempts=attempts, base_delay=base_delay)

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        tries = ATTEMPTS if attempts is None else attempts
        delay = BASE_DELAY if base_delay is None else base_delay
        for attempt in range(1, tries + 1):
            try:
                return func(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - re-raised unless transient
                if attempt == tries or not is_transient(exc):
                    raise
                wait = delay * 2 ** (attempt - 1)
                print(f'::notice::{func.__name__}: transient error ({exc!r}); retry {attempt}/{tries - 1} '
                      f'after {wait:.0f}s', flush=True)
                time.sleep(wait)
    return wrapper


def log(message, **_):
    """Print one whole line at once, so lines from worker threads never interleave."""
    import sys
    sys.stdout.write(f'{message}\n')
    sys.stdout.flush()
