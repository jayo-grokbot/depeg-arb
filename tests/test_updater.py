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


def test_symbol_change_is_not_auto_renamed():
    """A real listing symbol change is not auto-renamed; the old key is delisted
    as missing, and the new symbol is not attached just because the native id matches."""
    table = _base_table()
    listings = [
        VenueInstrument(
            venue="binance",
            venue_symbol="XBT/USDT",
            market_type=MarketType.SPOT,
            base_native="XBT",
            quote_native="USDT",
            venue_instrument_id="BTCUSDT",
        ),
    ]
    prop = propose_updates(table, listings)
    assert not hasattr(prop, "renames") or not prop.renames
    assert any(
        d.venue_symbol == "BTC/USDT"
        and d.status == MappingStatus.DELISTED
        and "not_in_latest_listings" in (d.evidence or [])
        for d in prop.delisted
    )
    assert all(m.venue_symbol != "XBT/USDT" for m in prop.new_canonical_mappings)
    table = prop.apply(table)
    assert table.mappings["binance|BTC/USDT|spot"].status == MappingStatus.DELISTED
    assert "binance|XBT/USDT|spot" not in table.mappings


def test_same_instrument_id_spot_and_swap_are_independent():
    """Binance spot AAVE/USDT and swap AAVE/USDT:USDT share venue_instrument_id
    AAVEUSDT but must not be treated as a rename, and the still-listed spot
    must stay active."""
    table = _base_table()
    table.canonical["asset:aave"] = CanonicalInstrument(
        canonical_id="asset:aave", display_name="Aave", kind="crypto_asset", coingecko_id="aave"
    )
    table.mappings["binance|AAVE/USDT|spot"] = MappingRecord(
        venue="binance",
        venue_symbol="AAVE/USDT",
        market_type=MarketType.SPOT,
        canonical_id="asset:aave",
        confidence=MappingConfidence.CANONICAL,
        venue_instrument_id="AAVEUSDT",
        status=MappingStatus.ACTIVE,
    )
    listings = [
        VenueInstrument(
            venue="binance",
            venue_symbol="AAVE/USDT",
            market_type=MarketType.SPOT,
            base_native="AAVE",
            quote_native="USDT",
            venue_instrument_id="AAVEUSDT",
            coingecko_id="aave",
        ),
        VenueInstrument(
            venue="binance",
            venue_symbol="AAVE/USDT:USDT",
            market_type=MarketType.SWAP,
            base_native="AAVE",
            quote_native="USDT",
            venue_instrument_id="AAVEUSDT",
            coingecko_id="aave",
        ),
    ]
    prop = propose_updates(table, listings)
    assert not hasattr(prop, "renames") or not prop.renames
    assert not any(
        d.venue_symbol == "AAVE/USDT" and d.market_type == MarketType.SPOT for d in prop.delisted
    )
    table = prop.apply(table)
    spot = table.mappings["binance|AAVE/USDT|spot"]
    assert spot.status == MappingStatus.ACTIVE
    assert spot.canonical_id == "asset:aave"
    swap = table.mappings["binance|AAVE/USDT:USDT|swap"]
    assert swap.status == MappingStatus.ACTIVE
    assert swap.canonical_id == "asset:aave"
    assert swap.venue_instrument_id == "AAVEUSDT"


def test_delisted_still_listed_row_is_resurrected():
    """A previously false-delisted spot (renamed_to the USD-M symbol, same
    instrument id) must become active again if it is still in the listings.
    The swap stays independent; there is no rename proposal."""
    table = _base_table()
    table.canonical["asset:aave"] = CanonicalInstrument(
        canonical_id="asset:aave", display_name="Aave", kind="crypto_asset", coingecko_id="aave"
    )
    table.mappings["binance|AAVE/USDT|spot"] = MappingRecord(
        venue="binance",
        venue_symbol="AAVE/USDT",
        market_type=MarketType.SPOT,
        canonical_id="asset:aave",
        confidence=MappingConfidence.DELISTED,
        evidence=["coingecko_id:aave", "renamed_to:AAVE/USDT:USDT"],
        source="updater",
        venue_instrument_id="AAVEUSDT",
        status=MappingStatus.DELISTED,
    )
    table.mappings["binance|AAVE/USDT:USDT|swap"] = MappingRecord(
        venue="binance",
        venue_symbol="AAVE/USDT:USDT",
        market_type=MarketType.SWAP,
        canonical_id="asset:aave",
        confidence=MappingConfidence.CANONICAL,
        evidence=["coingecko_id:aave", "renamed_from:AAVE/USDT", "venue_instrument_id"],
        source="updater",
        venue_instrument_id="AAVEUSDT",
        status=MappingStatus.ACTIVE,
    )
    listings = [
        VenueInstrument(
            venue="binance",
            venue_symbol="AAVE/USDT",
            market_type=MarketType.SPOT,
            base_native="AAVE",
            quote_native="USDT",
            venue_instrument_id="AAVEUSDT",
            coingecko_id="aave",
        ),
        VenueInstrument(
            venue="binance",
            venue_symbol="AAVE/USDT:USDT",
            market_type=MarketType.SWAP,
            base_native="AAVE",
            quote_native="USDT",
            venue_instrument_id="AAVEUSDT",
            coingecko_id="aave",
        ),
    ]
    prop = propose_updates(table, listings)
    assert not hasattr(prop, "renames") or not prop.renames
    assert not any(
        d.venue_symbol == "AAVE/USDT" and d.market_type == MarketType.SPOT for d in prop.delisted
    )
    assert any(
        m.venue_symbol == "AAVE/USDT"
        and m.market_type == MarketType.SPOT
        and m.status == MappingStatus.ACTIVE
        and m.canonical_id == "asset:aave"
        and "relisted_in_latest_listings" in (m.evidence or [])
        for m in prop.new_canonical_mappings
    )
    table = prop.apply(table)
    spot = table.mappings["binance|AAVE/USDT|spot"]
    assert spot.status == MappingStatus.ACTIVE
    assert spot.confidence == MappingConfidence.CANONICAL
    assert spot.canonical_id == "asset:aave"
    swap = table.mappings["binance|AAVE/USDT:USDT|swap"]
    assert swap.status == MappingStatus.ACTIVE
    assert swap.canonical_id == "asset:aave"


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


