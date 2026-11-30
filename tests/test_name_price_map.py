from decimal import Decimal

from depeg_arb.adapters.common import quote_from_parts
from depeg_arb.mapping.enrich import attach_venue_listing_prices, official_quote_usd_price
from depeg_arb.mapping.product_line import restore_canonical_keys, restore_instrument, restore_ticker
from depeg_arb.mapping.table import TokenTable
from depeg_arb.mapping.updater import (
    DEFAULT_NAME_PRICE_THRESHOLD_BPS,
    listed_canonical_id,
    prices_are_close,
    propose_updates,
)
from depeg_arb.models import (
    CanonicalInstrument,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    TokenStatus,
    VenueInstrument,
)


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


def _map(venue, symbol, cid, market=MarketType.SPOT, base=None, **kwargs) -> MappingRecord:
    return MappingRecord(
        venue=venue,
        venue_symbol=symbol,
        market_type=market,
        canonical_id=cid,
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        base_native=base or symbol.split("-")[0].split("/")[0].split("_")[0],
        **kwargs,
    )


def test_prices_are_close_default_is_500_bps_strictly_below():
    assert DEFAULT_NAME_PRICE_THRESHOLD_BPS == 500
    assert prices_are_close(Decimal("101"), Decimal("100")) is True
    assert prices_are_close(Decimal("104.9"), Decimal("100")) is True
    assert prices_are_close(Decimal("105"), Decimal("100")) is False
    assert prices_are_close(Decimal("95.1"), Decimal("100")) is True
    assert prices_are_close(Decimal("95"), Decimal("100")) is False
    assert prices_are_close(Decimal("109.9"), Decimal("100"), 1000) is True
    assert prices_are_close(Decimal("110"), Decimal("100"), 1000) is False


def test_listed_canonical_id_is_not_an_asset_or_raw_ticker():
    assert listed_canonical_id("aapl") == "listed:aapl"
    assert listed_canonical_id("tqqq") == "listed:tqqq"
    assert not listed_canonical_id("aapl").startswith("asset:")
    assert listed_canonical_id("aapl") != "aapl"


def test_product_line_restore_rules():
    assert restore_ticker("rAAPL", venue="bitget").primary == "aapl"
    assert restore_ticker("XAAPL", venue="okx").primary == "aapl"
    assert "aapl" in restore_ticker("AAPLB").candidates
    assert restore_ticker("AAPL").primary == "aapl"
    assert restore_ticker("TQQQX").primary == "tqqq"
    assert restore_ticker("TQQQ").primary == "tqqq"
    assert "qqq" not in restore_ticker("TQQQ").candidates
    assert restore_ticker("DOGE3S").primary == "doge3s"
    assert "doge" not in restore_ticker("DOGE3S").candidates
    assert restore_ticker("1000PEPE").primary == "1000pepe"
    assert "pepe" not in restore_ticker("1000PEPE").candidates
    assert restore_ticker("SPYG", venue="gate").primary == "spyg"
    assert "spy" not in restore_ticker("SPYG", venue="gate").candidates
    assert restore_ticker("AAPLG", venue="gate").primary == "aapl"
    assert restore_ticker("NOKSTOCK").primary == "nok"
    assert restore_ticker("XAU", venue="okx").primary == "xau"
    assert restore_ticker("XRP", venue="okx").primary == "xrp"
    assert restore_ticker("BRK-B").primary == "brkb"
    assert restore_ticker("BRK.B").primary == "brkb"
    assert restore_ticker("BRKB").primary == "brkb"
    assert restore_ticker("AAPU").primary == "aapu"
    assert "aapl" not in restore_ticker("AAPU").candidates
    xv = restore_ticker("XV", venue="okx")
    assert xv.primary == "xv"
    assert xv.short_risky and "v" in xv.candidates


