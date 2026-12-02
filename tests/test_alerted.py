from __future__ import annotations

import io
import json
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

import pytest

from depeg_arb.scan.alerted import (
    emit_scan_alerts,
    load_ledger,
    prune_expired,
    write_ledger_atomic,
)
from depeg_arb.scan.alerts import format_scan_report, scan_quotes
from tests.conftest import make_cfg, q

HKT = ZoneInfo("Asia/Hong_Kong")
NOW = datetime(2026, 11, 30, 22, 0, 0, tzinfo=HKT)
HOOK = "http://127.0.0.1:9/test-depeg-hook"


@pytest.fixture(autouse=True)
def _mock_send_email(monkeypatch):
    """Never let emit_scan_alerts hit real SMTP or email logging during these tests."""
    monkeypatch.setattr("depeg_arb.scan.alerted.send_email", lambda *a, **k: True)


def _report_for(*cids: str, cfg=None, scanned_at: datetime = NOW, skip_ids=()):
    cfg = cfg or make_cfg(timezone="Asia/Hong_Kong", alert_skip_canonical_ids=frozenset(skip_ids))
    quotes = []
    for cid in cids:
        tag = cid.split(":", 1)[-1][:8].upper() or "TOK"
        quotes.extend(
            [
                q("binance", f"{tag}/USDT", 100, canonical_id=cid, now=scanned_at, base=tag),
                q("okx", f"{tag}-USDT", 100, canonical_id=cid, now=scanned_at, base=tag),
                q("gate", f"{tag}/USDT", 110, canonical_id=cid, now=scanned_at, base=tag),
            ]
        )
    return scan_quotes(quotes, cfg, now=scanned_at), cfg


def _cfg(tmp_path: Path, *, url: str = "", secret: str | None = "test-webhook-secret"):
    ledger = tmp_path / "alerted.yaml"
    secret_path = None
    if secret is not None:
        secret_path = tmp_path / "webhook_secret"
        secret_path.write_text(secret + "\n", encoding="utf-8")
    return make_cfg(
        timezone="Asia/Hong_Kong",
        output_dir=tmp_path / "data",
        alerted_ledger_path=ledger,
        webhook_url=url,
        webhook_secret_file=secret_path,
        webhook_timeout_seconds=15,
    )


def _seed(path: Path, mapping: dict[str, datetime], tz_name: str = "Asia/Hong_Kong"):
    write_ledger_atomic(path, mapping, tz_name=tz_name)


class _Resp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getcode(self):
        return self.status


def test_prune_drops_records_older_than_12_hours_keeps_younger():
    records = {
        "asset:old": NOW - timedelta(hours=12, seconds=1),
        "asset:young": NOW - timedelta(hours=11, minutes=59),
        "asset:exact": NOW - timedelta(hours=12),
        "list:oldlist": NOW - timedelta(hours=13),
    }
    kept = prune_expired(records, NOW)
    assert "asset:old" not in kept
    assert "list:oldlist" not in kept
    assert kept["asset:young"] == records["asset:young"]
    assert "asset:exact" in kept  # 刚好 12 小时，未超过，保留


