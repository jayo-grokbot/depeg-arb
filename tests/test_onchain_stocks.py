from datetime import date

import pytest
from decimal import Decimal
from pathlib import Path

from depeg_arb.mapping import onchain_subset
from depeg_arb.mapping.history import complete_window
from depeg_arb.mapping.onchain_stocks import (
    DEFAULT_STOCK_VOLUME_FLOOR_USD,
    DEFAULT_STOCK_VOLUME_WINDOW_DAYS,
    ONCHAIN_STOCK_SOURCE,
    apply_onchain_stock_product_lines,
    allowed_quotes_for_line,
    load_catalog,
    normalize_stock_quote,
    restore_underlying,
    select_pools_by_quote,
    unique_price_match,
)
from depeg_arb.mapping.onchain_subset import (
    ALLOWED_ONCHAIN_CHAINS,
    CHAIN_TO_GT_NETWORK,
    ONCHAIN_ALLOWED_QUOTES,
    UNISWAP_CHAINS,
    apply_onchain_subset,
    venue_supported_chains,
)
from depeg_arb.mapping.table import TokenTable
from depeg_arb.models import (
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    VenueInstrument,
    normalize_address,
)


ETH_USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
ETH_USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
ETH_WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
RH_USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
AAPLON_ETH = "0x14c3abf95cb9c93a8b82c1cdcb76d72cb87b2d4c"
AAPLON_POOL_USDC = "0xaaaa000000000000000000000000000000000001"
AAPLON_POOL_USDT = "0xaaaa000000000000000000000000000000000002"
ANT_RH = "0xbbb6c29bcc3a1028a2b54310df73f4f7a3bcb373"
ANT_POOL = "0xd4eb21209c4d6093f80b5b84f5c45cc093ea14a3"


def _days(value: str, n=10, today=None, missing=0):
    window = complete_window(n, today=today)
    keep = window if not missing else window[missing:]
    return {d: Decimal(value) for d in keep}


def _pool(pair, *, quote_sym, token_addr, quote_addr, dex="uniswap", liq=2_000_000, vol=500_000,
          token_sym="AAPLon", price_usd="180", token_is_base=True):
    token = {"address": token_addr, "symbol": token_sym}
    quote = {"address": quote_addr, "symbol": quote_sym}
    base, qt = (token, quote) if token_is_base else (quote, token)
    return {
        "pairAddress": pair,
        "dexId": dex,
        "liquidity": {"usd": liq},
        "volume": {"h24": vol},
        "priceUsd": price_usd,
        "priceNative": "1",
        "baseToken": base,
        "quoteToken": qt,
        "chainId": "ethereum",
    }


def _aapl_table(*, price="180", listed=False):
    t = TokenTable()
    cid = "listed:aapl" if listed else "asset:apple"
    t.canonical[cid] = CanonicalInstrument(
        canonical_id=cid,
        display_name="Apple",
        kind="tokenized_equity",
        aliases=["AAPL"],
        equity_ticker="AAPL",
    )
    t.mappings["okx|AAPL-USDT|spot"] = MappingRecord(
        venue="okx",
        venue_symbol="AAPL-USDT",
        market_type=MarketType.SPOT,
        canonical_id=cid,
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDT",
        base_native="AAPL",
    )
    inst = VenueInstrument(
        venue="okx",
        venue_symbol="AAPL-USDT",
        market_type=MarketType.SPOT,
        base_native="AAPL",
        quote_native="USDT",
        price_usd=Decimal(price),
    )
    return t, inst, cid


def _aaplon_entry(chain="ethereum", contract=AAPLON_ETH):
    return {
        "line": "ondo",
        "symbol": "AAPLon",
        "name": "Apple (Ondo Tokenized)",
        "underlying_name": "Apple",
        "underlying_ticker": "AAPL",
        "chain": chain,
        "contract": contract,
        "isin": "US0378331005",
        "venue": "uniswap",
    }


def test_restore_ondo_strips_on_only_in_catalog():
    assert restore_underlying("ondo", "AAPLON", in_official_catalog=True) == "AAPL"
    assert restore_underlying("ondo", "AAPLon", underlying_ticker="AAPL") == "AAPL"
    assert restore_underlying("ondo", "ANTon", underlying_ticker="ANT") == "ANT"
    # Official ticker wins over a naive strip (ONon → ON Semiconductor).
    assert restore_underlying("ondo", "ONon", underlying_ticker="ON") == "ON"


