"""12-hour alerted ledger, email, and webhook emission for scan alerts.

Records are keyed by finding ``canonical_id`` (typically ``asset:…`` or
``list:…``). One record per identity, not per venue line.

Every scan loads the ledger, drops records whose ``written_at`` is more
than 12 hours before now, then membership-checks printable alerts against
the surviving set. When there are new identities, they are appended to the
surviving set and the *full* map is written atomically *before* the local
print, email, and webhook POST. Existing timestamps are never refreshed when an
identity is seen again and skipped. Email or webhook failure does not roll back
those new rows: the 12-hour mute starts when we decide to emit.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

import yaml

from ..config import DEFAULT_TZ, AppConfig
from ..logutil import echo
from ..models import DepegFinding, ScanReport
from .alerts import format_scan_report, printable_alert_findings
from .email_notify import send_email

LEDGER_TTL = timedelta(hours=12)
LEDGER_HEADER = (
    "# 已发出的预警身份与写入时间。\n"
    "# 超过 12 小时的记录会在下次扫描时删除；跳过已有身份时不会刷新写入时间。\n"
)


def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def now_in_tz(tz_name: str | None) -> datetime:
    return datetime.now(_tz(tz_name))


def ensure_aware(dt: datetime, tz_name: str | None) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_tz(tz_name))
    return dt


def parse_written_at(value: Any, tz_name: str | None) -> datetime | None:
    if isinstance(value, datetime):
        return ensure_aware(value, tz_name)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return ensure_aware(dt, tz_name)
    return None


def ledger_path(cfg: AppConfig) -> Path:
    path = getattr(cfg, "alerted_ledger_path", None) or Path("data/alerted.yaml")
    return Path(path)


def load_ledger(path: Path, *, tz_name: str | None, log_errors: bool = True) -> dict[str, datetime]:
    """Load id -> written_at. Missing file is empty; malformed is empty + a short log."""
    if not path.is_file():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        if log_errors:
            echo(f"预警台账无法读取，将视为空并可能重复发出预警：{type(exc).__name__}")
        return {}
    if not raw_text.strip():
        return {}
    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError:
        if log_errors:
            echo("预警台账无法解析，将视为空并可能重复发出预警")
        return {}
    if data is None:
        return {}

    records: dict[str, datetime] = {}

    def _add(cid: str, written: Any) -> None:
        key = str(cid or "").strip()
        dt = parse_written_at(written, tz_name)
        if not key or dt is None:
            return
        # Duplicate ids in a file: keep the earlier timestamp so a mute is not extended.
        if key in records and records[key] <= dt:
            return
        records[key] = dt

    def _from_mapping(mapping: dict) -> bool:
        added = False
        for key, val in mapping.items():
            if key in {"entries", "records"}:
                continue
            written = val.get("written_at") if isinstance(val, dict) else val
            before = len(records)
            _add(str(key), written)
            if len(records) > before:
                added = True
        return added

    if isinstance(data, dict) and (data.get("entries") is not None or data.get("records") is not None):
        items = data.get("entries") if data.get("entries") is not None else data.get("records")
        if isinstance(items, dict):
            _from_mapping(items)
            return records
        if not isinstance(items, list):
            if log_errors:
                echo("预警台账无法解析，将视为空并可能重复发出预警")
            return {}
        for item in items:
            if not isinstance(item, dict):
                continue
            _add(item.get("id") or item.get("canonical_id") or "", item.get("written_at") or item.get("time"))
        return records

    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            _add(item.get("id") or item.get("canonical_id") or "", item.get("written_at") or item.get("time"))
        return records

    if isinstance(data, dict):
        if _from_mapping(data):
            return records
        if log_errors:
            echo("预警台账无法解析，将视为空并可能重复发出预警")
        return {}

    if log_errors:
        echo("预警台账无法解析，将视为空并可能重复发出预警")
    return {}


def prune_expired(records: Mapping[str, datetime], now: datetime) -> dict[str, datetime]:
    """Drop records whose written_at is more than 12 hours before now. Per-record only."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    kept: dict[str, datetime] = {}
    for cid, written in records.items():
        written_aw = written if written.tzinfo is not None else written.replace(tzinfo=now.tzinfo)
        if now - written_aw > LEDGER_TTL:
            continue
        kept[cid] = written_aw
    return kept


def dump_ledger_text(records: Mapping[str, datetime], *, tz_name: str | None) -> str:
    tz = _tz(tz_name)
    entries = []
    for cid in sorted(records):
        dt = ensure_aware(records[cid], tz_name).astimezone(tz)
        entries.append({"id": cid, "written_at": dt.isoformat()})
    body = yaml.safe_dump({"entries": entries}, allow_unicode=True, sort_keys=False)
    return LEDGER_HEADER + body