def test_swap_restore_keeps_naked_perp_tickers():
    cases = [
        ("SPCX", "gate", "spc"),
        ("SPCX", "okx", "spc"),
        ("XOM", "binance", "om"),
        ("XOM", "okx", "om"),
        ("RIVN", "bitget", "ivn"),
        ("RDDT", "bitget", "ddt"),
        ("RKLB", "bitget", "klb"),
        ("RELIANCE", "bitget", "eliance"),
        ("OPENAI", "binance", None),
        ("RAM", "bitget", "am"),
    ]
    for ticker, venue, peeled in cases:
        restored = restore_ticker(ticker, venue=venue, market_type=MarketType.SWAP)
        assert restored.primary == ticker.lower(), (ticker, venue, restored)
        assert ticker.lower() in restored.candidates
        if peeled:
            assert peeled not in restored.candidates, (ticker, venue, restored.candidates)
        inst = _inst(
            venue=venue,
            venue_symbol=f"{ticker}USDT",
            market_type=MarketType.SWAP,
            base_native=ticker,
        )
        assert restore_instrument(inst).primary == ticker.lower()
        assert peeled not in restore_instrument(inst).candidates if peeled else True


def test_spot_wrappers_still_strip_product_line_affixes():
    assert restore_ticker("rSPCX", venue="bitget").primary == "spcx"
    assert restore_ticker("rSPCX", venue="bitget", market_type=MarketType.SPOT).primary == "spcx"
    assert restore_ticker("rAAPL", venue="bitget", market_type=MarketType.SPOT).primary == "aapl"
    assert restore_ticker("rAAPL", venue="bitget").line == "rstocks"
    assert "spcx" in restore_ticker("SPCXB", market_type=MarketType.SPOT).candidates
    assert restore_ticker("SPCXG", venue="gate").primary == "spcx"
    assert restore_ticker("SPCXG", venue="gate", market_type=MarketType.SPOT).primary == "spcx"
    assert restore_ticker("XSPCX", venue="okx").primary == "spcx"
    assert restore_ticker("XSPCX", venue="okx", market_type=MarketType.SPOT).primary == "spcx"
    gate_xx = restore_ticker("SPCXX", venue="gate", market_type=MarketType.SPOT)
    assert gate_xx.primary == "spcx"
    bybit_xx = restore_ticker("SPCXX", venue="bybit", market_type=MarketType.SPOT)
    assert "spcx" in bybit_xx.candidates


def test_swap_stock_suffix_and_kraken_trailing_x_exceptions():
    amdstock = restore_ticker("AMDSTOCK", venue="bybit", market_type=MarketType.SWAP)
    assert amdstock.primary == "amd"
    assert amdstock.line == "stock_suffix"
    cstock = restore_ticker("CSTOCK", venue="bitget", market_type=MarketType.SWAP)
    assert cstock.primary == "c"
    dashstock = restore_ticker("DASHSTOCK", venue="bitget", market_type=MarketType.SWAP)
    assert dashstock.primary == "dash"
    four = restore_ticker("4STOCK", venue="aster", market_type=MarketType.SWAP)
    assert four.primary == "4stock"
    assert "4" not in four.candidates
    gate_four = restore_ticker("4STOCK", venue="gate", market_type=MarketType.SPOT)
    assert gate_four.primary == "4stock"

    aapl = restore_ticker("AAPLx", venue="kraken", market_type=MarketType.SWAP)
    assert aapl.primary == "aapl"
    assert aapl.line == "kraken_x"
    assert "aaplx" in aapl.candidates
    spcx = restore_ticker("SPCXx", venue="kraken", market_type=MarketType.SWAP)
    assert spcx.primary == "spcx"
    assert "spc" not in spcx.candidates
    avax = restore_ticker("AVAX", venue="kraken", market_type=MarketType.SWAP)
    assert avax.primary == "avax"
    assert "ava" not in avax.candidates
    # All-caps trailing X on a Kraken swap must stay intact even for equity-like names.
    caps = restore_ticker("AAPLX", venue="kraken", market_type=MarketType.SWAP)
    assert caps.primary == "aaplx"
    assert "aapl" not in caps.candidates
    # Non-Kraken swaps must not strip trailing lowercase x either (case is the Kraken signal).
    other = restore_ticker("AAPLx", venue="gate", market_type=MarketType.SWAP)
    assert other.primary == "aaplx"
    assert "aapl" not in other.candidates


