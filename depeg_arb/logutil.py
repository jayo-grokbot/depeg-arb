"""Rotating file logs with Asia/Hong_Kong timestamps. Never log secrets."""

from __future__ import annotations

import contextvars
import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from contextlib import contextmanager
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Hong_Kong"
DEFAULT_LOG_PATH = Path(__file__).resolve().parents[1] / "logs" / "depeg_arb.log"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5
LOGGER_NAME = "depeg_arb"

# When True, routine retry chatter is suppressed (scan loop). Errors still
# use echo() directly and are not gated by this flag.
_scan_quiet_logs: contextvars.ContextVar[bool] = contextvars.ContextVar("scan_quiet_logs", default=False)


def scan_logs_quiet() -> bool:
    return bool(_scan_quiet_logs.get())


@contextmanager
def quiet_scan_logs() -> Iterator[None]:
    token = _scan_quiet_logs.set(True)
    try:
        yield
    finally:
        _scan_quiet_logs.reset(token)


# Env vars whose values must never appear in a log line.
_SECRET_ENV_KEYS = (
    "COINGECKO_DEMO_API_KEY",
    "COINGECKO_PRO_API_KEY",
    "COINGECKO_API_KEY",
    "CMC_PRO_API_KEY",
    "COINMARKETCAP_API_KEY",
    "CMC_API_KEY",
    "COINPAPRIKA_API_KEY",
    "DEPEG_RELAY_TOKEN",
    "RELAY_TOKEN",
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "OKX_API_KEY",
    "OKX_API_SECRET",
    "OKX_PASSPHRASE",
    "GATE_API_KEY",
    "BYBIT_API_KEY",
    "BITGET_API_KEY",
    "KRAKEN_API_KEY",
)

# user:pass@ in URLs, and common query/header tokens.
_URL_CREDS = re.compile(r"(://[^/\s]+?:)[^@/\s]+(@)", re.IGNORECASE)
_KEY_ASSIGN = re.compile(
    r"(?i)((?:api[_-]?key|api[_-]?secret|passphrase|relay[_-]?token|password|secret|token)\s*[=:]\s*)([^\s,;]+)"
)

_configured = False
_log_path: Optional[Path] = None


class HongKongFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:
        from datetime import datetime

        dt = datetime.fromtimestamp(record.created, ZoneInfo(DEFAULT_TZ))
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S %z") + " Asia/Hong_Kong"


def redact(text: str) -> str:
    """Strip secret values and URL credentials. Safe to run on any log line."""
    if not text:
        return text
    out = str(text)
    for key in _SECRET_ENV_KEYS:
        val = os.environ.get(key)
        if val and len(val) >= 4 and val in out:
            out = out.replace(val, "***")
    # Also scan process env for obvious *TOKEN/*SECRET/*API_KEY (values only, never names).
    for key, val in os.environ.items():
        uk = key.upper()
        if not val or len(val) < 6:
            continue
        if any(s in uk for s in ("TOKEN", "SECRET", "API_KEY", "PASSPHRASE", "PASSWORD")):
            if val in out:
                out = out.replace(val, "***")
    out = _URL_CREDS.sub(r"\1***\2", out)
    out = _KEY_ASSIGN.sub(r"\1***", out)
    return out


def log_path() -> Path:
    return _log_path or DEFAULT_LOG_PATH


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def setup_logging(
    path: str | Path | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    force: bool = False,
) -> Path:
    """Configure a rotating file handler. Idempotent unless force=True."""
    global _configured, _log_path
    dest = Path(path) if path else DEFAULT_LOG_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _configured and not force and _log_path == dest:
        return dest

    logger = get_logger()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    # Drop previous file handlers we attached (so tests can re-point the path).
    for h in list(logger.handlers):
        if isinstance(h, RotatingFileHandler):
            logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    handler = RotatingFileHandler(
        dest,
        maxBytes=max(1024, int(max_bytes)),
        backupCount=max(1, int(backup_count)),
        encoding="utf-8",
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(HongKongFormatter("%(asctime)s %(levelname)s %(message)s"))
    # Redact at emit time.
    old_emit = handler.emit

    def safe_emit(record: logging.LogRecord) -> None:
        try:
            record.msg = redact(str(record.msg))
            if record.args:
                record.args = tuple(redact(str(a)) if isinstance(a, str) else a for a in record.args)
        except Exception:
            pass
        old_emit(record)

    handler.emit = safe_emit  # type: ignore[method-assign]
    logger.addHandler(handler)
    _configured = True
    _log_path = dest
    return dest


def setup_from_config(cfg) -> Path:
    raw = getattr(cfg, "raw", None) or {}
    section = raw.get("logging") if isinstance(raw, dict) else {}
    section = section or {}
    path = section.get("path") or getattr(cfg, "log_path", None) or DEFAULT_LOG_PATH
    path = Path(path)
    if not path.is_absolute():
        # Resolve relative to the project root, not the cwd.
        path = Path(__file__).resolve().parents[1] / path
    max_bytes = int(section.get("max_bytes") or getattr(cfg, "log_max_bytes", DEFAULT_MAX_BYTES) or DEFAULT_MAX_BYTES)
    backups = int(section.get("backup_count") or getattr(cfg, "log_backup_count", DEFAULT_BACKUP_COUNT) or DEFAULT_BACKUP_COUNT)
    return setup_logging(path, max_bytes=max_bytes, backup_count=backups, force=True)


def echo(message: str, *, level: int = logging.INFO, flush: bool = True, **_ignored) -> None:
    """Keep CLI stdout, and persist the (redacted) line to the rotating log.

    Accepts flush=... so call sites can match print(..., flush=True).
    """
    print(message, flush=True)
    if not _configured:
        setup_logging()
    get_logger().log(level, message)


def log_event(message: str, *, level: int = logging.INFO) -> None:
    if not _configured:
        setup_logging()
    get_logger().log(level, message)