def test_restore_never_strips_ondo_or_usdy():
    assert restore_underlying("ondo", "ONDO", in_official_catalog=True) == "ONDO"
    assert restore_underlying("ondo", "USDY", in_official_catalog=True) == "USDY"
    assert restore_underlying("ondo", "USDon", underlying_ticker="USDON") == "USDON"
    assert restore_underlying(None, "ONDO", in_official_catalog=False) == "ONDO"


def test_restore_xstocks_and_bstocks_and_robinhood():
    assert restore_underlying("xstocks", "AAPLx", in_official_catalog=True) == "AAPL"
    assert restore_underlying("xstocks", "SPCXx", in_official_catalog=True) == "SPCX"
    assert restore_underlying("xstocks", "TSLAX", underlying_ticker="TSLA") == "TSLA"
    assert restore_underlying("bstocks", "AAPLB", in_official_catalog=True) == "AAPL"
    assert restore_underlying("robinhood", "NVDA", in_official_catalog=True) == "NVDA"
    assert restore_underlying("robinhood", "ANT", underlying_ticker="ANT") == "ANT"
    assert restore_underlying("robinhood", "SPCX") == "SPCX"
    # AVAX is not an official xStock; without catalog membership we do not strip.
    assert restore_underlying("xstocks", "AVAX", in_official_catalog=False) == "AVAX"


def test_frozen_catalog_has_four_lines_and_anthropic_names():
    cat = load_catalog()
    tokens = cat["tokens"]
    lines = {t["line"] for t in tokens}
    assert lines == {"ondo", "xstocks", "bstocks", "robinhood"}
    anton = [t for t in tokens if t["line"] == "ondo" and t["symbol"] == "ANTon"]
    assert anton
    assert all(t["underlying_ticker"] == "ANT" and "Anthropic" in (t["underlying_name"] or t["name"]) for t in anton)
    rh_ant = [t for t in tokens if t["line"] == "robinhood" and t["symbol"] == "ANT"]
    assert len(rh_ant) == 1
    assert "Anthropic" in rh_ant[0]["name"] or "Anthropic" in rh_ant[0]["underlying_name"]
    assert rh_ant[0]["chain"] == "robinhood"
    antx = [t for t in tokens if t["line"] == "xstocks" and t["symbol"] == "ANTx"]
    assert antx and antx[0]["underlying_ticker"] == "ANT" and "Anthropic" in (antx[0]["underlying_name"] or antx[0]["name"])
    antb = [t for t in tokens if t["line"] == "bstocks" and t["symbol"] == "ANTB"]
    assert antb and antb[0]["underlying_ticker"] == "ANT"
    # Protocol / commodity tokens stay out.
    syms = {(t["line"], t["symbol"].upper()) for t in tokens}
    assert ("ondo", "ONDO") not in syms
    assert ("ondo", "USDY") not in syms
    assert ("ondo", "USDON") not in syms
    assert ("robinhood", "GLD") not in syms


def test_quotes_usdg_only_for_robinhood_usdt_usdc_for_others():
    assert allowed_quotes_for_line("robinhood") == frozenset({"USDG"})
    for line in ("ondo", "xstocks", "bstocks"):
        assert allowed_quotes_for_line(line) == frozenset({"USDT", "USDC"})
    assert normalize_stock_quote("usd₮", {"USDT", "USDC"}) == "USDT"
    assert normalize_stock_quote("USDG", {"USDG"}) == "USDG"
    assert normalize_stock_quote("USDG", {"USDT", "USDC"}) is None
    assert normalize_stock_quote("WETH", {"USDT", "USDC"}) is None