def test_spcx_perp_cluster_does_not_include_spc_and_creates_listed_spcx():
    listings = [
        _inst(venue="binance", venue_symbol="SPCXUSDT", market_type=MarketType.SWAP, base_native="SPCX", price_usd=Decimal("133.5")),
        _inst(venue="gate", venue_symbol="SPCX_USDT", market_type=MarketType.SWAP, base_native="SPCX", price_usd=Decimal("133.6")),
        _inst(venue="okx", venue_symbol="SPCX-USDT-SWAP", market_type=MarketType.SWAP, base_native="SPCX", price_usd=Decimal("133.7")),
        _inst(venue="bitget", venue_symbol="SPCXUSDT", market_type=MarketType.SWAP, base_native="SPCX", price_usd=Decimal("133.8")),
    ]
    for inst in listings:
        restored = restore_instrument(inst)
        assert restored.primary == "spcx"
        assert "spc" not in restored.candidates
    prop = propose_updates(TokenTable(), listings)
    assert prop.name_and_price_proximity == 4
    assert len(prop.new_canonicals) == 1
    assert prop.new_canonicals[0].canonical_id == "listed:spcx"
    assert {m.canonical_id for m in prop.new_canonical_mappings} == {"listed:spcx"}


def test_mapped_swap_base_does_not_contribute_stripped_wrapper_key():
    keys = restore_canonical_keys(
        [],
        mapped_bases=[("SPCX", "gate", MarketType.SWAP), ("SPCX", "okx", "swap")],
    )
    assert "spcx" in keys
    assert "spc" not in keys
    # Without market_type, existing 2-tuple bases keep non-swap restore (Gate SPCX → spc).
    spotish = restore_canonical_keys([], mapped_bases=[("SPCX", "gate")])
    assert "spc" in spotish


