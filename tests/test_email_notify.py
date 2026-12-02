from __future__ import annotations

from datetime import timedelta
from email import message_from_string
from email.header import decode_header
from pathlib import Path

import pytest
import yaml

from depeg_arb.config import load_config
from depeg_arb.scan.alerted import emit_scan_alerts
from depeg_arb.scan.email_notify import send_email
from tests.conftest import make_cfg
from tests.test_alerted import NOW, _cfg, _report_for, _Resp, _seed


@pytest.fixture(autouse=True)
def _default_dns(monkeypatch):
    """Existing SMTP tests should not depend on this box's tun DNS."""
    from depeg_arb.scan import email_notify as en

    monkeypatch.setattr(en, "system_ipv4", lambda host: [])
    monkeypatch.setattr(en, "doh_ipv4", lambda host, timeout=10: [])


def _decoded_header(value: str) -> str:
    parts = []
    for data, enc in decode_header(value):
        if isinstance(data, bytes):
            parts.append(data.decode(enc or "utf-8"))
        else:
            parts.append(data)
    return "".join(parts)


class FakeSMTP:
    instances: list["FakeSMTP"] = []
    fail_times: int = 0
    raise_exc: Exception | None = None

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.login_args = None
        self.sent = []
        self.quit_called = False
        self.close_called = False
        FakeSMTP.instances.append(self)

    def login(self, user, password):
        self.login_args = (user, password)
        if FakeSMTP.fail_times > 0:
            FakeSMTP.fail_times -= 1
            exc = FakeSMTP.raise_exc or smtplib_auth_error()
            raise exc

    def sendmail(self, sender, to_addrs, msg):
        self.sent.append((sender, list(to_addrs), msg))

    def quit(self):
        self.quit_called = True
        return (221, b"bye")

    def close(self):
        self.close_called = True


def smtplib_auth_error():
    import smtplib
    return smtplib.SMTPAuthenticationError(535, b"auth failed")


def _email_cfg(tmp_path: Path, **overrides):
    pw = tmp_path / "smtp_pass"
    if not pw.exists():
        pw.write_text("test-smtp-password\n", encoding="utf-8")
    data = dict(
        timezone="Asia/Hong_Kong",
        email_host="smtp.example.test",
        email_port=465,
        email_user="sender@example.test",
        email_sender="sender@example.test",
        email_password_file=pw,
        email_recipient="liaozhijie3@outlook.com",
        email_retry_times=3,
        email_retry_sleep_seconds=2,
    )
    data.update(overrides)
    return make_cfg(**data)