def test_pool_selection_usdt_and_usdc_best_per_quote_skips_weth():
    token = AAPLON_ETH
    pairs = [
        _pool("0xusdc-deep", quote_sym="USDC", token_addr=token, quote_addr=ETH_USDC, liq=5_000_000, vol=10),
        _pool("0xusdc-shallow", quote_sym="USDC", token_addr=token, quote_addr=ETH_USDC, liq=100, vol=9_000_000),
        _pool("0xusdt", quote_sym="USDT", token_addr=token, quote_addr=ETH_USDT, liq=1_000_000, vol=50),
        _pool("0xweth", quote_sym="WETH", token_addr=token, quote_addr=ETH_WETH, liq=99_000_000, vol=99_000_000),
        _pool("0xaero", quote_sym="USDC", token_addr=token, quote_addr=ETH_USDC, dex="aerodrome", liq=80_000_000, vol=80_000_000),
    ]
    chosen = select_pools_by_quote(pairs, line="ondo", token_address=token, chain="ethereum", venue="uniswap")
    quotes = {p["_quote"]: p["pairAddress"] for p in chosen}
    assert quotes == {"USDC": "0xusdc-deep", "USDT": "0xusdt"}


def test_pool_selection_robinhood_usdg_only_and_skip_when_no_stable():
    token = ANT_RH
    usdg = _pool(ANT_POOL, quote_sym="USDG", token_addr=token, quote_addr=RH_USDG, dex="uniswap", token_sym="ANT")
    usdg["chainId"] = "robinhood"
    deeper = _pool("0xother", quote_sym="USDG", token_addr=token, quote_addr=RH_USDG, dex="uniswap", liq=9_000_000, token_sym="ANT")
    usdt = _pool("0xusdt", quote_sym="USDT", token_addr=token, quote_addr=ETH_USDT, dex="uniswap", liq=99_000_000, token_sym="ANT")
    chosen = select_pools_by_quote([usdt, usdg, deeper], line="robinhood", token_address=token, chain="robinhood", venue="uniswap")
    assert len(chosen) == 1
    assert chosen[0]["_quote"] == "USDG"
    assert chosen[0]["pairAddress"] == "0xother"
    weth_only = [_pool("0xweth", quote_sym="WETH", token_addr=token, quote_addr=ETH_WETH, token_sym="ANT")]
    assert select_pools_by_quote(weth_only, line="robinhood", token_address=token, chain="robinhood", venue="uniswap") == []


def test_volume_floor_10k_ten_days_missing_omitted():
    assert DEFAULT_STOCK_VOLUME_FLOOR_USD == Decimal("10000")
    assert DEFAULT_STOCK_VOLUME_WINDOW_DAYS == 10
    table, inst, cid = _aapl_table()
    entry = _aaplon_entry()
    pools = {("ethereum", AAPLON_ETH, "uniswap"): [
        _pool(AAPLON_POOL_USDC, quote_sym="USDC", token_addr=AAPLON_ETH, quote_addr=ETH_USDC)
    ]}
    today = date(2026, 11, 30)
    # 5 days of 15k (missing omitted) still averages 15k > 10k → insert.
    vols = {("ethereum", AAPLON_POOL_USDC): _days("15000", n=10, today=today, missing=5)}
    volume_calls = []

    def daily(chain, pool_address, window_days=10):
        volume_calls.append((chain, pool_address, window_days))
        return vols.get((chain, pool_address), {})

    summary = apply_onchain_stock_product_lines(
        table,
        catalog=[entry],
        listings=[inst],
        find_pools=lambda chain, address, venue: pools.get((chain, address, venue), []),
        daily_volumes=daily,
        today=today,
    )
    assert summary.inserted == 1
    assert summary.volume_checked == 1
    recs = [r for r in table.mappings.values() if r.source == ONCHAIN_STOCK_SOURCE]
    assert recs and recs[0].venue_symbol == "AAPLon/USDC@ethereum"
    assert recs[0].pair_address == AAPLON_POOL_USDC
    # Exactly 10,000 is not strictly greater.
    table2, inst2, _ = _aapl_table()
    vols2 = {("ethereum", AAPLON_POOL_USDC): _days("10000", n=10, today=today)}
    summary2 = apply_onchain_stock_product_lines(
        table2,
        catalog=[entry],
        listings=[inst2],
        find_pools=lambda chain, address, venue: pools.get((chain, address, venue), []),
        daily_volumes=lambda chain, pool_address, window_days=10: vols2.get((chain, pool_address), {}),
        today=today,
    )
    assert summary2.inserted == 0
    assert summary2.skipped_below_floor == 1