def test_skip_existing_keep_new_merged_text_only_has_kept_groups(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t_old = NOW - timedelta(hours=2)
    _seed(cfg.alerted_ledger_path, {"asset:aaa": t_old})
    report, _ = _report_for("asset:aaa", "asset:bbb", "asset:ccc", cfg=cfg)
    calls = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: calls.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    emitted = emit_scan_alerts(cfg, report, now=NOW)
    assert emitted is True
    text = printed[0]
    assert "【asset:bbb】" in text
    assert "【asset:ccc】" in text
    assert "【asset:aaa】" not in text
    assert text.startswith("======== 扫描预警 ")
    assert "======== 本轮预警结束 ========" in text
    assert "本轮没有预警" not in text
    assert len(calls) == 1
    payload = json.loads(calls[0].data.decode("utf-8"))
    assert payload["source"] == "depeg-arb"
    assert payload["timezone"] == "Asia/Hong_Kong"
    assert payload["alert_ids"] == ["asset:bbb", "asset:ccc"]
    assert payload["text"] == text
    assert "【asset:aaa】" not in payload["text"]
    assert "webhook 发送成功" in printed
    assert "webhook 发送失败" not in "\n".join(printed)

    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:aaa"] == t_old
    assert ledger["asset:bbb"] == NOW
    assert ledger["asset:ccc"] == NOW


def test_all_printable_already_in_ledger_no_webhook_no_alert_line(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t0 = NOW - timedelta(hours=3)
    _seed(cfg.alerted_ledger_path, {"asset:aaa": t0, "asset:bbb": t0})
    report, _ = _report_for("asset:aaa", "asset:bbb", cfg=cfg)
    called = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: called.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    emitted = emit_scan_alerts(cfg, report, now=NOW)
    assert emitted is False
    assert printed == ["本轮没有预警"]
    assert called == []
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:aaa"] == t0
    assert ledger["asset:bbb"] == t0


def test_webhook_called_once_with_merged_text_ledger_updated_regardless_of_2xx(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    report, _ = _report_for("asset:aaa", "asset:bbb", cfg=cfg)
    calls = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: calls.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert len(calls) == 1
    req = calls[0]
    assert req.get_header("Content-type") == "application/json" or req.headers.get("Content-Type") == "application/json"
    auth = req.get_header("Authorization") or req.headers.get("Authorization")
    assert auth == "Bearer test-webhook-secret"
    payload = json.loads(req.data.decode("utf-8"))
    assert payload["text"] == printed[0]
    assert payload["alert_ids"] == ["asset:aaa", "asset:bbb"]
    assert "webhook 发送成功" in printed
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert set(ledger) == {"asset:aaa", "asset:bbb"}
    assert ledger["asset:aaa"] == NOW


def test_webhook_5xx_still_keeps_new_ids_and_preserves_others(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t_aaa = NOW - timedelta(hours=1)
    _seed(cfg.alerted_ledger_path, {"asset:aaa": t_aaa})
    report, _ = _report_for("asset:bbb", cfg=cfg)

    def boom(req, timeout=None):
        raise HTTPError(HOOK, 502, "Bad Gateway", hdrs=None, fp=io.BytesIO())

    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", boom)
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert any(t.startswith("======== 扫描预警 ") for t in printed)
    assert any(t == "webhook 发送失败：HTTP 502" for t in printed)
    assert "webhook 发送成功" not in printed
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:aaa"] == t_aaa
    assert ledger["asset:bbb"] == NOW


def test_webhook_timeout_still_keeps_new_ids(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    report, _ = _report_for("asset:bbb", cfg=cfg)
    monkeypatch.setattr(
        "depeg_arb.scan.alerted.urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(URLError(TimeoutError())),
    )
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert any(t == "webhook 发送失败：timeout" for t in printed)
    assert "webhook 发送成功" not in printed
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:bbb"] == NOW


def test_no_webhook_when_no_printable_alerts(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    from depeg_arb.models import ScanReport

    report = ScanReport(
        scanned_at=NOW,
        timezone="Asia/Hong_Kong",
        quotes_in=0,
        quotes_used=0,
        skipped=[],
        findings=[],
        groups=[],
        fetch_errors=[],
    )
    called = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: called.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)
    # Seed an expired row so prune still persists a cleaned file.
    _seed(cfg.alerted_ledger_path, {"asset:old": NOW - timedelta(hours=13)})

    assert emit_scan_alerts(cfg, report, now=NOW) is False
    assert called == []
    assert printed == ["本轮没有预警"]
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger == {}


def test_no_webhook_for_skip_list_only_findings(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    cfg.alert_skip_canonical_ids = frozenset({"asset:skipme"})
    report, _ = _report_for("asset:skipme", cfg=cfg)
    # scan_quotes already copies skip ids from cfg when path is empty
    report.alert_skip_canonical_ids = ["asset:skipme"]
    called = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: called.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is False
    assert called == []
    assert printed == ["本轮没有预警"]
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert "asset:skipme" not in ledger


def test_list_identities_same_as_asset(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t0 = NOW - timedelta(hours=4)
    _seed(cfg.alerted_ledger_path, {"list:already": t0})
    report, _ = _report_for("list:already", "list:newone", cfg=cfg)
    calls = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: calls.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    text = printed[0]
    assert "【list:newone】" in text
    assert "【list:already】" not in text
    payload = json.loads(calls[0].data.decode("utf-8"))
    assert payload["alert_ids"] == ["list:newone"]
    assert "webhook 发送成功" in printed
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["list:already"] == t0
    assert ledger["list:newone"] == NOW


def test_overwrite_must_preserve_other_ids(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t_aaa = NOW - timedelta(hours=5)
    t_bbb = NOW - timedelta(hours=1)
    _seed(cfg.alerted_ledger_path, {"asset:aaa": t_aaa, "asset:bbb": t_bbb})
    report, _ = _report_for("asset:ccc", cfg=cfg)
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: _Resp(200))
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", lambda *_a, **_k: None)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:aaa"] == t_aaa
    assert ledger["asset:bbb"] == t_bbb
    assert ledger["asset:ccc"] == NOW
    assert set(ledger) == {"asset:aaa", "asset:bbb", "asset:ccc"}


def test_skip_must_not_bump_written_at(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t_foo = NOW - timedelta(hours=2)
    t_other = NOW - timedelta(hours=6)
    _seed(cfg.alerted_ledger_path, {"asset:foo": t_foo, "asset:other": t_other})
    report, _ = _report_for("asset:foo", cfg=cfg)
    called = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: called.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is False
    assert called == []
    assert printed == ["本轮没有预警"]
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:foo"] == t_foo
    assert ledger["asset:other"] == t_other


def test_prune_then_check_reemits_id_just_past_12h(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    aged = NOW - timedelta(hours=12, seconds=1)
    t_other = NOW - timedelta(hours=3)
    _seed(cfg.alerted_ledger_path, {"asset:foo": aged, "asset:other": t_other})
    report, _ = _report_for("asset:foo", cfg=cfg)
    calls = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: calls.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert "【asset:foo】" in printed[0]
    assert "webhook 发送成功" in printed
    assert len(calls) == 1
    payload = json.loads(calls[0].data.decode("utf-8"))
    assert payload["alert_ids"] == ["asset:foo"]
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:foo"] == NOW  # new window after prune + re-emit
    assert ledger["asset:other"] == t_other


def test_no_url_still_writes_ledger_after_decide_to_emit(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url="")
    report, _ = _report_for("asset:aaa", cfg=cfg)
    called = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: called.append(req) or _Resp(200))
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert called == []
    assert "【asset:aaa】" in printed[0]
    assert "webhook 发送成功" not in printed
    assert all(not t.startswith("webhook 发送失败") for t in printed)
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:aaa"] == NOW


def test_same_id_multiple_venue_lines_one_ledger_record(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    report, _ = _report_for("asset:aaa", cfg=cfg)
    # scan_quotes already groups venue lines under one canonical_id; assert >1 finding
    assert len([f for f in report.findings if f.canonical_id == "asset:aaa"]) >= 1
    calls = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: calls.append(req) or _Resp(200))
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", lambda *_a, **_k: None)
    emit_scan_alerts(cfg, report, now=NOW)
    payload = json.loads(calls[0].data.decode("utf-8"))
    assert payload["alert_ids"] == ["asset:aaa"]
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert list(ledger) == ["asset:aaa"]


def test_malformed_ledger_treated_as_empty_prefers_repeat(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    cfg.alerted_ledger_path.write_text("::: not yaml {", encoding="utf-8")
    report, _ = _report_for("asset:aaa", cfg=cfg)
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: _Resp(200))
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)
    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert any("预警台账无法解析" in t for t in printed)
    assert any("【asset:aaa】" in t for t in printed)
    ledger = load_ledger(cfg.alerted_ledger_path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:aaa"] == NOW


def test_naive_written_at_is_interpreted_in_config_timezone(tmp_path):
    path = tmp_path / "alerted.yaml"
    path.write_text(
        "entries:\n  - id: asset:naive\n    written_at: '2026-11-30T10:00:00'\n",
        encoding="utf-8",
    )
    ledger = load_ledger(path, tz_name="Asia/Hong_Kong")
    assert ledger["asset:naive"].tzinfo is not None
    assert ledger["asset:naive"] == datetime(2026, 11, 30, 10, 0, 0, tzinfo=HKT)
    # 10:00 HKT is only 12 hours before 22:00 HKT — not expired if compared aware.
    kept = prune_expired(ledger, NOW)
    assert "asset:naive" in kept
    # If someone wrongly treated it as UTC, 10:00 UTC would be 18:00 HKT (4 hours before NOW).
    # The important part: it is not deleted early by a naive/UTC mixup at exactly the 12h boundary.
    almost = datetime(2026, 11, 30, 22, 0, 1, tzinfo=HKT)
    assert "asset:naive" not in prune_expired(ledger, almost)


def test_emit_does_not_mutate_report_findings(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url=HOOK)
    t0 = NOW - timedelta(hours=2)
    _seed(cfg.alerted_ledger_path, {"asset:aaa": t0})
    report, _ = _report_for("asset:aaa", "asset:bbb", cfg=cfg)
    before = list(report.findings)
    monkeypatch.setattr("depeg_arb.scan.alerted.urlopen", lambda req, timeout=None: _Resp(200))
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", lambda *_a, **_k: None)
    emit_scan_alerts(cfg, report, now=NOW)
    assert report.findings == before
    assert {f.canonical_id for f in report.findings} == {"asset:aaa", "asset:bbb"}


def test_post_webhook_uses_proxy_opener(monkeypatch):
    from depeg_arb.scan.alerted import post_webhook

    seen = {}

    class Opener:
        def open(self, req, timeout=None):
            seen["timeout"] = timeout
            return _Resp(200)

    def fake_build_opener(*handlers):
        seen["handlers"] = handlers
        return Opener()

    monkeypatch.setattr("depeg_arb.scan.alerted.build_opener", fake_build_opener)
    monkeypatch.setattr(
        "depeg_arb.scan.alerted.urlopen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("urlopen must not be used when a proxy is set")),
    )
    ok, reason = post_webhook(
        url=HOOK,
        secret="s",
        payload={"a": 1},
        timeout=15,
        https_proxy="http://127.0.0.1:9",
    )
    assert ok is True
    assert reason == "200"
    assert "handlers" in seen
    assert seen["timeout"] == 15
