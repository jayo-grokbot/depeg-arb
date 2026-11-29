from datetime import date, timedelta
from decimal import Decimal

from depeg_arb.config import VenueConfig
from depeg_arb.mapping.history import (
    average_available,
    complete_window,
    merge_canonical_history,
    parse_binance_style_klines,
    VenueDaySeries,
)
from depeg_arb.mapping.table import TokenTable
from depeg_arb.mapping.updater import propose_updates, _canonical_id_for_gecko
from depeg_arb.mapping.volume_filter import apply_volume_filter
from depeg_arb.mapping.enrich import enrich_listings, build_ticker_index
from depeg_arb.models import CanonicalInstrument, MappingConfidence, MappingRecord, MappingStatus, MarketType, TokenStatus, VenueInstrument
from depeg_arb.pipeline import _prune_new_failures
from tests.conftest import make_cfg


def test_complete_window_excludes_today():
    today = date(2026, 11, 29)
    days = complete_window(30, today=today)
    assert len(days) == 30
    assert days[-1] == date(2026, 11, 28)
    assert days[0] == date(2026, 10, 30)
    assert today not in days


def test_average_omits_missing_days_not_zero():
    window = complete_window(30, today=date(2026, 11, 29))
    daily = {window[i]: Decimal("1000000") for i in range(28)}  # 2 days missing
    avg, n, missing = average_available(daily, window)
    assert n == 28
    assert len(missing) == 2
    assert avg == Decimal("1000000")  # not pulled down by zeros


def test_parse_binance_quote_volume():
    # openTime, o,h,l,c, vol, closeTime, quoteAssetVolume
    ts = 1761868800000  # 2026-10-31 00:00 UTC
    rows = [[ts, "1", "1", "1", "1", "10", ts + 86400000 - 1, "123456.7"]]
    parsed = parse_binance_style_klines(rows)
    assert list(parsed.values())[0] == Decimal("123456.7")


def test_merge_prefers_venue_and_does_not_add_cg_on_top():
    window_today = date(2026, 11, 29)
    days = complete_window(30, today=window_today)
    venue_days = {d: Decimal("600000") for d in days}
    cg_days = {d: Decimal("9000000") for d in days}
    series = [VenueDaySeries(venue="okx", market_type="spot", symbol="BTC-USDT", days=venue_days)]
    hb = merge_canonical_history("asset:btc", series, window_days=30, today=window_today, cg_days=cg_days)
    assert hb.avg_usd == Decimal("600000")
    assert hb.venue_usd_avg == Decimal("600000")
    assert hb.coingecko_usd_avg == Decimal("9000000")
    assert hb.admission_source == "venues_only"
    assert "okx/spot" in hb.venues_contributed


def test_blocked_venues_not_zeroed_and_cg_last_resort_when_no_venue_days():
    today = date(2026, 11, 29)
    days = complete_window(30, today=today)
    cg_days = {d: Decimal("800000") for d in days}
    blocked = [VenueDaySeries(venue="bybit", market_type="spot", symbol="BTCUSDT", days={}, blocked=True, error_status=403)]
    hb = merge_canonical_history("asset:btc", blocked, window_days=30, today=today, cg_days=cg_days)
    # merge may still record the coin-level chart for diagnosis...
    assert hb.coingecko_usd_avg == Decimal("800000")
    assert "bybit/spot" in hb.blocked_venues
    # ...but CoinGecko coin-level volume must not admit the pair or token.
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(
        canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset",
        status=TokenStatus.REVIEW, aliases=["BTC"],
    )
    table.mappings["bybit|BTCUSDT|spot"] = MappingRecord(
        venue="bybit", venue_symbol="BTCUSDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    apply_volume_filter(
        table,
        {},
        floor_usd=Decimal("500000"),
        history={"asset:btc": hb},
        venue_series={"asset:btc": blocked},
        window_days=30,
        today=today,
    )
    assert table.canonical["asset:btc"].status != TokenStatus.ACTIVE
    assert "bybit|BTCUSDT|spot" not in table.mappings