def test_volume_not_fetched_until_unique_match():
    table, inst, _ = _aapl_table(price="180")
    # Name matches Apple, but price is way off the 5% band.
    entry = _aaplon_entry()
    pools = {("ethereum", AAPLON_ETH, "uniswap"): [
        _pool(AAPLON_POOL_USDC, quote_sym="USDC", token_addr=AAPLON_ETH, quote_addr=ETH_USDC, price_usd="10")
    ]}
    calls = []

    def daily(chain, pool_address, window_days=10):
        calls.append(pool_address)
        return _days("1000000")

    summary = apply_onchain_stock_product_lines(
        table,
        catalog=[entry],
        listings=[inst],
        find_pools=lambda chain, address, venue: pools.get((chain, address, venue), []),
        daily_volumes=daily,
    )
    assert summary.inserted == 0
    assert summary.skipped_no_unique_match == 1
    assert calls == []

    # No stable pool: also no volume fetch.
    summary2 = apply_onchain_stock_product_lines(
        table,
        catalog=[entry],
        listings=[inst],
        find_pools=lambda **kw: [_pool("0xweth", quote_sym="WETH", token_addr=AAPLON_ETH, quote_addr=ETH_WETH)],
        daily_volumes=daily,
    )
    assert summary2.skipped_no_pool == 1
    assert calls == []


def test_unique_5pct_match_zero_and_multiple_discard():
    table, inst, cid = _aapl_table(price="180")
    entry = _aaplon_entry()
    prices = {cid: [Decimal("180")]}
    # Unique close price.
    tok, reason = unique_price_match(entry, table, Decimal("181"), prices)
    assert tok is not None and tok.canonical_id == cid
    assert reason == "unique_name_price_match"
    # Exactly 5% is not strictly inside the band (dev < 5%).
    tok2, reason2 = unique_price_match(entry, table, Decimal("189"), prices)  # 5% exactly
    assert tok2 is None and reason2 == "no_price_match"
    # Just inside 5%.
    tok3, reason3 = unique_price_match(entry, table, Decimal("188.99"), prices)
    assert tok3 is not None
    # Zero name matches.
    other = {
        "line": "ondo",
        "symbol": "NVDAon",
        "name": "NVIDIA (Ondo Tokenized)",
        "underlying_name": "NVIDIA",
        "underlying_ticker": "NVDA",
        "chain": "ethereum",
        "contract": "0x1111111111111111111111111111111111111111",
        "venue": "uniswap",
    }
    tok4, reason4 = unique_price_match(other, table, Decimal("180"), prices)
    assert tok4 is None and reason4 == "no_name_match"
    # Two Apple-like candidates both in band → discard.
    table.canonical["listed:apple-inc"] = CanonicalInstrument(
        canonical_id="listed:apple-inc",
        display_name="Apple Inc",
        kind="tokenized_equity",
        aliases=["AAPL"],
        equity_ticker="AAPL",
    )
    prices["listed:apple-inc"] = [Decimal("180")]
    tok5, reason5 = unique_price_match(entry, table, Decimal("180"), prices)
    assert tok5 is None and reason5 == "multiple_price_matches"


def test_robinhood_ant_matches_anthropic_not_ant_crypto():
    table = TokenTable()
    table.canonical["asset:aragon"] = CanonicalInstrument(
        canonical_id="asset:aragon",
        display_name="Aragon",
        kind="crypto_asset",
        aliases=["ANT"],
    )
    table.canonical["listed:anthropic"] = CanonicalInstrument(
        canonical_id="listed:anthropic",
        display_name="Anthropic",
        kind="tokenized_equity",
        aliases=["ANT"],
        equity_ticker="ANT",
    )
    table.mappings["okx|ANT-USDT|spot"] = MappingRecord(
        venue="okx",
        venue_symbol="ANT-USDT",
        market_type=MarketType.SPOT,
        canonical_id="listed:anthropic",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDT",
        base_native="ANT",
    )
    # Crypto ANT is also name-collision on ticker, but priced far away.
    table.mappings["binance|ANTUSDT|spot"] = MappingRecord(
        venue="binance",
        venue_symbol="ANTUSDT",
        market_type=MarketType.SPOT,
        canonical_id="asset:aragon",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDT",
        base_native="ANT",
    )
    listings = [
        VenueInstrument(venue="okx", venue_symbol="ANT-USDT", market_type=MarketType.SPOT, base_native="ANT", quote_native="USDT", price_usd=Decimal("80")),
        VenueInstrument(venue="binance", venue_symbol="ANTUSDT", market_type=MarketType.SPOT, base_native="ANT", quote_native="USDT", price_usd=Decimal("0.5")),
    ]
    entry = {
        "line": "robinhood",
        "symbol": "ANT",
        "name": "Anthropic, PBC Class A Common Stock • Robinhood Token",
        "underlying_name": "Anthropic, PBC Class A Common Stock",
        "underlying_ticker": "ANT",
        "chain": "robinhood",
        "contract": ANT_RH,
        "venue": "uniswap",
    }
    pool = _pool(ANT_POOL, quote_sym="USDG", token_addr=ANT_RH, quote_addr=RH_USDG, token_sym="ANT", price_usd="80.5")
    pool["chainId"] = "robinhood"
    summary = apply_onchain_stock_product_lines(
        table,
        catalog=[entry],
        listings=listings,
        find_pools=lambda **kw: [pool],
        daily_volumes=lambda **kw: _days("100000"),
    )
    assert summary.inserted == 1
    rec = [r for r in table.mappings.values() if r.source == ONCHAIN_STOCK_SOURCE][0]
    assert rec.canonical_id == "listed:anthropic"
    assert rec.venue_symbol == "ANT/USDG@robinhood"
    assert rec.chain == "robinhood"
    assert rec.quote == "USDG"
    assert rec.pair_address == ANT_POOL


