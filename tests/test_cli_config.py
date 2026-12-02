from pathlib import Path

from depeg_arb.cli import build_parser
from depeg_arb.config import load_config


def test_parser_has_required_commands():
    p = build_parser()
    assert {"probe", "update-mappings", "scan", "fetch", "relay"} <= set(p._subparsers._group_actions[0].choices)


def test_load_example_config(tmp_path: Path):
    src = Path(__file__).resolve().parents[1] / "config.example.yaml"
    cfg = load_config(src)
    assert cfg.timezone == "Asia/Hong_Kong"
    assert cfg.scan_interval_seconds == 900
    assert cfg.default_threshold_bps == 1000
    assert cfg.name_price_threshold_bps == 500
    assert cfg.volume_floor_usd == 500_000
    assert cfg.volume_window_days == 30
    assert cfg.onchain_volume_floor_usd == 50_000
    assert cfg.onchain_volume_window_days == 10
    assert cfg.onchain_allowed_chains == ["ethereum", "solana", "bsc"]
    assert cfg.onchain_allowed_quotes == ["USDT", "USDC"]
    assert "binance" in cfg.venues
    assert "raydium" in cfg.venues
    assert "uniswap" in cfg.venues
    assert "curve" in cfg.venues
    assert "pancakeswap" in cfg.venues
    assert cfg.venues["curve"].market_types == ["spot"]
    assert cfg.venues["pancakeswap"].market_types == ["spot"]
    assert cfg.venues["binance"].base_urls  # official defaults filled
    assert any("data-api.binance.vision" in u for u in cfg.venues["binance"].base_urls)
    assert cfg.coingecko_fallback is False
    assert cfg.coingecko_enabled is False
    assert cfg.cmc_enabled is True
    assert cfg.cmc_base.endswith("pro-api.coinmarketcap.com") or "pro-api.coinmarketcap.com" in cfg.cmc_base
    assert cfg.paprika_enabled is True
    assert "api.coinpaprika.com" in cfg.paprika_base
    assert cfg.retry_count == 8
    mon = cfg.stablecoin_monitor
    assert mon.enabled is True
    assert "U" in mon.tickers
    assert mon.tickers[mon.tickers.index("U")] == "U"
    assert mon.quotes == ["USDT", "USDC", "USD"]
    assert mon.cex_venues == ["binance", "gate", "bitget", "bybit", "kraken", "okx"]
    assert mon.average_daily_volume_usd == 50_000
    assert mon.window_days == 10
    assert mon.peg_threshold_bps == 500
    assert "hyperliquid" not in mon.cex_venues
    assert "uniswap" in mon.onchain_venues
    assert cfg.webhook_url == ""
    assert cfg.webhook_secret_file is None
    assert cfg.webhook_timeout_seconds == 15
    assert cfg.webhook_https_proxy == ""
    assert cfg.email_host == ""
    assert cfg.email_port == 465
    assert cfg.email_user == ""
    assert cfg.email_sender == ""
    assert cfg.email_password_file is None
    assert cfg.email_recipient == "liaozhijie3@outlook.com"
    assert cfg.email_retry_times == 3
    assert cfg.email_retry_sleep_seconds == 2
    assert cfg.alerted_ledger_path.name == "alerted.yaml"


def test_onchain_config_clips_disallowed_chains(tmp_path: Path):
    src = Path(__file__).resolve().parents[1] / "config.example.yaml"
    dest = tmp_path / "cfg.yaml"
    text = src.read_text()
    text = text.replace(
        "allowed_chains: [ethereum, solana, bsc]",
        "allowed_chains: [ethereum, solana, bsc, arbitrum, base]",
    )
    dest.write_text(text)
    cfg = load_config(dest)
    assert cfg.onchain_allowed_chains == ["ethereum", "solana", "bsc"]
    assert cfg.volume_floor_usd == 500_000
    assert cfg.volume_window_days == 30


def test_cmd_scan_once_logs_start_end_and_no_alert(monkeypatch, tmp_path):
    from argparse import Namespace
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from depeg_arb import cli
    from depeg_arb.models import ScanReport
    from tests.conftest import make_cfg

    out = tmp_path / "data"
    out.mkdir()
    cfg = make_cfg(output_dir=out, scan_interval_seconds=480)
    report = ScanReport(
        scanned_at=datetime(2026, 11, 30, 21, 50, tzinfo=ZoneInfo("Asia/Hong_Kong")),
        timezone="Asia/Hong_Kong",
        quotes_in=2,
        quotes_used=2,
        skipped=[],
        findings=[],
        groups=[],
        fetch_errors=[],
    )
    monkeypatch.setattr(cli, "load_app", lambda path: (cfg, object()))
    monkeypatch.setattr(cli, "make_strategy", lambda _cfg: object())
    monkeypatch.setattr(cli, "run_scan", lambda _cfg, _table, _strategy: (object(), report))
    saved: list = []
    monkeypatch.setattr(cli, "save_json", lambda dest, payload: saved.append(dest))
    calls: list[str] = []
    monkeypatch.setattr(cli, "echo", lambda message, **kwargs: calls.append(message))
    monkeypatch.setattr(cli, "emit_scan_alerts", lambda cfg, report, **kwargs: (calls.append("本轮没有预警") or False))

    rc = cli.cmd_scan(Namespace(config="config.yaml", interval=None, loop=False))
    assert rc == 0
    assert calls[0].startswith("扫描开始 ")
    assert "Asia/Hong_Kong" in calls[0]
    assert calls[1] == "本轮没有预警"
    assert calls[2].startswith("扫描结束 耗时 ")
    assert "报价 2 条 没有预警 拉价错误 0" in calls[2]
    assert "秒" in calls[2]