def test_send_email_success(tmp_path, monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_times = 0
    FakeSMTP.raise_exc = None
    monkeypatch.setattr("depeg_arb.scan.email_notify.smtplib.SMTP_SSL", FakeSMTP)
    slept = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.time.sleep", slept.append)
    cfg = _email_cfg(tmp_path)
    logs = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.echo", logs.append)

    assert send_email("脱锚预警", "正文测试", cfg) is True
    assert slept == []
    assert len(FakeSMTP.instances) == 1
    inst = FakeSMTP.instances[0]
    assert inst.host == "smtp.example.test"
    assert inst.port == 465
    assert inst.login_args == ("sender@example.test", "test-smtp-password")
    assert inst.sent[0][0] == "sender@example.test"
    assert inst.sent[0][1] == ["liaozhijie3@outlook.com"]
    parsed = message_from_string(inst.sent[0][2])
    assert parsed.get_payload(decode=True).decode("utf-8") == "正文测试"
    assert _decoded_header(parsed["Subject"]) == "脱锚预警"
    assert parsed["From"] == "sender@example.test"
    assert parsed["To"] == "liaozhijie3@outlook.com"
    assert inst.quit_called is True
    assert logs == []


def test_send_email_retry_then_success(tmp_path, monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_times = 1
    FakeSMTP.raise_exc = smtplib_auth_error()
    monkeypatch.setattr("depeg_arb.scan.email_notify.smtplib.SMTP_SSL", FakeSMTP)
    slept = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.time.sleep", slept.append)
    cfg = _email_cfg(tmp_path, email_retry_times=3, email_retry_sleep_seconds=2)
    logs = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.echo", logs.append)

    assert send_email("脱锚预警", "retry body", cfg) is True
    assert slept == [2]
    assert len(FakeSMTP.instances) == 2
    assert FakeSMTP.instances[0].quit_called is True
    assert FakeSMTP.instances[1].quit_called is True
    assert FakeSMTP.instances[1].sent
    assert logs == []


def test_send_email_final_failure_returns_false(tmp_path, monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_times = 5
    FakeSMTP.raise_exc = smtplib_auth_error()
    monkeypatch.setattr("depeg_arb.scan.email_notify.smtplib.SMTP_SSL", FakeSMTP)
    slept = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.time.sleep", slept.append)
    cfg = _email_cfg(tmp_path, email_retry_times=3, email_retry_sleep_seconds=2)
    logs = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.echo", logs.append)

    assert send_email("脱锚预警", "fail body", cfg) is False
    assert slept == [2, 2]
    assert len(FakeSMTP.instances) == 3
    assert all(inst.quit_called for inst in FakeSMTP.instances)
    assert logs == ["邮件发送失败：SMTPAuthenticationError 535"]
    joined = "\n".join(logs)
    assert "test-smtp-password" not in joined
    assert "auth failed" not in joined


def test_send_email_skips_when_not_configured(monkeypatch):
    called = []
    logs = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.echo", logs.append)

    def boom(*a, **k):
        called.append(1)
        raise AssertionError("SMTP should not be opened")

    monkeypatch.setattr("depeg_arb.scan.email_notify.smtplib.SMTP_SSL", boom)
    cfg = make_cfg()
    assert send_email("脱锚预警", "x", cfg) is False
    assert called == []
    assert logs == []




def test_send_email_missing_password_logs_failure(tmp_path, monkeypatch):
    missing = tmp_path / "no-such-pass"
    cfg = _email_cfg(tmp_path, email_password_file=missing)
    logs = []
    monkeypatch.setattr("depeg_arb.scan.email_notify.echo", logs.append)
    called = []
    monkeypatch.setattr(
        "depeg_arb.scan.email_notify.smtplib.SMTP_SSL",
        lambda *a, **k: called.append(1) or (_ for _ in ()).throw(AssertionError("SMTP should not be opened")),
    )
    assert send_email("脱锚预警", "x", cfg) is False
    assert called == []
    assert logs == ["邮件发送失败：无法读取密码"]


def test_emit_scan_alerts_sends_email_for_kept_alert(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url="")
    report, _ = _report_for("asset:aaa", "asset:bbb", cfg=cfg)
    calls = []
    monkeypatch.setattr(
        "depeg_arb.scan.alerted.send_email",
        lambda title, content, cfg=None, **kwargs: calls.append((title, content)) or True,
    )
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert len(calls) == 1
    assert calls[0][0] == "脱锚预警"
    assert calls[0][1] == printed[0]
    assert "【asset:aaa】" in calls[0][1]
    assert "【asset:bbb】" in calls[0][1]


def test_emit_scan_alerts_no_email_when_no_new_alert(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url="")
    t0 = NOW - timedelta(hours=3)
    _seed(cfg.alerted_ledger_path, {"asset:aaa": t0})
    report, _ = _report_for("asset:aaa", cfg=cfg)
    calls = []
    monkeypatch.setattr(
        "depeg_arb.scan.alerted.send_email",
        lambda *a, **k: calls.append((a, k)) or True,
    )
    printed = []
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", printed.append)

    assert emit_scan_alerts(cfg, report, now=NOW) is False
    assert calls == []
    assert printed == ["本轮没有预警"]


def test_emit_email_before_webhook_and_failure_does_not_skip_webhook(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, url="http://127.0.0.1:9/test-depeg-hook")
    report, _ = _report_for("asset:aaa", cfg=cfg)
    order = []
    monkeypatch.setattr(
        "depeg_arb.scan.alerted.send_email",
        lambda *a, **k: order.append("email") or False,
    )
    monkeypatch.setattr(
        "depeg_arb.scan.alerted.urlopen",
        lambda req, timeout=None: order.append("webhook") or _Resp(200),
    )
    monkeypatch.setattr("depeg_arb.scan.alerted.echo", lambda *_a, **_k: None)

    assert emit_scan_alerts(cfg, report, now=NOW) is True
    assert order == ["email", "webhook"]


def test_load_config_reads_email_block(tmp_path):
    src = Path(__file__).resolve().parents[1] / "config.example.yaml"
    dest = tmp_path / "cfg.yaml"
    raw = yaml.safe_load(src.read_text(encoding="utf-8"))
    pw = tmp_path / "smtp_pass"
    pw.write_text("unused-in-this-test\n", encoding="utf-8")
    raw["email"] = {
        "host": "smtp.example.test",
        "port": 465,
        "user": "sender@example.test",
        "sender": "sender@example.test",
        "password_file": str(pw),
        "recipient": "liaozhijie3@outlook.com",
        "retry_times": 3,
        "retry_sleep_seconds": 2,
    }
    dest.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    cfg = load_config(dest)
    assert cfg.email_host == "smtp.example.test"
    assert cfg.email_port == 465
    assert cfg.email_user == "sender@example.test"
    assert cfg.email_sender == "sender@example.test"
    assert cfg.email_password_file == pw.resolve()
    assert cfg.email_recipient == "liaozhijie3@outlook.com"
    assert cfg.email_retry_times == 3
    assert cfg.email_retry_sleep_seconds == 2


def test_smtp_connect_targets_uses_system_when_real(monkeypatch):
    from depeg_arb.scan import email_notify as en

    monkeypatch.setattr(en, "system_ipv4", lambda host: ["203.0.113.10"])
    called = []
    monkeypatch.setattr(en, "doh_ipv4", lambda host, timeout=10: called.append(host) or ["198.51.100.1"])
    assert en.smtp_connect_targets("smtp.example.test") == ["203.0.113.10"]
    assert called == []


def test_smtp_connect_targets_uses_doh_when_system_is_fake_ip(monkeypatch):
    from depeg_arb.scan import email_notify as en

    monkeypatch.setattr(en, "system_ipv4", lambda host: ["198.18.0.1"])
    monkeypatch.setattr(en, "doh_ipv4", lambda host, timeout=10: ["203.0.113.20"])
    assert en.smtp_connect_targets("smtp.qq.com") == ["203.0.113.20"]


def test_send_email_resolves_fake_ip_and_still_sends(tmp_path, monkeypatch):
    from depeg_arb.scan import email_notify as en

    FakeSMTP.instances = []
    FakeSMTP.fail_times = 0
    FakeSMTP.raise_exc = None
    monkeypatch.setattr(en, "system_ipv4", lambda host: ["198.18.0.1"])
    monkeypatch.setattr(en, "doh_ipv4", lambda host, timeout=10: ["203.0.113.20"])
    monkeypatch.setattr("depeg_arb.scan.email_notify.smtplib.SMTP_SSL", FakeSMTP)
    monkeypatch.setattr("depeg_arb.scan.email_notify.time.sleep", lambda *_a, **_k: None)
    logs = []
    monkeypatch.setattr(en, "echo", logs.append)
    cfg = _email_cfg(tmp_path)
    assert send_email("脱锚预警", "via-ip", cfg) is True
    assert len(FakeSMTP.instances) == 1
    inst = FakeSMTP.instances[0]
    assert inst.host == "smtp.example.test"
    assert getattr(inst, "connect_ip", None) == "203.0.113.20"
    assert inst.sent
    assert logs == []


def test_send_email_logs_when_fake_ip_and_doh_fail(tmp_path, monkeypatch):
    from depeg_arb.scan import email_notify as en

    called = []
    monkeypatch.setattr(en, "system_ipv4", lambda host: ["198.18.0.1"])
    monkeypatch.setattr(en, "doh_ipv4", lambda host, timeout=10: [])
    monkeypatch.setattr(
        "depeg_arb.scan.email_notify.smtplib.SMTP_SSL",
        lambda *a, **k: called.append(1) or (_ for _ in ()).throw(AssertionError("SMTP should not be opened")),
    )
    logs = []
    monkeypatch.setattr(en, "echo", logs.append)
    cfg = _email_cfg(tmp_path)
    assert send_email("脱锚预警", "x", cfg) is False
    assert called == []
    assert logs == ["邮件发送失败：无法解析主机"]
