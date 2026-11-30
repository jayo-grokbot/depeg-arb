from datetime import date
from decimal import Decimal

from depeg_arb.mapping.history import VenueDaySeries, complete_window
from depeg_arb.mapping.volume_filter import aggregate_volumes, apply_volume_filter, load_meme_denylist
from depeg_arb.models import CanonicalInstrument, MappingRecord, MappingConfidence, MappingStatus, MarketType, TokenStatus
from depeg_arb.mapping.table import TokenTable
from tests.conftest import q

TODAY = date(2026, 11, 29)


def _pair_series(venue, symbol, market_type, daily, *, today=TODAY, window=30, blocked=False):
    mt = market_type.value if hasattr(market_type, "value") else str(market_type)
    days = complete_window(window, today=today)
    data = {} if blocked else {d: Decimal(str(daily)) for d in days}
    return VenueDaySeries(venue=venue, market_type=mt, symbol=symbol, days=data, blocked=blocked)


def _table():
    t = TokenTable()
    t.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", status=TokenStatus.ACTIVE, aliases=["BTC"])
    t.canonical["asset:doge"] = CanonicalInstrument(canonical_id="asset:doge", display_name="Dogecoin", kind="crypto_asset", coingecko_id="dogecoin", status=TokenStatus.ACTIVE, aliases=["DOGE"])
    t.mappings["binance|BTC/USDT|spot"] = MappingRecord(venue="binance", venue_symbol="BTC/USDT", market_type=MarketType.SPOT, canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT")
    t.mappings["binance|BTC/USDT:USDT|swap"] = MappingRecord(venue="binance", venue_symbol="BTC/USDT:USDT", market_type=MarketType.SWAP, canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT")
    t.mappings["okx|BTC-USDT|spot"] = MappingRecord(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT")
    return t


def test_sum_spot_and_perp_across_venues():
    table = _table()
    quotes = [
        q("binance", "BTC/USDT", 100, volume="400000", market_type=MarketType.SPOT),
        q("binance", "BTC/USDT:USDT", 100, volume="300000", market_type=MarketType.SWAP),
        q("okx", "BTC-USDT", 100, volume="400000", market_type=MarketType.SPOT),
    ]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT", "USD"])
    assert bd["asset:btc"].total_usd == Decimal("1100000")
    assert bd["asset:btc"].venues_with_volume == 3


def test_below_floor_flags_existing_active():
    table = _table()
    quotes = [q("binance", "BTC/USDT", 100, volume="10", canonical_id="asset:btc")]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT"])
    series = {
        "asset:btc": [
            _pair_series("binance", "BTC/USDT", "spot", 10),
            _pair_series("binance", "BTC/USDT:USDT", "swap", 10),
            _pair_series("okx", "BTC-USDT", "spot", 10),
        ]
    }
    decisions = apply_volume_filter(
        table, bd, floor_usd=Decimal("1000000"), venue_series=series, today=TODAY,
    )
    d = {x.canonical_id: x for x in decisions}
    assert d["asset:btc"].previous_status == "active"
    assert d["asset:btc"].new_status == "below_volume_floor"
    assert table.canonical["asset:btc"].status == TokenStatus.BELOW_VOLUME_FLOOR
    assert table.canonical["asset:btc"].volume_24h_usd == bd["asset:btc"].venue_usd
    # no pair cleared the floor, so none remain
    assert not any(m.canonical_id == "asset:btc" and m.venue in {"binance", "okx"} for m in table.mappings.values())


def test_recover_above_floor():
    table = _table()
    table.canonical["asset:btc"].status = TokenStatus.BELOW_VOLUME_FLOOR
    quotes = [
        q("binance", "BTC/USDT", 100, volume="2000000"),
    ]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT"])
    series = {"asset:btc": [_pair_series("binance", "BTC/USDT", "spot", 2000000)]}
    decisions = apply_volume_filter(
        table, bd, floor_usd=Decimal("1000000"), venue_series=series, today=TODAY,
    )
    d = {x.canonical_id: x for x in decisions}["asset:btc"]
    assert d.new_status == "active"
    assert d.reason == "above_pair_volume_floor"
    assert "binance|BTC/USDT|spot" in table.mappings
    # other BTC pairs without qualifying 30d history are not kept
    assert "okx|BTC-USDT|spot" not in table.mappings


def test_meme_never_auto_activated():
    table = _table()
    table.mappings["binance|DOGE/USDT|spot"] = MappingRecord(
        venue="binance", venue_symbol="DOGE/USDT", market_type=MarketType.SPOT,
        canonical_id="asset:doge", confidence=MappingConfidence.CANONICAL, quote="USDT",
    )
    quotes = [q("binance", "DOGE/USDT", 0.1, volume="90000000", canonical_id="asset:doge", base="DOGE")]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT"])
    meme_ids, meme_tickers = load_meme_denylist({"coingecko_ids": ["dogecoin"], "tickers": ["DOGE"]})
    series = {"asset:doge": [_pair_series("binance", "DOGE/USDT", "spot", 90000000)]}
    decisions = apply_volume_filter(
        table, bd, floor_usd=Decimal("1000000"),
        meme_ids=meme_ids, meme_tickers=meme_tickers,
        venue_series=series, today=TODAY,
    )
    d = {x.canonical_id: x for x in decisions}["asset:doge"]
    assert table.canonical["asset:doge"].is_meme is True
    assert table.canonical["asset:doge"].status != TokenStatus.ACTIVE


def test_missing_venue_contributes_zero_and_is_noted():
    table = _table()
    quotes = [q("binance", "BTC/USDT", 100, volume="100")]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT"])
    assert "okx/BTC-USDT/spot" in bd["asset:btc"].missing_venues or any("okx" in m for m in bd["asset:btc"].missing_venues)
    assert "not_unique_flow" in bd["asset:btc"].note


def test_dated_future_volume_excluded_from_admission():
    table = _table()
    quotes = [
        q("binance", "BTC/USDT", 100, volume="400000", market_type=MarketType.SPOT),
        q("binance", "BTCUSDT_Q", 100, volume="9000000", market_type=MarketType.FUTURE),
        q("okx", "BTC-USDT", 100, volume="400000", market_type=MarketType.SPOT),
    ]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT", "USD"])
    # The 9m dated-future print must not be added to the 800k of spot volume.
    assert bd["asset:btc"].total_usd == Decimal("800000")
    assert all(part.get("market_type") != "future" for part in bd["asset:btc"].parts)



def test_pair_admission_does_not_sum_same_venue_pairs():
    """Kraken APE example: only the individual pair above the floor is kept."""
    table = TokenTable()
    table.canonical["asset:apecoin"] = CanonicalInstrument(
        canonical_id="asset:apecoin", display_name="ApeCoin", kind="crypto_asset",
        status=TokenStatus.REVIEW, aliases=["APE"],
    )
    for sym in ("APE/USDT", "APE/USD", "APE/USDC", "APE/EUR"):
        table.mappings[f"kraken|{sym}|spot"] = MappingRecord(
            venue="kraken", venue_symbol=sym, market_type=MarketType.SPOT,
            canonical_id="asset:apecoin", confidence=MappingConfidence.CANONICAL,
            status=MappingStatus.ACTIVE,
        )
    series = {
        "asset:apecoin": [
            _pair_series("kraken", "APE/USDT", "spot", 173),
            _pair_series("kraken", "APE/USD", "spot", 600000),
            _pair_series("kraken", "APE/USDC", "spot", 40000),
            _pair_series("kraken", "APE/EUR", "spot", 200000),
        ]
    }
    apply_volume_filter(
        table, {}, floor_usd=Decimal("500000"),
        venue_series=series, window_days=30, today=TODAY,
    )
    tok = table.canonical["asset:apecoin"]
    assert tok.status == TokenStatus.ACTIVE
    assert tok.volume_30d_avg_usd == Decimal("600000")
    assert "kraken|APE/USD|spot" in table.mappings
    assert "kraken|APE/USDT|spot" not in table.mappings
    assert "kraken|APE/USDC|spot" not in table.mappings
    assert "kraken|APE/EUR|spot" not in table.mappings


def test_token_stays_only_if_at_least_one_pair_qualifies():
    table = TokenTable()
    table.canonical["asset:foo"] = CanonicalInstrument(
        canonical_id="asset:foo", display_name="Foo", kind="crypto_asset",
        status=TokenStatus.ACTIVE, aliases=["FOO"],
    )
    table.mappings["okx|FOO-USDT|spot"] = MappingRecord(
        venue="okx", venue_symbol="FOO-USDT", market_type=MarketType.SPOT,
        canonical_id="asset:foo", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    table.mappings["kraken|FOO/USD|spot"] = MappingRecord(
        venue="kraken", venue_symbol="FOO/USD", market_type=MarketType.SPOT,
        canonical_id="asset:foo", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    # Two pairs on two venues, each below the floor, even though the sum would pass.
    series = {
        "asset:foo": [
            _pair_series("okx", "FOO-USDT", "spot", 400000),
            _pair_series("kraken", "FOO/USD", "spot", 400000),
        ]
    }
    apply_volume_filter(
        table, {}, floor_usd=Decimal("500000"),
        venue_series=series, window_days=30, today=TODAY,
    )
    assert table.canonical["asset:foo"].status == TokenStatus.BELOW_VOLUME_FLOOR
    assert "okx|FOO-USDT|spot" not in table.mappings
    assert "kraken|FOO/USD|spot" not in table.mappings


def test_coin_level_coingecko_does_not_qualify_a_pair():
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(
        canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset",
        status=TokenStatus.REVIEW, aliases=["BTC"], coingecko_id="bitcoin",
    )
    table.mappings["bybit|BTCUSDT|spot"] = MappingRecord(
        venue="bybit", venue_symbol="BTCUSDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, status=MappingStatus.ACTIVE,
    )
    series = {"asset:btc": [_pair_series("bybit", "BTCUSDT", "spot", 0, blocked=True)]}
    apply_volume_filter(
        table, {}, floor_usd=Decimal("500000"),
        venue_series=series, window_days=30, today=TODAY,
    )
    assert table.canonical["asset:btc"].status != TokenStatus.ACTIVE
    assert "bybit|BTCUSDT|spot" not in table.mappings


def test_onchain_curve_and_pancakeswap_are_left_for_subset():
    """Existing on-chain rows must not be dropped as missing 30d CEX history."""
    from depeg_arb.mapping.volume_filter import ONCHAIN_VENUES

    assert ONCHAIN_VENUES == {"uniswap", "raydium", "curve", "pancakeswap"}
    table = _table()
    table.mappings["pancakeswap|AMZNB/USDT@bsc|spot"] = MappingRecord(
        venue="pancakeswap",
        venue_symbol="AMZNB/USDT@bsc",
        market_type=MarketType.SPOT,
        canonical_id="asset:btc",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDT",
        chain="bsc",
        contract="0x1a4b499833a79a09ad7cf1d42d7dacf71e92eb00",
    )
    table.mappings["curve|LINK/USDC@ethereum|spot"] = MappingRecord(
        venue="curve",
        venue_symbol="LINK/USDC@ethereum",
        market_type=MarketType.SPOT,
        canonical_id="asset:btc",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDC",
        chain="ethereum",
        contract="0xlink",
    )
    series = {"asset:btc": [_pair_series("binance", "BTC/USDT", "spot", 2000000)]}
    apply_volume_filter(
        table, {}, floor_usd=Decimal("500000"),
        venue_series=series, window_days=30, today=TODAY,
    )
    assert table.canonical["asset:btc"].status == TokenStatus.ACTIVE
    assert "pancakeswap|AMZNB/USDT@bsc|spot" in table.mappings
    assert "curve|LINK/USDC@ethereum|spot" in table.mappings
    assert table.mappings["pancakeswap|AMZNB/USDT@bsc|spot"].status == MappingStatus.ACTIVE

