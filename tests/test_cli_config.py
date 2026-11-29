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
    assert cfg.volume_floor_usd == 500_000
    assert cfg.volume_window_days == 30
    assert "binance" in cfg.venues
    assert "raydium" in cfg.venues
    assert "uniswap" in cfg.venues
    assert cfg.venues["binance"].base_urls  # official defaults filled
    assert any("data-api.binance.vision" in u for u in cfg.venues["binance"].base_urls)
    assert cfg.coingecko_fallback is True
    assert cfg.coingecko_enabled is False
    assert cfg.cmc_enabled is True
    assert cfg.cmc_base.endswith("pro-api.coinmarketcap.com") or "pro-api.coinmarketcap.com" in cfg.cmc_base
    assert cfg.paprika_enabled is True
    assert "api.coinpaprika.com" in cfg.paprika_base
    assert cfg.retry_count == 8