def test_apply_30d_below_floor_deactivates_existing():
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", status=TokenStatus.ACTIVE, aliases=["BTC"])
    table.mappings["okx|BTC-USDT|spot"] = MappingRecord(
        venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    today = date(2026, 11, 29)
    days = complete_window(30, today=today)
    series = [VenueDaySeries(venue="okx", market_type="spot", symbol="BTC-USDT", days={d: Decimal("100") for d in days})]
    hb = merge_canonical_history("asset:btc", series, window_days=30, today=today)
    decisions = apply_volume_filter(
        table,
        { "asset:btc": hb.as_volume_breakdown() },
        floor_usd=Decimal("500000"),
        history={"asset:btc": hb},
        venue_series={"asset:btc": series},
        window_days=30,
        today=today,
    )
    d = {x.canonical_id: x for x in decisions}["asset:btc"]
    assert d.new_status == "below_volume_floor"
    assert table.canonical["asset:btc"].status == TokenStatus.BELOW_VOLUME_FLOOR
    assert table.canonical["asset:btc"].volume_30d_avg_usd == Decimal("100")
    assert table.canonical["asset:btc"].volume_30d_days == 30
    assert "okx|BTC-USDT|spot" not in table.mappings


def test_apply_30d_above_floor_activates_and_records_fields():
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", status=TokenStatus.REVIEW, aliases=["BTC"])
    table.mappings["okx|BTC-USDT|spot"] = MappingRecord(
        venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    today = date(2026, 11, 29)
    days = complete_window(30, today=today)
    series = [VenueDaySeries(venue="okx", market_type="spot", symbol="BTC-USDT", days={d: Decimal("800000") for d in days})]
    hb = merge_canonical_history(
        "asset:btc",
        series,
        window_days=30,
        today=today,
        volume_24h_diagnostic=Decimal("810000"),
    )
    apply_volume_filter(
        table, {}, floor_usd=Decimal("500000"), history={"asset:btc": hb},
        venue_series={"asset:btc": series}, window_days=30, today=today,
    )
    tok = table.canonical["asset:btc"]
    assert tok.status == TokenStatus.ACTIVE
    assert tok.volume_30d_avg_usd == Decimal("800000")
    assert tok.volume_24h_usd == Decimal("810000")
    assert tok.volume_asof is not None
    assert "okx|BTC-USDT|spot" in table.mappings


def test_prune_new_below_floor_not_left_in_table():
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", status=TokenStatus.ACTIVE)
    table.canonical["asset:solana"] = CanonicalInstrument(canonical_id="asset:solana", display_name="Solana", kind="crypto_asset", status=TokenStatus.BELOW_VOLUME_FLOOR, coingecko_id="solana")
    table.mappings["okx|SOL-USDT|spot"] = MappingRecord(
        venue="okx", venue_symbol="SOL-USDT", market_type=MarketType.SPOT,
        canonical_id="asset:solana", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    dropped = _prune_new_failures(table, {"asset:solana"})
    assert dropped == ["asset:solana"]
    assert "asset:solana" not in table.canonical
    assert "okx|SOL-USDT|spot" not in table.mappings
    assert "asset:btc" in table.canonical


def test_new_canonical_created_from_unknown_coingecko_id():
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", coingecko_id="bitcoin")
    listings = [
        VenueInstrument(venue="okx", venue_symbol="SOL-USDT", market_type=MarketType.SPOT, base_native="SOL", quote_native="USDT", coingecko_id="solana"),
        VenueInstrument(venue="gate", venue_symbol="SOL/USDT", market_type=MarketType.SPOT, base_native="SOL", quote_native="USDT", coingecko_id="solana"),
    ]
    prop = propose_updates(table, listings, markets_meta={"solana": {"name": "Solana", "symbol": "sol"}})
    assert len(prop.new_canonicals) == 1
    assert prop.new_canonicals[0].canonical_id == "asset:solana"
    assert prop.new_canonicals[0].coingecko_id == "solana"
    assert len(prop.new_canonical_mappings) == 2
    assert {m.venue for m in prop.new_canonical_mappings} == {"okx", "gate"}
    # existing bitcoin still not duplicated
    table2 = prop.apply(table)
    assert "asset:solana" in table2.canonical
    assert table2.canonical["asset:solana"].display_name == "Solana"


def test_canonical_id_uses_gecko_id_not_ticker():
    assert _canonical_id_for_gecko("wrapped-bitcoin") == "asset:wrapped-bitcoin"
    assert _canonical_id_for_gecko("bitcoin") == "asset:bitcoin"


def test_enrich_unique_ticker_only():
    listings = [
        VenueInstrument(venue="okx", venue_symbol="SOL-USDT", market_type=MarketType.SPOT, base_native="SOL", quote_native="USDT"),
        VenueInstrument(venue="okx", venue_symbol="FOO-USDT", market_type=MarketType.SPOT, base_native="FOO", quote_native="USDT"),
        VenueInstrument(venue="okx", venue_symbol="AMB-USDT", market_type=MarketType.SPOT, base_native="AMB", quote_native="USDT"),
    ]
    tickers = {
        "okex": [
            {"coin_id": "solana", "base": "SOL", "target": "USDT"},
            {"coin_id": "amber", "base": "AMB", "target": "USDT"},
            {"coin_id": "airdao", "base": "AMB", "target": "USDT"},  # ambiguous
        ]
    }
    stats = enrich_listings(listings, ticker_index=build_ticker_index(tickers))
    assert listings[0].coingecko_id == "solana"
    assert listings[1].coingecko_id is None
    assert listings[2].coingecko_id is None  # ambiguous, do not invent
    assert stats["from_ticker"] == 1
    assert stats["ambiguous"] == 1


def test_example_config_defaults_are_500k_and_30d():
    from pathlib import Path
    from depeg_arb.config import load_config
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    assert cfg.volume_floor_usd == 500_000
    assert cfg.volume_window_days == 30
