from decimal import Decimal

from depeg_arb.mapping.table import TokenTable
from depeg_arb.mapping.updater import (
    propose_updates,
    prices_are_close,
    resolve_name_and_price,
)
from depeg_arb.models import CanonicalInstrument, MarketType, VenueInstrument


def _table_with_btc_eth() -> TokenTable:
    t = TokenTable()
    t.canonical["asset:bitcoin"] = CanonicalInstrument(
        canonical_id="asset:bitcoin",
        display_name="Bitcoin",
        kind="crypto_asset",
        coingecko_id="bitcoin",
        aliases=["BTC"],
    )
    t.canonical["asset:ethereum"] = CanonicalInstrument(
        canonical_id="asset:ethereum",
        display_name="Ethereum",
        kind="crypto_asset",
        coingecko_id="ethereum",
        aliases=["ETH"],
    )
    return t


def _inst(**kwargs) -> VenueInstrument:
    defaults = dict(
        venue="okx",
        venue_symbol="BTC-USDT",
        market_type=MarketType.SPOT,
        base_native="BTC",
        quote_native="USDT",
    )
    defaults.update(kwargs)
    return VenueInstrument(**defaults)


def test_prices_are_close_uses_strict_depeg_band():
    assert prices_are_close(Decimal("101"), Decimal("100"), 1000) is True
    assert prices_are_close(Decimal("109.9"), Decimal("100"), 1000) is True
    assert prices_are_close(Decimal("110"), Decimal("100"), 1000) is False
    assert prices_are_close(Decimal("80"), Decimal("100"), 1000) is False


def test_same_name_and_close_price_auto_maps():
    table = _table_with_btc_eth()
    listings = [_inst(price_usd=Decimal("101000"))]
    markets = {"bitcoin": {"current_price": "100000", "symbol": "btc", "name": "Bitcoin"}}
    prop = propose_updates(table, listings, markets_meta=markets)
    assert prop.name_and_price_proximity == 1
    assert len(prop.new_canonical_mappings) == 1
    rec = prop.new_canonical_mappings[0]
    assert rec.canonical_id == "asset:bitcoin"
    assert "name_and_price_proximity" in rec.evidence
    assert prop.review_items == []


def test_same_name_but_price_far_apart_does_not_auto_map():
    table = _table_with_btc_eth()
    listings = [_inst(price_usd=Decimal("200000"))]
    markets = {"bitcoin": {"current_price": "100000", "symbol": "btc"}}
    prop = propose_updates(table, listings, markets_meta=markets)
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonical_mappings == []
    assert len(prop.review_items) == 1
    ev = " ".join(prop.review_items[0]["evidence"])
    assert "price_far" in ev
    assert "name_and_price_not_close" in ev


def test_no_price_does_not_auto_map():
    table = _table_with_btc_eth()
    # instrument has a name match but neither side has a usable price
    listings = [_inst()]  # no price_usd
    prop = propose_updates(table, listings, markets_meta={})
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonical_mappings == []
    assert len(prop.review_items) == 1
    ev = " ".join(prop.review_items[0]["evidence"])
    assert "no_price" in ev

    # reference exists, instrument does not
    prop = propose_updates(
        table, [_inst()], markets_meta={"bitcoin": {"current_price": "100000"}}
    )
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonical_mappings == []

    # instrument exists, canonical has no reference
    prop = propose_updates(table, [_inst(price_usd=Decimal("100000"))], markets_meta={})
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonical_mappings == []


def test_ambiguous_names_do_not_auto_map():
    table = _table_with_btc_eth()
    # Two "BTC" named assets at very different prices
    table.canonical["asset:btc-wrapper"] = CanonicalInstrument(
        canonical_id="asset:btc-wrapper",
        display_name="BTC Wrapper",
        kind="crypto_asset",
        coingecko_id="btc-wrapper",
        aliases=["BTC"],
    )
    listings = [_inst(price_usd=Decimal("100000"))]
    # Neither has a close unique winner: both have close prices? bitcoin 100k close,
    # wrapper also 100k close -> ambiguous
    markets = {
        "bitcoin": {"current_price": "100000"},
        "btc-wrapper": {"current_price": "100500"},
    }
    prop = propose_updates(table, listings, markets_meta=markets)
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonical_mappings == []
    assert len(prop.review_items) == 1
    ev = " ".join(prop.review_items[0]["evidence"])
    assert "name_and_price_ambiguous" in ev


def test_ambiguous_names_auto_map_when_exactly_one_price_is_close():
    table = _table_with_btc_eth()
    table.canonical["asset:btc-wrapper"] = CanonicalInstrument(
        canonical_id="asset:btc-wrapper",
        display_name="BTC Wrapper",
        kind="crypto_asset",
        coingecko_id="btc-wrapper",
        aliases=["BTC"],
    )
    listings = [_inst(price_usd=Decimal("100000"))]
    markets = {
        "bitcoin": {"current_price": "100000"},
        "btc-wrapper": {"current_price": "12"},
    }
    prop = propose_updates(table, listings, markets_meta=markets)
    assert prop.name_and_price_proximity == 1
    assert prop.new_canonical_mappings[0].canonical_id == "asset:bitcoin"
    assert "name_and_price_proximity" in prop.new_canonical_mappings[0].evidence


def test_name_and_price_prefers_mapped_venue_median_over_aggregate():
    table = _table_with_btc_eth()
    # A first high-confidence mapping carries 50k; aggregate says 100k.
    # A leftover same-name instrument at 50.5k should follow the venue median.
    listings = [
        VenueInstrument(
            venue="binance",
            venue_symbol="BTC/USDT",
            market_type=MarketType.SPOT,
            base_native="BTC",
            quote_native="USDT",
            coingecko_id="bitcoin",
            price_usd=Decimal("50000"),
        ),
        _inst(venue="okx", venue_symbol="BTC-USDT", price_usd=Decimal("50500")),
    ]
    markets = {"bitcoin": {"current_price": "100000"}}
    prop = propose_updates(table, listings, markets_meta=markets)
    assert any(m.venue == "binance" and m.canonical_id == "asset:bitcoin" for m in prop.new_canonical_mappings)
    named = [m for m in prop.new_canonical_mappings if "name_and_price_proximity" in (m.evidence or [])]
    assert len(named) == 1
    assert named[0].venue == "okx"
    assert named[0].canonical_id == "asset:bitcoin"


def test_dated_futures_still_excluded_from_name_price_path():
    from depeg_arb.models import MappingConfidence, MappingRecord, MappingStatus

    table = _table_with_btc_eth()
    listings = [
        VenueInstrument(
            venue="okx",
            venue_symbol="BTC-USD-240329",
            market_type=MarketType.FUTURE,
            base_native="BTC",
            quote_native="USD",
            price_usd=Decimal("100000"),
        )
    ]
    markets = {"bitcoin": {"current_price": "100000"}}
    prop = propose_updates(table, listings, markets_meta=markets)
    assert prop.name_and_price_proximity == 0
    assert all(m.market_type != MarketType.FUTURE for m in prop.new_canonical_mappings)