def test_dedup_chain_contract_quote_existing_usdc_does_not_block_usdt():
    table, inst, cid = _aapl_table()
    # Existing USDC row from the general on-chain subset (same contract).
    table.mappings["uniswap|AAPLon/USDC@ethereum|spot"] = MappingRecord(
        venue="uniswap",
        venue_symbol="AAPLon/USDC@ethereum",
        market_type=MarketType.SPOT,
        canonical_id=cid,
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        source="onchain_subset",
        quote="USDC",
        chain="ethereum",
        contract=AAPLON_ETH,
        pair_address="0xalreadyusdc",
    )
    entry = _aaplon_entry()
    pools = [
        _pool(AAPLON_POOL_USDC, quote_sym="USDC", token_addr=AAPLON_ETH, quote_addr=ETH_USDC, liq=5_000_000),
        _pool(AAPLON_POOL_USDT, quote_sym="USDT", token_addr=AAPLON_ETH, quote_addr=ETH_USDT, liq=1_000_000),
    ]
    summary = apply_onchain_stock_product_lines(
        table,
        catalog=[entry],
        listings=[inst],
        find_pools=lambda **kw: pools,
        daily_volumes=lambda **kw: _days("80000"),
    )
    assert summary.skipped_dedup == 1
    assert summary.inserted == 1
    # Existing USDC pair_address is untouched.
    existing = table.mappings["uniswap|AAPLon/USDC@ethereum|spot"]
    assert existing.pair_address == "0xalreadyusdc"
    inserted = [r for r in table.mappings.values() if r.source == ONCHAIN_STOCK_SOURCE]
    assert len(inserted) == 1
    assert inserted[0].quote == "USDT"
    assert inserted[0].pair_address == AAPLON_POOL_USDT
    # Contract attached if missing.
    assert any(c.address.lower() == AAPLON_ETH for c in table.canonical[cid].contracts)


def test_does_not_create_new_list_or_review_items():
    table = TokenTable()  # no Apple row at all
    entry = _aaplon_entry()
    inst_none = []
    summary = apply_onchain_stock_product_lines(
        table,
        catalog=[entry],
        listings=inst_none,
        find_pools=lambda **kw: [_pool(AAPLON_POOL_USDC, quote_sym="USDC", token_addr=AAPLON_ETH, quote_addr=ETH_USDC)],
        daily_volumes=lambda **kw: _days("80000"),
    )
    assert summary.inserted == 0
    assert summary.skipped_no_unique_match == 1
    assert table.canonical == {}
    assert all(r.venue != "uniswap" or r.source != ONCHAIN_STOCK_SOURCE for r in table.mappings.values())


def test_hook_is_before_apply_onchain_subset_in_pipeline():
    src = (Path(__file__).resolve().parents[1] / "depeg_arb" / "pipeline.py").read_text(encoding="utf-8")
    i = src.find("apply_onchain_stock_product_lines(")
    j = src.find("onchain_summary = apply_onchain_subset(")
    assert i != -1 and j != -1 and i < j