from datetime import date
from decimal import Decimal

from depeg_arb.mapping.history import VenueDaySeries, complete_window
from depeg_arb.mapping.updater import (
    UpdateProposal,
    apply_review_volume_filter,
    filter_review_items_by_volume,
)


REVIEW_TODAY = date(2026, 11, 30)
REVIEW_FLOOR = Decimal("500000")


def _review_item(venue, symbol, market_type="swap", instrument_id=None, **extra):
    row = {
        "venue": venue,
        "venue_symbol": symbol,
        "market_type": market_type,
        "base_native": symbol.split("/")[0],
        "quote_native": "USDT",
        "venue_instrument_id": instrument_id or symbol.replace("/", "").replace(":USDT", ""),
        "suggested_canonical_id": extra.pop("suggested_canonical_id", "listed:cxmt"),
        "evidence": extra.pop("evidence", ["uncertain_identity"]),
        "confidence": "candidate",
        "reason": "uncertain_identity",
    }
    row.update(extra)
    return row


def _series(venue, symbol, market_type, daily, *, today=REVIEW_TODAY, window=30, blocked=False, days=None):
    data = {} if blocked or days == {} else {d: Decimal(str(daily)) for d in complete_window(window, today=today)}
    if days is not None and days != {}:
        data = days
    return VenueDaySeries(
        venue=venue,
        market_type=market_type,
        symbol=symbol,
        days=data,
        blocked=blocked,
    )


def test_review_candidate_above_floor_is_kept():
    item = _review_item("binance", "CXMT/USDT:USDT", instrument_id="CXMTUSDT")
    series = {
        ("binance", "CXMTUSDT", "swap"): _series("binance", "CXMTUSDT", "swap", "600000"),
    }
    kept, dropped = filter_review_items_by_volume(
        [item], series, floor_usd=REVIEW_FLOOR, window_days=30, today=REVIEW_TODAY
    )
    assert len(kept) == 1
    assert dropped == []
    assert kept[0]["venue_symbol"] == "CXMT/USDT:USDT"
    assert Decimal(kept[0]["volume_30d_avg_usd"]) == Decimal("600000")
    assert kept[0]["volume_30d_days"] == 30


def test_review_candidate_at_or_below_floor_is_not_kept():
    at_floor = _review_item("gate", "FOO/USDT", market_type="spot", instrument_id="FOO_USDT")
    below = _review_item("okx", "BAR-USDT-SWAP", suggested_canonical_id="listed:bar")
    series = {
        ("gate", "FOO_USDT", "spot"): _series("gate", "FOO_USDT", "spot", "500000"),
        ("okx", "BAR-USDT-SWAP", "swap"): _series("okx", "BAR-USDT-SWAP", "swap", "499999.99"),
    }
    kept, dropped = filter_review_items_by_volume(
        [at_floor, below], series, floor_usd=REVIEW_FLOOR, window_days=30, today=REVIEW_TODAY
    )
    assert kept == []
    assert len(dropped) == 2
    assert {d["volume_drop_reason"] for d in dropped} == {"below_pair_volume_floor"}


def test_review_candidate_with_no_history_does_not_enter_review():
    missing = _review_item("bitget", "ZZZ/USDT", market_type="spot")
    empty = _review_item("bybit", "EMPTY/USDT:USDT", suggested_canonical_id="listed:empty")
    blocked = _review_item("binance", "BLK/USDT:USDT", instrument_id="BLKUSDT", suggested_canonical_id="listed:blk")
    series = {
        ("bybit", "EMPTYUSDT", "swap"): _series("bybit", "EMPTYUSDT", "swap", "0", days={}),
        ("binance", "BLKUSDT", "swap"): _series("binance", "BLKUSDT", "swap", "900000", blocked=True),
    }
    prop = UpdateProposal(review_items=[missing, empty, blocked])
    apply_review_volume_filter(prop, series, floor_usd=REVIEW_FLOOR, window_days=30, today=REVIEW_TODAY)
    assert prop.review_items == []
    assert prop.review_dropped_volume == 3
    reasons = {d["volume_drop_reason"] for d in prop.review_dropped_items}
    assert reasons == {"no_history", "blocked"}
    assert any(d["venue"] == "bitget" and d["volume_drop_reason"] == "no_history" for d in prop.review_dropped_items)
    assert any(d["venue"] == "bybit" and d["volume_drop_reason"] == "no_history" for d in prop.review_dropped_items)
    assert any(d["venue"] == "binance" and d["volume_drop_reason"] == "blocked" for d in prop.review_dropped_items)