def write_ledger_atomic(path: Path, records: Mapping[str, datetime], *, tz_name: str | None) -> None:
    """Atomically replace the ledger with the full remaining set (temp + rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = dump_ledger_text(records, tz_name=tz_name)
    fd, tmp_name = tempfile.mkstemp(prefix=".alerted.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def persist_ledger(path: Path, records: Mapping[str, datetime], *, tz_name: str | None) -> bool:
    try:
        write_ledger_atomic(path, records, tz_name=tz_name)
        return True
    except OSError as exc:
        echo(f"预警台账写入失败：{type(exc).__name__}")
        return False


def split_kept_findings(
    findings: Iterable[DepegFinding],
    ledger_ids: set[str],
) -> tuple[list[DepegFinding], list[str]]:
    """Keep findings whose canonical_id is not already in the (pruned) ledger.

    Same identity appearing on multiple venue lines yields one new id.
    """
    kept: list[DepegFinding] = []
    new_ids: list[str] = []
    seen_new: set[str] = set()
    for finding in findings:
        cid = str(getattr(finding, "canonical_id", "") or "").strip()
        if not cid or cid in ledger_ids:
            continue
        kept.append(finding)
        if cid not in seen_new:
            seen_new.add(cid)
            new_ids.append(cid)
    return kept, new_ids


def read_webhook_secret(secret_file: Path | None) -> str | None:
    if secret_file is None or str(secret_file).strip() in {"", "."}:
        return None
    try:
        return Path(secret_file).read_text(encoding="utf-8").rstrip("\r\n")
    except OSError:
        return None


def post_webhook(
    *,
    url: str,
    secret: str,
    payload: dict[str, Any],
    timeout: float,
    https_proxy: str | None = None,
) -> tuple[bool, str]:
    """POST JSON. Returns (ok, status_or_reason) with no URL, secret, or proxy userinfo."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {secret}",
    }
    req = Request(url, data=body, headers=headers, method="POST")
    proxy = (https_proxy or "").strip()
    try:
        if proxy:
            opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
            ctx = opener.open(req, timeout=timeout)
        else:
            ctx = urlopen(req, timeout=timeout)
        with ctx as resp:
            status = int(getattr(resp, "status", None) or resp.getcode())
            if 200 <= status < 300:
                return True, str(status)
            return False, f"HTTP {status}"
    except HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        return False, f"HTTP {code}" if code else "HTTPError"
    except TimeoutError:
        return False, "timeout"
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return False, "timeout"
        name = type(reason).__name__ if isinstance(reason, BaseException) else "network"
        if "timeout" in name.lower():
            return False, "timeout"
        return False, name
    except OSError as exc:
        name = type(exc).__name__
        if "timeout" in name.lower():
            return False, "timeout"
        return False, name
    except Exception as exc:
        return False, type(exc).__name__


def _webhook_configured(cfg: AppConfig) -> bool:
    return bool(str(getattr(cfg, "webhook_url", "") or "").strip())


def _scanned_at_iso(report: ScanReport, tz_name: str) -> str:
    dt = report.scanned_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz(tz_name))
    else:
        dt = dt.astimezone(_tz(tz_name))
    return dt.isoformat()


def emit_scan_alerts(
    cfg: AppConfig,
    report: ScanReport,
    *,
    also_basis: bool = True,
    now: datetime | None = None,
) -> bool:
    """Prune, membership-check, write new ids, then print, email, and webhook.

    Returns True when a kept (new) alert was printed. Does not mutate ``report``.
    """
    tz_name = getattr(cfg, "timezone", None) or report.timezone or DEFAULT_TZ
    moment = ensure_aware(now, tz_name) if now is not None else now_in_tz(tz_name)
    path = ledger_path(cfg)

    existing = load_ledger(path, tz_name=tz_name)
    surviving = prune_expired(existing, moment)

    printable = printable_alert_findings(report, also_basis=also_basis)
    kept_findings, new_ids = split_kept_findings(printable, set(surviving))

    to_write = dict(surviving)
    for cid in new_ids:
        # Never refresh an existing unexpired timestamp.
        if cid not in to_write:
            to_write[cid] = moment
    persist_ledger(path, to_write, tz_name=tz_name)

    if not kept_findings:
        text = format_scan_report(report, also_basis=also_basis, findings=[])
        echo(text)
        return False

    text = format_scan_report(report, also_basis=also_basis, findings=kept_findings)
    echo(text)

    try:
        send_email("脱锚预警", text, cfg)
    except Exception as exc:
        echo(f"邮件发送失败：{type(exc).__name__}")

    if _webhook_configured(cfg):
        secret = read_webhook_secret(getattr(cfg, "webhook_secret_file", None))
        if not secret:
            echo("webhook 发送失败：无法读取密钥")
        else:
            payload = {
                "source": "depeg-arb",
                "scanned_at": _scanned_at_iso(report, tz_name),
                "timezone": tz_name,
                "alert_ids": list(new_ids),
                "text": text,
            }
            timeout = float(getattr(cfg, "webhook_timeout_seconds", None) or 15)
            try:
                ok, reason = post_webhook(
                    url=str(cfg.webhook_url).strip(),
                    secret=secret,
                    payload=payload,
                    timeout=timeout,
                    https_proxy=str(getattr(cfg, "webhook_https_proxy", "") or "").strip() or None,
                )
            except Exception as exc:
                ok, reason = False, type(exc).__name__
            if ok:
                echo("webhook 发送成功")
            else:
                echo(f"webhook 发送失败：{reason}")
    return True