def test_cross_venue_same_name_and_close_price_creates_new_listed_canonical():
    table = _table_with_btc_eth()
    listings = [
        _inst(venue="okx", venue_symbol="XAU-USDT", base_native="XAU", price_usd=Decimal("2650")),
        _inst(venue="bybit", venue_symbol="XAUUSDT", base_native="XAU", price_usd=Decimal("2660")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 2
    assert len(prop.new_canonicals) == 1
    created = prop.new_canonicals[0]
    assert created.canonical_id == "listed:xau"
    assert created.coingecko_id is None
    assert "XAU" in (created.aliases or [])
    assert {m.canonical_id for m in prop.new_canonical_mappings} == {"listed:xau"}
    assert all("name_and_price_proximity" in (m.evidence or []) for m in prop.new_canonical_mappings)
    assert prop.review_items == []


def test_product_line_restore_merges_tokenized_and_perp_into_one_underlying():
    table = TokenTable()
    listings = [
        _inst(venue="bitget", venue_symbol="rAAPLUSDT", base_native="rAAPL", price_usd=Decimal("220")),
        _inst(venue="binance", venue_symbol="AAPLBUSDT", base_native="AAPLB", price_usd=Decimal("221")),
        _inst(venue="okx", venue_symbol="XAAPL-USDT", base_native="XAAPL", price_usd=Decimal("219")),
        _inst(venue="bybit", venue_symbol="AAPLUSDT", market_type=MarketType.SWAP, base_native="AAPL", price_usd=Decimal("220.5")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 4
    assert len(prop.new_canonicals) == 1
    assert prop.new_canonicals[0].canonical_id == "listed:aapl"
    assert {m.canonical_id for m in prop.new_canonical_mappings} == {"listed:aapl"}
    assert {m.base_native for m in prop.new_canonical_mappings} == {"rAAPL", "AAPLB", "XAAPL", "AAPL"}


def test_does_not_merge_levered_or_thousand_prefix_into_unlevered():
    table = TokenTable()
    listings = [
        _inst(venue="okx", venue_symbol="DOGE-USDT", base_native="DOGE", price_usd=Decimal("0.20")),
        _inst(venue="gate", venue_symbol="DOGE_USDT", base_native="DOGE", price_usd=Decimal("0.201")),
        _inst(venue="okx", venue_symbol="DOGE3S-USDT", base_native="DOGE3S", price_usd=Decimal("0.20")),
        _inst(venue="gate", venue_symbol="DOGE3S_USDT", base_native="DOGE3S", price_usd=Decimal("0.201")),
        _inst(venue="okx", venue_symbol="1000PEPE-USDT", base_native="1000PEPE", price_usd=Decimal("0.01")),
        _inst(venue="gate", venue_symbol="1000PEPE_USDT", base_native="1000PEPE", price_usd=Decimal("0.0101")),
        _inst(venue="okx", venue_symbol="PEPE-USDT", base_native="PEPE", price_usd=Decimal("0.01")),
        _inst(venue="gate", venue_symbol="PEPE_USDT", base_native="PEPE", price_usd=Decimal("0.0101")),
        _inst(venue="okx", venue_symbol="TQQQ-USDT", base_native="TQQQ", price_usd=Decimal("80")),
        _inst(venue="gate", venue_symbol="TQQQ_USDT", base_native="TQQQ", price_usd=Decimal("80.5")),
        _inst(venue="okx", venue_symbol="QQQ-USDT", base_native="QQQ", price_usd=Decimal("80")),
        _inst(venue="gate", venue_symbol="QQQ_USDT", base_native="QQQ", price_usd=Decimal("80.5")),
    ]
    prop = propose_updates(table, listings)
    cids = {m.base_native: m.canonical_id for m in prop.new_canonical_mappings}
    assert cids["DOGE"] == "listed:doge"
    assert cids["DOGE3S"] == "listed:doge3s"
    assert cids["1000PEPE"] == "listed:1000pepe"
    assert cids["PEPE"] == "listed:pepe"
    assert cids["TQQQ"] == "listed:tqqq"
    assert cids["QQQ"] == "listed:qqq"
    assert len({c.canonical_id for c in prop.new_canonicals}) == 6


def test_spyg_is_not_stripped_to_spy_even_at_the_same_price():
    table = TokenTable()
    listings = [
        _inst(venue="okx", venue_symbol="SPY-USDT", base_native="SPY", price_usd=Decimal("500")),
        _inst(venue="bybit", venue_symbol="SPYUSDT", base_native="SPY", price_usd=Decimal("501")),
        _inst(venue="gate", venue_symbol="SPYG_USDT", base_native="SPYG", price_usd=Decimal("500")),
        _inst(venue="bitget", venue_symbol="SPYGUSDT", base_native="SPYG", price_usd=Decimal("501")),
    ]
    prop = propose_updates(table, listings)
    cids = {m.base_native: m.canonical_id for m in prop.new_canonical_mappings}
    assert cids["SPY"] == "listed:spy"
    assert cids["SPYG"] == "listed:spyg"


def test_attach_leftovers_to_existing_asset_canonical_and_do_not_create_listed():
    table = TokenTable()
    table.canonical["asset:apple-xstock"] = CanonicalInstrument(
        canonical_id="asset:apple-xstock",
        display_name="Apple xStock",
        kind="crypto_asset",
        coingecko_id="apple-xstock",
        aliases=["AAPLX", "AAPL"],
        status=TokenStatus.ACTIVE,
        volume_30d_avg_usd=Decimal("2000000"),
    )
    table.mappings["gate|AAPLX_USDT|spot"] = _map("gate", "AAPLX_USDT", "asset:apple-xstock", base="AAPLX")
    listings = [
        _inst(venue="gate", venue_symbol="AAPLX_USDT", base_native="AAPLX", price_usd=Decimal("220")),
        _inst(venue="okx", venue_symbol="XAAPL-USDT", base_native="XAAPL", price_usd=Decimal("221")),
        _inst(venue="bybit", venue_symbol="AAPLUSDT", market_type=MarketType.SWAP, base_native="AAPL", price_usd=Decimal("219")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 2
    assert prop.new_canonicals == []
    assert {m.canonical_id for m in prop.new_canonical_mappings} == {"asset:apple-xstock"}
    assert {m.venue for m in prop.new_canonical_mappings} == {"okx", "bybit"}
    assert all("listed:" not in (m.canonical_id or "") for m in prop.new_canonical_mappings)


def test_merge_two_existing_wrapper_canonicals_onto_volume_winner():
    table = TokenTable()
    table.canonical["asset:aapl-b"] = CanonicalInstrument(
        canonical_id="asset:aapl-b",
        display_name="AAPLB",
        kind="crypto_asset",
        coingecko_id="aapl-b",
        aliases=["AAPLB"],
        status=TokenStatus.REVIEW,
    )
    table.canonical["asset:apple"] = CanonicalInstrument(
        canonical_id="asset:apple",
        display_name="Apple",
        kind="crypto_asset",
        coingecko_id="apple",
        aliases=["AAPL"],
        status=TokenStatus.ACTIVE,
        volume_30d_avg_usd=Decimal("5000000"),
    )
    table.mappings["binance|AAPLBUSDT|spot"] = _map("binance", "AAPLBUSDT", "asset:aapl-b", base="AAPLB")
    table.mappings["okx|AAPL-USDT|spot"] = _map("okx", "AAPL-USDT", "asset:apple", base="AAPL")
    table.mappings["gate|AAPL_USDT|spot"] = _map("gate", "AAPL_USDT", "asset:apple", base="AAPL")
    listings = [
        _inst(venue="binance", venue_symbol="AAPLBUSDT", base_native="AAPLB", price_usd=Decimal("220")),
        _inst(venue="okx", venue_symbol="AAPL-USDT", base_native="AAPL", price_usd=Decimal("221")),
        _inst(venue="gate", venue_symbol="AAPL_USDT", base_native="AAPL", price_usd=Decimal("219.5")),
        _inst(venue="bybit", venue_symbol="AAPLUSDT", market_type=MarketType.SWAP, base_native="AAPL", price_usd=Decimal("220.4")),
    ]
    prop = propose_updates(table, listings)
    assert any(m.get("winner") == "asset:apple" and "asset:aapl-b" in (m.get("losers") or []) for m in prop.canonical_merges)
    # leftover bybit attaches to the winner; the AAPLB mapping is remapped onto apple
    leftover = [m for m in prop.new_canonical_mappings if m.venue == "bybit"]
    assert leftover and leftover[0].canonical_id == "asset:apple"
    remapped = [m for m in prop.new_canonical_mappings if m.venue == "binance" and m.canonical_id == "asset:apple"]
    assert remapped
    assert any("name_and_price_canonical_merge" in (m.evidence or []) for m in remapped)
    assert all(c.canonical_id != "listed:aapl" for c in prop.new_canonicals)
    table2 = prop.apply(table)
    assert table2.mappings["binance|AAPLBUSDT|spot"].canonical_id == "asset:apple"
    assert "AAPLB" in (table2.canonical["asset:apple"].aliases or [])


def test_single_venue_leftover_attaches_to_existing_but_does_not_create():
    table = TokenTable()
    table.canonical["asset:apple"] = CanonicalInstrument(
        canonical_id="asset:apple",
        display_name="Apple",
        kind="crypto_asset",
        aliases=["AAPL"],
        status=TokenStatus.ACTIVE,
        volume_30d_avg_usd=Decimal("1000000"),
    )
    table.mappings["okx|AAPL-USDT|spot"] = _map("okx", "AAPL-USDT", "asset:apple", base="AAPL")
    # single Bitget leftover, close price — attach, no new listed:
    listings = [
        _inst(venue="okx", venue_symbol="AAPL-USDT", base_native="AAPL", price_usd=Decimal("220")),
        _inst(venue="bitget", venue_symbol="rAAPLUSDT", base_native="rAAPL", price_usd=Decimal("221")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 1
    assert prop.new_canonicals == []
    assert prop.new_canonical_mappings[0].canonical_id == "asset:apple"
    assert prop.new_canonical_mappings[0].venue == "bitget"

    # Bitget-only rStocks with no existing canonical must not create listed:raapl / listed:aapl
    prop2 = propose_updates(TokenTable(), [
        _inst(venue="bitget", venue_symbol="rNVDAUSDT", base_native="rNVDA", price_usd=Decimal("140")),
        _inst(venue="bitget", venue_symbol="rNVDAUSDT", market_type=MarketType.SWAP, base_native="rNVDA", price_usd=Decimal("141")),
    ])
    assert prop2.name_and_price_proximity == 0
    assert prop2.new_canonicals == []
    assert prop2.new_canonical_mappings == []
    assert prop2.review_items == []
    assert prop2.ignored_unmapped == 2


def test_band_is_relative_to_group_median_at_5_percent():
    close = [
        _inst(venue="okx", venue_symbol="FOO-USDT", base_native="FOO", price_usd=Decimal("100")),
        _inst(venue="gate", venue_symbol="FOO_USDT", base_native="FOO", price_usd=Decimal("109")),
    ]
    prop = propose_updates(TokenTable(), close)
    assert prop.name_and_price_proximity == 2
    assert prop.new_canonicals[0].canonical_id == "listed:foo"

    # Exclusive 5% vs median for two points: (high-low)/(high+low) < 0.05
    # r = high/low, (r-1)/(r+1) < 0.05 => r < 1.105263. So 100 and 110.6 fail.
    # 100 and 110, median 105, |100-105|/105≈4.76% — still inside 5%.
    far = [
        _inst(venue="okx", venue_symbol="BAR-USDT", base_native="BAR", price_usd=Decimal("100")),
        _inst(venue="gate", venue_symbol="BAR_USDT", base_native="BAR", price_usd=Decimal("110.6")),
    ]
    prop = propose_updates(TokenTable(), far)
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonicals == []
    assert len(prop.review_items) == 2


def test_missing_venue_price_does_not_join_auto_group():
    table = TokenTable()
    listings = [
        _inst(venue="okx", venue_symbol="XAU-USDT", base_native="XAU", price_usd=Decimal("2650")),
        _inst(venue="bybit", venue_symbol="XAUUSDT", base_native="XAU", price_usd=Decimal("2660")),
        _inst(venue="gate", venue_symbol="XAU_USDT", base_native="XAU"),
        _inst(venue="kraken", venue_symbol="XAUUSD", base_native="XAU", quote_native="EUR", price_usd=Decimal("2400")),
    ]
    prop = propose_updates(table, listings)
    mapped = {m.venue: m.canonical_id for m in prop.new_canonical_mappings}
    assert mapped == {"okx": "listed:xau", "bybit": "listed:xau"}
    review_venues = {i["venue"] for i in prop.review_items}
    assert review_venues == {"gate", "kraken"}
    ev = " ".join(" ".join(i["evidence"]) for i in prop.review_items)
    assert "name_and_price_no_venue_price" in ev


def test_same_name_two_price_clusters_go_to_review():
    table = TokenTable()
    listings = [
        _inst(venue="okx", venue_symbol="META-USDT", base_native="META", price_usd=Decimal("10")),
        _inst(venue="gate", venue_symbol="META_USDT", base_native="META", price_usd=Decimal("10.1")),
        _inst(venue="bybit", venue_symbol="METAUSDT", base_native="META", price_usd=Decimal("500")),
        _inst(venue="binance", venue_symbol="METAUSDT", base_native="META", price_usd=Decimal("505")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonicals == []
    assert prop.new_canonical_mappings == []
    assert len(prop.review_items) == 4
    ev = " ".join(" ".join(i["evidence"]) for i in prop.review_items)
    assert "name_and_price_ambiguous" in ev


def test_one_tight_cluster_auto_creates_outliers_go_to_review():
    table = TokenTable()
    listings = [
        _inst(venue="okx", venue_symbol="QQQ-USDT", base_native="QQQ", price_usd=Decimal("500")),
        _inst(venue="gate", venue_symbol="QQQ_USDT", base_native="QQQ", price_usd=Decimal("505")),
        _inst(venue="bybit", venue_symbol="QQQUSDT", base_native="QQQ", price_usd=Decimal("800")),
    ]
    prop = propose_updates(table, listings)
    # 500 vs 505 is 1% of median — inside 5%. 800 is outside.
    assert prop.name_and_price_proximity == 2
    assert {m.venue for m in prop.new_canonical_mappings} == {"okx", "gate"}
    assert prop.new_canonicals[0].canonical_id == "listed:qqq"
    assert len(prop.review_items) == 1
    assert prop.review_items[0]["venue"] == "bybit"
    ev = " ".join(prop.review_items[0]["evidence"])
    assert "name_and_price_outside_band" in ev


def test_does_not_attach_unpriced_single_leftover_to_coingecko_row_or_create_listed():
    table = _table_with_btc_eth()
    listings = [_inst(price_usd=Decimal("101000"))]
    markets = {"bitcoin": {"current_price": "100000", "symbol": "btc", "name": "Bitcoin"}}
    prop = propose_updates(table, listings, markets_meta=markets)
    # Name matches asset:bitcoin, but that row has no official mapped-venue price
    # this run, and CoinGecko markets_meta must not be used. Do not create listed:btc.
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonicals == []
    assert all(m.canonical_id != "listed:btc" for m in prop.new_canonical_mappings)
    assert prop.new_canonical_mappings == []
    assert len(prop.review_items) == 1


def test_reuses_existing_listed_canonical_when_price_is_close():
    table = TokenTable()
    table.canonical["listed:xau"] = CanonicalInstrument(
        canonical_id="listed:xau",
        display_name="XAU",
        kind="crypto_asset",
        aliases=["XAU"],
    )
    table.mappings["okx|XAU-USDT|spot"] = _map("okx", "XAU-USDT", "listed:xau", base="XAU")
    listings = [
        _inst(venue="okx", venue_symbol="XAU-USDT", base_native="XAU", price_usd=Decimal("2650")),
        _inst(venue="bybit", venue_symbol="XAUUSDT", base_native="XAU", price_usd=Decimal("2660")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 1
    assert prop.new_canonicals == []
    assert prop.new_canonical_mappings[0].canonical_id == "listed:xau"
    assert prop.new_canonical_mappings[0].venue == "bybit"


def test_unpriced_unique_name_stays_ignored():
    table = TokenTable()
    prop = propose_updates(table, [_inst(base_native="FOO", venue_symbol="FOO-USDT")])
    assert prop.name_and_price_proximity == 0
    assert prop.new_canonicals == []
    assert prop.review_items == []
    assert prop.ignored_unmapped == 1


def test_dated_futures_still_excluded_from_name_price_path():
    table = TokenTable()
    listings = [
        VenueInstrument(
            venue="okx",
            venue_symbol="BTC-USD-240329",
            market_type=MarketType.FUTURE,
            base_native="BTC",
            quote_native="USD",
            price_usd=Decimal("100000"),
        ),
        _inst(venue="gate", venue_symbol="BTC_USDT", base_native="BTC", price_usd=Decimal("100000")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 0
    assert all(m.market_type != MarketType.FUTURE for m in prop.new_canonical_mappings)
    assert prop.new_canonicals == []


def test_onchain_attaches_to_existing_but_does_not_create():
    table = TokenTable()
    table.canonical["asset:apple"] = CanonicalInstrument(
        canonical_id="asset:apple",
        display_name="Apple",
        kind="crypto_asset",
        aliases=["AAPL"],
        status=TokenStatus.ACTIVE,
        volume_30d_avg_usd=Decimal("1000000"),
    )
    table.mappings["okx|AAPL-USDT|spot"] = _map("okx", "AAPL-USDT", "asset:apple", base="AAPL")
    listings = [
        _inst(venue="okx", venue_symbol="AAPL-USDT", base_native="AAPL", price_usd=Decimal("220")),
        _inst(
            venue="uniswap",
            venue_symbol="AAPL/USDC@ethereum",
            base_native="AAPL",
            quote_native="USDC",
            chain="ethereum",
            contract="0x0000000000000000000000000000000000000001",
            price_usd=Decimal("221"),
        ),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 1
    assert prop.new_canonical_mappings[0].venue == "uniswap"
    assert prop.new_canonical_mappings[0].canonical_id == "asset:apple"
    assert prop.new_canonicals == []

    # On-chain alone still must not create a listed: token, even with a gecko id.
    prop2 = propose_updates(TokenTable(), [
        VenueInstrument(
            venue="uniswap",
            venue_symbol="PEPE/USDC",
            market_type=MarketType.SPOT,
            base_native="PEPE",
            quote_native="USDC",
            chain="ethereum",
            contract="0x0000000000000000000000000000000000000001",
            coingecko_id="pepe",
            price_usd=Decimal("0.01"),
        )
    ])
    assert prop2.new_canonicals == []
    assert prop2.new_canonical_mappings == []


def test_share_class_hyphen_and_dot_match_when_prices_confirm():
    table = TokenTable()
    listings = [
        _inst(venue="okx", venue_symbol="BRK-B-USDT", base_native="BRK-B", price_usd=Decimal("400")),
        _inst(venue="gate", venue_symbol="BRK.B_USDT", base_native="BRK.B", price_usd=Decimal("401")),
        _inst(venue="bybit", venue_symbol="BRKBUSDT", base_native="BRKB", price_usd=Decimal("402")),
    ]
    prop = propose_updates(table, listings)
    assert prop.name_and_price_proximity == 3
    assert prop.new_canonicals[0].canonical_id == "listed:brkb"


def test_attach_venue_listing_prices_uses_official_last_not_other_quotes():
    listings = [
        _inst(venue="okx", venue_symbol="XAU-USDT", base_native="XAU"),
        _inst(venue="okx", venue_symbol="XAU-EUR", base_native="XAU", quote_native="EUR"),
        _inst(venue="bybit", venue_symbol="XAUUSDT", base_native="XAU", price_usd=Decimal("1")),
    ]
    quotes = [
        quote_from_parts(
            venue="okx",
            venue_symbol="XAU-USDT",
            market_type=MarketType.SPOT,
            base_native="XAU",
            quote_native="USDT",
            last="2650",
            mark="2651",
        ),
        quote_from_parts(
            venue="okx",
            venue_symbol="XAU-EUR",
            market_type=MarketType.SPOT,
            base_native="XAU",
            quote_native="EUR",
            last="2400",
        ),
        quote_from_parts(
            venue="bybit",
            venue_symbol="XAUUSDT",
            market_type=MarketType.SPOT,
            base_native="XAU",
            quote_native="USDT",
            last="2700",
        ),
    ]
    n = attach_venue_listing_prices(listings, quotes)
    assert n == 1
    assert listings[0].price_usd == Decimal("2650")
    assert official_quote_usd_price(quotes[0]) == Decimal("2650")
    assert listings[1].price_usd is None
    assert listings[2].price_usd == Decimal("1")
    assert official_quote_usd_price(quotes[1]) is None