def test_subset_keeps_stock_rows_and_does_not_overwrite_pair():
    table, inst, cid = _aapl_table()
    # Make the token CEX-admitted with an ETH contract so subset would otherwise rewrite it.
    table.canonical[cid].contracts = [ContractId(chain="ethereum", address=AAPLON_ETH)]
    table.mappings["uniswap|AAPLon/USDC@ethereum|spot"] = MappingRecord(
        venue="uniswap",
        venue_symbol="AAPLon/USDC@ethereum",
        market_type=MarketType.SPOT,
        canonical_id=cid,
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        source=ONCHAIN_STOCK_SOURCE,
        quote="USDC",
        chain="ethereum",
        contract=AAPLON_ETH,
        pair_address="0xstockpool",
    )
    apply_onchain_subset(
        table,
        floor_usd=Decimal("100000"),
        window_days=10,
        find_pool=lambda chain, address, venue: {
            "pairAddress": "0xsubset-other",
            "dexId": "uniswap",
            "_quote": "USDC",
        },
        daily_volumes=lambda **kw: _days("900000"),
    )
    rec = table.mappings["uniswap|AAPLon/USDC@ethereum|spot"]
    assert rec.status == MappingStatus.ACTIVE
    assert rec.source == ONCHAIN_STOCK_SOURCE
    assert rec.pair_address == "0xstockpool"


def test_global_onchain_allowlists_unchanged():
    assert ALLOWED_ONCHAIN_CHAINS == ("ethereum", "solana", "bsc")
    assert ONCHAIN_ALLOWED_QUOTES == frozenset({"USDT", "USDC"})
    assert UNISWAP_CHAINS == ("ethereum", "bsc")
    assert venue_supported_chains("uniswap") == ("ethereum", "bsc")
    assert "robinhood" not in venue_supported_chains("uniswap")
    assert "robinhood" not in ALLOWED_ONCHAIN_CHAINS
    # Harmless GT network addition only.
    assert CHAIN_TO_GT_NETWORK.get("robinhood") == "robinhood"
    assert normalize_address("robinhood", "0xABC") == "0xabc"
    # Default general floor is still 50k / 10d.
    assert onchain_subset.DEFAULT_ONCHAIN_FLOOR_USD == Decimal("50000")
    assert onchain_subset.DEFAULT_ONCHAIN_WINDOW_DAYS == 10


def test_default_stock_floor_independent_of_general_onchain_config():
    from depeg_arb.config import AppConfig, load_config
    from textwrap import dedent
    import tempfile

    cfg = AppConfig()
    assert cfg.onchain_volume_floor_usd == 50_000.0
    assert cfg.onchain_stocks_volume_floor_usd == 10_000.0
    text = dedent(
        """
        timezone: Asia/Hong_Kong
        tokens_csv: data/tokens.csv
        mappings_csv: data/mappings.csv
        contracts_csv: data/contracts.csv
        """
    )
    # load_config needs a file — use example and ensure omitted onchain_stocks still defaults.
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    loaded = load_config(example)
    assert loaded.onchain_volume_floor_usd == 50_000.0
    assert loaded.onchain_stocks_volume_floor_usd == 10_000.0
    assert loaded.onchain_stocks_window_days == 10



