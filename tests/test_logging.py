from pathlib import Path

from depeg_arb.logutil import echo, log_event, redact, setup_logging, get_logger


def test_echo_writes_rotating_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPEG_RELAY_TOKEN", "super-secret-relay-token")
    log_file = tmp_path / "depeg_arb.log"
    setup_logging(log_file, max_bytes=4096, backup_count=2, force=True)
    echo("probe binance spot ok HTTP 200 https://data-api.binance.vision/api/v3/ticker/price")
    echo("relay token=super-secret-relay-token must not appear")
    log_event("start command=scan")
    get_logger().handlers[0].flush()
    text = log_file.read_text(encoding="utf-8")
    assert "probe binance spot ok HTTP 200" in text
    assert "data-api.binance.vision" in text
    assert "start command=scan" in text
    assert "Asia/Hong_Kong" in text
    assert "super-secret-relay-token" not in text
    assert "***" in text


def test_redact_url_credentials_and_keys():
    raw = "HTTPS_PROXY=http://user:hunter2@127.0.0.1:7890 api_key=abcd1234"
    out = redact(raw)
    assert "hunter2" not in out
    assert "abcd1234" not in out
    assert "127.0.0.1:7890" in out


def test_redact_cmc_key(monkeypatch):
    monkeypatch.setenv("CMC_PRO_API_KEY", "cmc-secret-key-value-999")
    out = redact("calling CMC with CMC_PRO_API_KEY=cmc-secret-key-value-999")
    assert "cmc-secret-key-value-999" not in out
    assert "***" in out
