from depeg_arb.mapping.table import TokenTable
from depeg_arb.mapping.updater import apply_and_write, propose_updates
from depeg_arb.models import (
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    VenueInstrument,
)


def _base_table() -> TokenTable:
    t = TokenTable()
    t.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", coingecko_id="bitcoin")
    t.canonical["asset:weth"] = CanonicalInstrument(
        canonical_id="asset:weth",
        display_name="WETH",
        kind="crypto_asset",
        contracts=[ContractId(chain="ethereum", address="0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2")],
    )
    t.mappings["binance|BTC/USDT|spot"] = MappingRecord(
        venue="binance",
        venue_symbol="BTC/USDT",
        market_type=MarketType.SPOT,
        canonical_id="asset:btc",
        confidence=MappingConfidence.CANONICAL,
        venue_instrument_id="BTCUSDT",
        status=MappingStatus.ACTIVE,
    )
    return t


def test_auto_merge_on_contract_match():
    table = _base_table()
    listings = [
        VenueInstrument(venue="okx", venue_symbol="WETH-USDC", market_type=MarketType.SPOT, base_native="WETH", quote_native="USDC", chain="ethereum", contract="0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"),
    ]
    prop = propose_updates(table, listings)
    assert len(prop.new_canonical_mappings) == 1
    assert prop.new_canonical_mappings[0].canonical_id == "asset:weth"
    assert prop.review_items == []


def test_auto_merge_on_coingecko_id():
    table = _base_table()
    listings = [
        VenueInstrument(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", coingecko_id="bitcoin"),
    ]
    prop = propose_updates(table, listings)
    assert prop.new_canonical_mappings[0].canonical_id == "asset:btc"


def test_rename_via_venue_instrument_id():
    table = _base_table()
    listings = [
        VenueInstrument(venue="binance", venue_symbol="BTC/USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTCUSDT"),  # still present? we'll use new symbol
    ]
    # actually simulate rename: same native id, new symbol
    listings = [
        VenueInstrument(venue="binance", venue_symbol="XBT/USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTCUSDT"),
    ]
    prop = propose_updates(table, listings)
    assert len(prop.renames) == 1
    assert prop.renames[0]["new"].canonical_id == "asset:btc"
    assert prop.renames[0]["new"].venue_symbol == "XBT/USDT"
    table = prop.apply(table)
    assert table.mappings["binance|BTC/USDT|spot"].status == MappingStatus.DELISTED
    assert table.mappings["binance|XBT/USDT|spot"].confidence == MappingConfidence.CANONICAL


def test_ticker_only_without_hint_is_not_queued():
    table = _base_table()
    listings = [
        VenueInstrument(venue="gate", venue_symbol="FOO/USDT", market_type=MarketType.SPOT, base_native="FOO", quote_native="USDT", venue_instrument_id="FOO_USDT"),
    ]
    prop = propose_updates(table, listings, ticker_allowlist={})
    assert prop.new_canonical_mappings == []
    assert prop.review_items == []
    assert prop.ignored_unmapped == 1


def test_alias_hint_goes_to_review_not_auto_merge():
    table = _base_table()
    listings = [
        VenueInstrument(venue="gate", venue_symbol="BTC/USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTC_USDT"),
    ]
    prop = propose_updates(table, listings, ticker_allowlist={})
    assert prop.new_canonical_mappings == []
    assert len(prop.review_items) == 1
    assert prop.review_items[0]["suggested_canonical_id"] == "asset:btc"
    assert prop.review_items[0]["confidence"] == "candidate"


def test_allowlist_auto_maps():
    table = _base_table()
    listings = [
        VenueInstrument(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT"),
    ]
    allow = {("okx", "BTC-USDT", "spot"): "asset:btc"}
    prop = propose_updates(table, listings, ticker_allowlist=allow)
    assert prop.new_canonical_mappings[0].canonical_id == "asset:btc"
    assert "ticker_allowlist" in prop.new_canonical_mappings[0].evidence


def test_delist_when_missing_from_listings():
    table = _base_table()
    # scanned binance but BTC/USDT gone (and native id gone)
    listings = [
        VenueInstrument(venue="binance", venue_symbol="ETH/USDT", market_type=MarketType.SPOT, base_native="ETH", quote_native="USDT", venue_instrument_id="ETHUSDT"),
    ]
    prop = propose_updates(table, listings)
    assert any(d.venue_symbol == "BTC/USDT" and d.status == MappingStatus.DELISTED for d in prop.delisted)


def test_dry_run_does_not_write(tmp_path):
    table = _base_table()
    table.tokens_path = tmp_path / "tokens.csv"
    table.mappings_path = tmp_path / "mappings.csv"
    table.contracts_path = tmp_path / "contracts.csv"
    listings = [
        VenueInstrument(venue="gate", venue_symbol="ZZZ/USDT", market_type=MarketType.SPOT, base_native="ZZZ", quote_native="USDT"),
    ]
    prop = propose_updates(table, listings)
    review = tmp_path / "review.json"
    apply_and_write(table, prop, review, dry_run=True)
    assert not review.exists()
    assert not (tmp_path / "tokens.csv").exists()


def test_dated_future_listings_are_not_admitted():
    """Dated futures must not become mappings, even with a high-confidence identity."""
    table = _base_table()
    table.mappings["binance|BTCUSDT_Q|future"] = MappingRecord(
        venue="binance",
        venue_symbol="BTCUSDT_Q",
        market_type=MarketType.FUTURE,
        canonical_id="asset:btc",
        confidence=MappingConfidence.CANONICAL,
        venue_instrument_id="BTCUSDT_Q",
        status=MappingStatus.ACTIVE,
    )
    listings = [
        VenueInstrument(
            venue="binance",
            venue_symbol="BTC/USDT",
            market_type=MarketType.SPOT,
            base_native="BTC",
            quote_native="USDT",
            venue_instrument_id="BTCUSDT",
        ),
        VenueInstrument(
            venue="binance",
            venue_symbol="BTCUSDT_Q",
            market_type=MarketType.FUTURE,
            base_native="BTC",
            quote_native="USDT",
            venue_instrument_id="BTCUSDT_Q",
            coingecko_id="bitcoin",
        ),
        VenueInstrument(
            venue="okx",
            venue_symbol="BTC-USDT-SWAP",
            market_type=MarketType.SWAP,
            base_native="BTC",
            quote_native="USDT",
            coingecko_id="bitcoin",
        ),
    ]
    prop = propose_updates(table, listings)
    assert all(m.market_type != MarketType.FUTURE for m in prop.new_canonical_mappings)
    assert all((item.get("market_type") or "") != "future" for item in prop.review_items)
    inactivated = [d for d in prop.delisted if d.market_type == MarketType.FUTURE]
    assert inactivated and all(d.status == MappingStatus.INACTIVE for d in inactivated)
    assert any("dated_future_excluded_from_table" in (d.evidence or []) for d in inactivated)
    assert any(m.market_type == MarketType.SWAP and m.canonical_id == "asset:btc" for m in prop.new_canonical_mappings)
    table = prop.apply(table)
    assert table.mappings["binance|BTCUSDT_Q|future"].status == MappingStatus.INACTIVE
    assert table.mappings["binance|BTC/USDT|spot"].status == MappingStatus.ACTIVE

