"""Bounded retries with backoff for official HTTP calls. Never logs secrets."""

from __future__ import annotations

import time
from typing import Any, Callable, Iterable, Optional, TypeVar

from .http_util import GeoRestrictedError, HttpError
from .logutil import echo, redact, scan_logs_quiet

T = TypeVar("T")

# Retry these HTTP statuses; 451/403 geo blocks are not flaky and are not retried
# unless the caller opts in (they usually need a proxy or official relay instead).
RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}


def should_retry_error(exc: BaseException, *, retry_geo: bool = False) -> bool:
    if isinstance(exc, GeoRestrictedError) and not retry_geo:
        return False
    status = getattr(exc, "status", None)
    if status in RETRY_STATUSES:
        return True
    if isinstance(exc, HttpError) and status is None:
        return True  # transport / invalid JSON after a connection attempt
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    name = type(exc).__name__
    if "Timeout" in name or "Connection" in name:
        return True
    return False


def retry_call(
    fn: Callable[[], T],
    *,
    attempts: int = 8,
    backoff: float = 1.5,
    initial_sleep: float = 1.0,
    max_sleep: float = 30.0,
    label: str = "request",
    retry_geo: bool = False,
    retry_if: Optional[Callable[[BaseException], bool]] = None,
) -> T:
    """Run fn until it succeeds or attempts are exhausted.

    Logs every retry. `attempts` is the total try count (minimum 1).
    """
    tries = max(1, int(attempts))
    last: Optional[BaseException] = None
    sleep_s = max(0.0, float(initial_sleep))
    for i in range(1, tries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last = exc
            ok = retry_if(exc) if retry_if is not None else should_retry_error(exc, retry_geo=retry_geo)
            if not ok or i >= tries:
                raise
            status = getattr(exc, "status", None)
            if not scan_logs_quiet():
                echo(
                    redact(
                        f"retry {i}/{tries - 1} after failure for {label}"
                        f" status={status} error={type(exc).__name__}: {exc}; sleeping {sleep_s:.1f}s"
                    ),
                    flush=True,
                )
            time.sleep(sleep_s)
            sleep_s = min(max_sleep, sleep_s * backoff)
    assert last is not None
    raise last
