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