def test_stock_module_records_and_replays_from_cache_without_network(tmp_path: Path):
    """DexScreener pools/prices (incl. Robinhood) and GT OHLCV live in the snapshot."""
    from depeg_arb.mapping.build_cache import open_record_cache, open_replay_cache

    rh_entry = {
        "line": "robinhood",
        "symbol": "AAPL",
        "name": "Apple",
        "underlying_name": "Apple",
        "underlying_ticker": "AAPL",
        "chain": "robinhood",
        "contract": "0xcccccccccccccccccccccccccccccccccccccccc",
        "venue": "uniswap",
    }
    rh_pool = _pool(
        "0xdddd000000000000000000000000000000000001",
        quote_sym="USDG",
        token_addr=rh_entry["contract"],
        quote_addr=RH_USDG,
        token_sym="AAPL",
        price_usd="180",
    )
    rh_pool["chainId"] = "robinhood"
    catalog = [_aaplon_entry(), rh_entry]
    usdc = _pool(AAPLON_POOL_USDC, quote_sym="USDC", token_addr=AAPLON_ETH, quote_addr=ETH_USDC)
    usdt = _pool(AAPLON_POOL_USDT, quote_sym="USDT", token_addr=AAPLON_ETH, quote_addr=ETH_USDT, liq=1_500_000)

    def find_pools(*, chain, address, venue):
        if chain == "robinhood":
            return [rh_pool]
        return [usdc, usdt]

    def daily_volumes(*, chain, pool_address, window_days=10):
        return _days("40000")

    table, inst, cid = _aapl_table()
    record = open_record_cache(tmp_path / "cache", snapshot_id="stock-rec")
    summary = apply_onchain_stock_product_lines(
        table,
        listings=[inst],
        catalog=catalog,
        find_pools=find_pools,
        daily_volumes=daily_volumes,
        fetch_cache=record,
    )
    # Ondo USDC+USDT plus Robinhood USDG.
    assert summary.inserted == 3
    assert record.has_onchain_stocks_index()
    pools = record.require_onchain_pools("ethereum", AAPLON_ETH, "uniswap")
    assert any(p.get("priceUsd") == "180" and p.get("pairAddress") == AAPLON_POOL_USDC for p in pools)
    assert any((p.get("baseToken") or {}).get("symbol") == "AAPLon" for p in pools)
    rh_cached = record.require_onchain_pools("robinhood", rh_entry["contract"], "uniswap")
    assert rh_cached[0]["priceUsd"] == "180"
    assert (rh_cached[0].get("baseToken") or {}).get("symbol") == "AAPL"
    assert record.require_onchain_ohlcv("ethereum", AAPLON_POOL_USDC)
    assert record.require_onchain_ohlcv("robinhood", rh_pool["pairAddress"])
    idx = record.require_onchain_stocks_index()
    assert idx["catalog_rows"] == 2
    assert any(p["chain"] == "robinhood" for p in idx["pools"])
    record.finish_record(source="unit-test")

    replay = open_replay_cache(tmp_path / "cache", snapshot_id="stock-rec")

    def boom_pools(**kw):
        raise AssertionError("find_pools should not run in --from-cache")

    def boom_vol(**kw):
        raise AssertionError("daily_volumes should not run in --from-cache")

    table2, inst2, _cid = _aapl_table()
    # Replay must use the snapshot alone: no injected fetchers, no network client.
    replay_summary = apply_onchain_stock_product_lines(
        table2,
        listings=[inst2],
        catalog=catalog,
        fetch_cache=replay,
        find_pools=boom_pools if False else None,
        daily_volumes=None,
    )
    assert replay_summary.inserted == 3
    stock = [m for m in table2.mappings.values() if m.source == ONCHAIN_STOCK_SOURCE]
    quotes = {(m.chain, m.quote) for m in stock}
    assert ("ethereum", "USDC") in quotes
    assert ("ethereum", "USDT") in quotes
    assert ("robinhood", "USDG") in quotes


def test_old_snapshot_without_stock_index_raises_mapping_cache_miss(tmp_path: Path):
    from depeg_arb.mapping.build_cache import MappingCacheMiss, open_record_cache, open_replay_cache

    cache = open_record_cache(tmp_path / "cache", snapshot_id="old-subset-only")
    # Looks like a pre-stock-module snapshot: general on-chain pools exist, no stocks index.
    cache.save_onchain_pools(
        "ethereum",
        AAPLON_ETH,
        "uniswap",
        [_pool(AAPLON_POOL_USDC, quote_sym="USDC", token_addr=AAPLON_ETH, quote_addr=ETH_USDC)],
    )
    cache.save_onchain_ohlcv("ethereum", AAPLON_POOL_USDC, _days("40000"), window_days=10)
    cache.finish_record(source="old")
    replay = open_replay_cache(tmp_path / "cache", snapshot_id="old-subset-only")
    assert "onchain_stocks" in replay.missing_categories(require_volume=True)
    table, inst, _cid = _aapl_table()
    with pytest.raises(MappingCacheMiss, match="onchain_stocks") as exc:
        apply_onchain_stock_product_lines(
            table,
            listings=[inst],
            catalog=[_aaplon_entry()],
            fetch_cache=replay,
        )
    assert "will not half-fetch" in str(exc.value)
    # Must not have inserted anything after the miss.
    assert not any(m.source == ONCHAIN_STOCK_SOURCE for m in table.mappings.values())
