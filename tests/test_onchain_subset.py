from datetime import date, timedelta
from decimal import Decimal

from depeg_arb.mapping.onchain_subset import (
    ONCHAIN_VENUES,
    all_quote_pools,
    apply_onchain_subset,
    best_pools_by_quote,
    is_cex_perp_admitted,
    normalize_onchain_quote,
    parse_gt_ohlcv_daily_volumes,
    venue_supported_chains,
)
from depeg_arb.mapping.table import TokenTable
from depeg_arb.mapping.updater import propose_updates
from depeg_arb.mapping.history import complete_window
from depeg_arb.models import (
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    TokenStatus,
    VenueInstrument,
)


ETH_LINK = "0x514910771af9ca656af840dff83e8264ecf986ca"
BSC_LINK = "0xbbbb000000000000000000000000000000000001"
ARB_LINK = "0xaaaa000000000000000000000000000000000001"
SOL_LINK = "Linkmint111111111111111111111111111111111"
ETH_USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
ETH_USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
ETH_WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"


def _cex_table(*, active=True, meme=False, with_eth=True, with_sol=False, with_bsc=False, with_arb=False):
    t = TokenTable()
    contracts = []
    if with_eth:
        contracts.append(ContractId(chain="ethereum", address=ETH_LINK))
    if with_bsc:
        contracts.append(ContractId(chain="bsc", address=BSC_LINK))
    if with_sol:
        contracts.append(ContractId(chain="solana", address=SOL_LINK))
    if with_arb:
        contracts.append(ContractId(chain="arbitrum", address=ARB_LINK))
    t.canonical["asset:link"] = CanonicalInstrument(
        canonical_id="asset:link",
        display_name="Chainlink",
        kind="crypto_asset",
        coingecko_id="chainlink",
        aliases=["LINK"],
        status=TokenStatus.ACTIVE if active else TokenStatus.BELOW_VOLUME_FLOOR,
        is_meme=meme,
        contracts=contracts,
    )
    t.mappings["okx|LINK-USDT|spot"] = MappingRecord(
        venue="okx",
        venue_symbol="LINK-USDT",
        market_type=MarketType.SPOT,
        canonical_id="asset:link",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDT",
        base_native="LINK",
    )
    return t


def _days(value: str, n=10, today=None):
    window = complete_window(n, today=today)
    return {d: Decimal(value) for d in window}


def test_uniswap_listing_alone_does_not_create_canonical():
    table = TokenTable()
    listings = [
        VenueInstrument(
            venue="uniswap",
            venue_symbol="PEPE/USDC",
            market_type=MarketType.SPOT,
            base_native="PEPE",
            quote_native="USDC",
            chain="ethereum",
            contract="0x0000000000000000000000000000000000000001",
            coingecko_id="pepe",
        )
    ]
    prop = propose_updates(table, listings, markets_meta={"pepe": {"name": "Pepe", "symbol": "pepe"}})
    assert prop.new_canonicals == []
    assert prop.new_canonical_mappings == []


def test_parse_gt_ohlcv_drops_today_and_reads_usd_volume():
    # 2026-11-28 00:00 UTC and 2026-11-29 00:00 UTC
    payload = {
        "data": {
            "attributes": {
                "ohlcv_list": [
                    [1795824000, 1, 1, 1, 1, 800000],  # 2026-11-28 00:00 UTC
                    [1795910400, 1, 1, 1, 1, 999999],  # 2026-11-29 00:00 UTC (today, excluded)
                ]
            }
        }
    }
    days = parse_gt_ohlcv_daily_volumes(payload, today=date(2026, 11, 29), window_days=30)
    assert date(2026, 11, 28) in days
    assert date(2026, 11, 29) not in days
    assert days[date(2026, 11, 28)] == Decimal("800000")


def test_onchain_mapping_added_only_when_cex_admitted_and_10d_above_floor():
    table = _cex_table()
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "uniswap"): {"pairAddress": "0xpool", "dexId": "uniswap"}}
    vols = {("ethereum", "0xpool"): _days("900000")}
    summary = apply_onchain_subset(
        table,
        floor_usd=Decimal("100000"),
        window_days=10,
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: vols.get((chain, pool_address), {}),
    )
    assert summary.admitted_cex_perp == 1
    assert summary.uniswap_active == 1
    recs = [r for r in table.mappings.values() if r.venue == "uniswap"]
    assert len(recs) == 1
    assert recs[0].status == MappingStatus.ACTIVE
    assert recs[0].canonical_id == "asset:link"
    assert recs[0].contract.endswith("f986ca") or recs[0].contract.lower().endswith("f986ca")


def test_cex_admitted_but_below_onchain_floor_gets_no_active_mapping():
    table = _cex_table()
    # leftover seed mapping should be inactivated
    table.mappings["uniswap|LINK/USD|spot"] = MappingRecord(
        venue="uniswap",
        venue_symbol="LINK/USD",
        market_type=MarketType.SPOT,
        canonical_id="asset:link",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        chain="ethereum",
        contract="0x514910771af9ca656af840dff83e8264ecf986ca",
    )
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "uniswap"): {"pairAddress": "0xpool", "dexId": "uniswap"}}
    vols = {("ethereum", "0xpool"): _days("100")}  # well below 500k
    summary = apply_onchain_subset(
        table,
        floor_usd=Decimal("100000"),
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: vols.get((chain, pool_address), {}),
    )
    assert summary.skipped_below_floor >= 1
    rec = table.mappings["uniswap|LINK/USD|spot"]
    assert rec.status == MappingStatus.INACTIVE
    assert table.mapping_for(
        VenueInstrument(venue="uniswap", venue_symbol="LINK/USD", market_type=MarketType.SPOT, base_native="LINK", quote_native="USD")
    ) is None
    # CEX mapping stays
    assert table.mappings["okx|LINK-USDT|spot"].status == MappingStatus.ACTIVE


def test_meme_or_not_cex_admitted_never_gets_onchain_mapping():
    table = _cex_table(meme=True)
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "uniswap"): {"pairAddress": "0xpool", "dexId": "uniswap"}}
    vols = {("ethereum", "0xpool"): _days("9000000")}
    apply_onchain_subset(
        table,
        floor_usd=Decimal("100000"),
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: vols.get((chain, pool_address), {}),
    )
    assert not [r for r in table.mappings.values() if r.venue == "uniswap" and r.status == MappingStatus.ACTIVE]
    assert is_cex_perp_admitted(table, "asset:link") is False


def test_no_10d_history_does_not_use_24h_as_average():
    table = _cex_table()
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "uniswap"): {"pairAddress": "0xpool", "dexId": "uniswap"}}
    summary = apply_onchain_subset(
        table,
        floor_usd=Decimal("100000"),
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: {},  # no history
    )
    assert summary.skipped_no_history >= 1
    assert summary.uniswap_active == 0

def test_curve_and_pancakeswap_listings_alone_do_not_create_canonical():
    table = TokenTable()
    listings = [
        VenueInstrument(
            venue="curve",
            venue_symbol="CRV/USD",
            market_type=MarketType.SPOT,
            base_native="CRV",
            quote_native="USD",
            chain="ethereum",
            contract="0xd533a949740bb3306d119cc777fa900ba034cd52",
            coingecko_id="curve-dao-token",
        ),
        VenueInstrument(
            venue="pancakeswap",
            venue_symbol="CAKE/USD",
            market_type=MarketType.SPOT,
            base_native="CAKE",
            quote_native="USD",
            chain="bsc",
            contract="0x0e09fabb73bd3ade0a17ecc321fd13a19e81ce82",
            coingecko_id="pancakeswap-token",
        ),
    ]
    prop = propose_updates(table, listings, markets_meta={
        "curve-dao-token": {"name": "Curve DAO", "symbol": "crv"},
        "pancakeswap-token": {"name": "PancakeSwap", "symbol": "cake"},
    })
    assert prop.new_canonicals == []
    assert prop.new_canonical_mappings == []
    assert "curve" in ONCHAIN_VENUES and "pancakeswap" in ONCHAIN_VENUES


def test_curve_mapping_added_only_when_cex_admitted_and_10d_above_floor():
    table = _cex_table()
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "curve"): {"pairAddress": "0xcurvepool", "dexId": "curve"}}
    vols = {("ethereum", "0xcurvepool"): _days("900000")}
    summary = apply_onchain_subset(
        table,
        floor_usd=Decimal("100000"),
        window_days=10,
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: vols.get((chain, pool_address), {}),
    )
    assert summary.curve_active == 1
    recs = [r for r in table.mappings.values() if r.venue == "curve"]
    assert len(recs) == 1
    assert recs[0].status == MappingStatus.ACTIVE
    assert recs[0].canonical_id == "asset:link"



def _pool(pair, *, quote_sym, token_addr, quote_addr="0xquote", dex="uniswap", liq=2_000_000, vol=500_000, token_is_base=True, token_sym="LINK"):
    token = {"address": token_addr, "symbol": token_sym}
    quote = {"address": quote_addr, "symbol": quote_sym}
    base, qt = (token, quote) if token_is_base else (quote, token)
    return {
        "pairAddress": pair,
        "dexId": dex,
        "liquidity": {"usd": liq},
        "volume": {"h24": vol},
        "baseToken": base,
        "quoteToken": qt,
    }


def test_venue_supported_chains_matrix():
    assert venue_supported_chains("uniswap") == ("ethereum", "bsc")
    assert venue_supported_chains("raydium") == ("solana",)
    assert venue_supported_chains("curve") == ("ethereum", "bsc")
    assert venue_supported_chains("pancakeswap") == ("bsc", "ethereum", "solana")
    assert "solana" not in venue_supported_chains("uniswap")
    assert "solana" not in venue_supported_chains("curve")
    assert "ethereum" not in venue_supported_chains("raydium")
    assert "bsc" not in venue_supported_chains("raydium")
    # Config cannot add ignored chains such as Arbitrum.
    assert venue_supported_chains("uniswap", ["ethereum", "solana", "arbitrum", "base"]) == ("ethereum",)


def test_normalize_onchain_quote_accepts_usdt_usdc_variants():
    assert normalize_onchain_quote("usdt") == "USDT"
    assert normalize_onchain_quote("USDC") == "USDC"
    assert normalize_onchain_quote("USD₮") == "USDT"
    assert normalize_onchain_quote(" usd c ") == "USDC"
    for bad in ("WETH", "SOL", "BNB", "DAI", "USD1", "USDT0", "USDC.e", "ETH", None, ""):
        assert normalize_onchain_quote(bad) is None


def test_best_pools_by_quote_keeps_usdt_and_usdc_ignores_weth():
    token = ETH_LINK
    pairs = [
        _pool("0xweth", quote_sym="WETH", token_addr=token, quote_addr=ETH_WETH, liq=9_000_000, vol=9_000_000),
        _pool("0xusdt-thin", quote_sym="USDT", token_addr=token, quote_addr=ETH_USDT, liq=100_000, vol=50_000),
        _pool("0xusdt-deep", quote_sym="USDT", token_addr=token, quote_addr=ETH_USDT, liq=3_000_000, vol=200_000),
        _pool("0xusdc", quote_sym="USDC", token_addr=token, quote_addr=ETH_USDC, liq=1_000_000, vol=400_000),
        _pool("0xbnb", quote_sym="BNB", token_addr=token, quote_addr="0xbnb", liq=8_000_000, vol=8_000_000),
    ]
    chosen = best_pools_by_quote(pairs, dex_ids={"uniswap"}, token_address=token, chain="ethereum")
    addrs = {p["pairAddress"] for p in chosen}
    quotes = {p["_quote"] for p in chosen}
    assert addrs == {"0xusdt-deep", "0xusdc"}
    assert quotes == {"USDT", "USDC"}


def test_all_quote_pools_keeps_every_usdt_and_usdc_pool():
    token = ETH_LINK
    pairs = [
        _pool("0xweth", quote_sym="WETH", token_addr=token, quote_addr=ETH_WETH, liq=9_000_000, vol=9_000_000),
        _pool("0xusdt-thin", quote_sym="USDT", token_addr=token, quote_addr=ETH_USDT, liq=100_000, vol=50_000),
        _pool("0xusdt-deep", quote_sym="USDT", token_addr=token, quote_addr=ETH_USDT, liq=3_000_000, vol=200_000),
        _pool("0xusdc", quote_sym="USDC", token_addr=token, quote_addr=ETH_USDC, liq=1_000_000, vol=400_000),
        _pool("0xusdc-2", quote_sym="USDC", token_addr=token, quote_addr=ETH_USDC, liq=200_000, vol=80_000),
        _pool("0xbnb", quote_sym="BNB", token_addr=token, quote_addr="0xbnb", liq=8_000_000, vol=8_000_000),
    ]
    chosen = all_quote_pools(pairs, dex_ids={"uniswap"}, token_address=token, chain="ethereum")
    addrs = {p["pairAddress"] for p in chosen}
    quotes = {p["_quote"] for p in chosen}
    assert addrs == {"0xusdt-thin", "0xusdt-deep", "0xusdc", "0xusdc-2"}
    assert quotes == {"USDT", "USDC"}
    # General mapping path is unchanged: still one deepest pool per quote.
    best = best_pools_by_quote(pairs, dex_ids={"uniswap"}, token_address=token, chain="ethereum")
    assert {p["pairAddress"] for p in best} == {"0xusdt-deep", "0xusdc"}


def test_usdt_as_mapped_token_qualifies_against_usdc():
    pairs = [
        _pool(
            "0xusdusdc",
            quote_sym="USDC",
            token_addr=ETH_USDT,
            quote_addr=ETH_USDC,
            token_sym="USDT",
        )
    ]
    chosen = best_pools_by_quote(pairs, dex_ids={"uniswap"}, token_address=ETH_USDT, chain="ethereum")
    assert len(chosen) == 1
    assert chosen[0]["_quote"] == "USDC"


def test_disallowed_chain_is_ignored_even_if_deeper():
    table = _cex_table(with_eth=True, with_arb=True)
    called = []

    def find_pool(*, chain, address, venue):
        called.append((venue, chain, address.lower()))
        if chain == "arbitrum":
            return _pool("0xarb-deep", quote_sym="USDT", token_addr=ARB_LINK, liq=99_000_000, dex=venue)
        if chain == "ethereum":
            return _pool("0xeth", quote_sym="USDC", token_addr=ETH_LINK, liq=10_000, dex=venue)
        return None

    vols = {("ethereum", "0xeth"): _days("200000"), ("arbitrum", "0xarb-deep"): _days("9000000")}
    apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: vols.get((chain, pool_address), {}),
    )
    active = [r for r in table.mappings.values() if r.venue == "uniswap" and r.status == MappingStatus.ACTIVE]
    assert len(active) == 1
    assert active[0].chain == "ethereum"
    assert active[0].pair_address == "0xeth"
    assert active[0].venue_symbol == "LINK/USDC@ethereum"
    assert not any(chain == "arbitrum" for _, chain, _ in called)


def test_unsupported_eth_sol_bsc_chains_are_skipped():
    table = _cex_table(with_eth=True, with_sol=True, with_bsc=True)
    called = []

    def find_pool(*, chain, address, venue):
        called.append((venue, chain))
        return _pool("0x%s-%s" % (venue, chain), quote_sym="USDT", token_addr=address, dex=venue)

    vols = {}
    # give every possible pool volume so only chain support decides admission
    def daily_volumes(*, chain, pool_address, window_days=10):
        vols[pool_address] = True
        return _days("250000")

    apply_onchain_subset(table, find_pool=find_pool, daily_volumes=daily_volumes)
    assert ("uniswap", "solana") not in called
    assert ("curve", "solana") not in called
    assert ("raydium", "ethereum") not in called
    assert ("raydium", "bsc") not in called
    assert ("uniswap", "ethereum") in called
    assert ("uniswap", "bsc") in called
    assert ("raydium", "solana") in called
    assert ("curve", "ethereum") in called
    assert ("curve", "bsc") in called
    assert ("pancakeswap", "solana") in called
    assert ("pancakeswap", "ethereum") in called
    assert ("pancakeswap", "bsc") in called


def test_multi_chain_and_multi_quote_all_admitted_with_unique_keys():
    table = _cex_table(with_eth=True, with_bsc=True)

    def find_pool(*, chain, address, venue):
        if venue != "uniswap":
            return None
        if chain == "ethereum":
            return [
                _pool("0xeth-usdc", quote_sym="USDC", token_addr=ETH_LINK, quote_addr=ETH_USDC, liq=2_000_000),
                _pool("0xeth-usdt", quote_sym="USDT", token_addr=ETH_LINK, quote_addr=ETH_USDT, liq=1_500_000),
            ]
        if chain == "bsc":
            return _pool("0xbsc-usdt", quote_sym="USDT", token_addr=BSC_LINK, liq=800_000, dex="uniswap")
        return None

    vols = {
        ("ethereum", "0xeth-usdc"): _days("200000"),
        ("ethereum", "0xeth-usdt"): _days("150000"),
        ("bsc", "0xbsc-usdt"): _days("180000"),
    }
    summary = apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: vols.get((chain, pool_address), {}),
    )
    assert summary.uniswap_active == 3
    recs = sorted(
        [r for r in table.mappings.values() if r.venue == "uniswap" and r.status.value == "active"],
        key=lambda r: r.venue_symbol,
    )
    symbols = [r.venue_symbol for r in recs]
    assert symbols == ["LINK/USDC@ethereum", "LINK/USDT@bsc", "LINK/USDT@ethereum"]
    keys = {r.key() for r in recs}
    assert len(keys) == 3
    assert {r.chain for r in recs} == {"ethereum", "bsc"}
    assert {r.quote for r in recs} == {"USDC", "USDT"}


def test_weth_sol_bnb_pools_are_not_admitted():
    table = _cex_table(with_eth=True, with_sol=True)

    def find_pool(*, chain, address, venue):
        if venue == "uniswap" and chain == "ethereum":
            return _pool("0xweth", quote_sym="WETH", token_addr=ETH_LINK, quote_addr=ETH_WETH)
        if venue == "raydium" and chain == "solana":
            return _pool("solpool", quote_sym="SOL", token_addr=SOL_LINK, quote_addr="So11111111111111111111111111111111111111112", dex="raydium")
        if venue == "pancakeswap" and chain == "ethereum":
            return _pool("0xbnb", quote_sym="BNB", token_addr=ETH_LINK, quote_addr="0xbbnb")
        return None

    apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: _days("900000"),
    )
    onchain = [r for r in table.mappings.values() if r.venue in ONCHAIN_VENUES and r.status.value == "active"]
    assert onchain == []


def test_onchain_floor_is_strictly_greater_than_50000():
    def find_pool(*, chain, address, venue):
        if venue == "uniswap" and chain == "ethereum":
            return {"pairAddress": "0xeq", "dexId": "uniswap"}
        return None

    table = _cex_table()
    apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: _days("50000"),
    )
    assert not [r for r in table.mappings.values() if r.venue == "uniswap" and r.status.value == "active"]

    table = _cex_table()
    apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: _days("50000.01"),
    )
    recs = [r for r in table.mappings.values() if r.venue == "uniswap" and r.status.value == "active"]
    assert len(recs) == 1
    assert recs[0].venue_symbol == "LINK/USD@ethereum"


def test_missing_days_are_omitted_not_zeroed():
    window = complete_window(10)
    days = {d: Decimal("60000") for d in list(sorted(window))[:8]}  # 8 of 10; omit => 60000, zero => 48000
    table = _cex_table()
    apply_onchain_subset(
        table,
        find_pool=lambda chain, address, venue: {"pairAddress": "0xpart", "dexId": "uniswap"} if venue == "uniswap" and chain == "ethereum" else None,
        daily_volumes=lambda chain, pool_address, window_days=10: days,
    )
    recs = [r for r in table.mappings.values() if r.venue == "uniswap" and r.status.value == "active"]
    assert len(recs) == 1
    assert any("days_used=8/10" in (e or "") for e in recs[0].evidence)


def test_one_chain_below_floor_does_not_block_the_other():
    table = _cex_table(with_eth=True, with_bsc=True)

    def find_pool(*, chain, address, venue):
        if venue != "uniswap":
            return None
        if chain == "ethereum":
            return _pool("0xeth-ok", quote_sym="USDC", token_addr=ETH_LINK)
        if chain == "bsc":
            return _pool("0xbsc-low", quote_sym="USDT", token_addr=BSC_LINK)
        return None

    vols = {
        ("ethereum", "0xeth-ok"): _days("250000"),
        ("bsc", "0xbsc-low"): _days("50"),
    }
    apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: vols.get((chain, pool_address), {}),
    )
    recs = [r for r in table.mappings.values() if r.venue == "uniswap" and r.status.value == "active"]
    assert len(recs) == 1
    assert recs[0].venue_symbol == "LINK/USDC@ethereum"
    assert recs[0].chain == "ethereum"


def test_pancakeswap_solana_and_curve_bsc_can_attach():
    table = _cex_table(with_eth=False, with_sol=True, with_bsc=True)

    def find_pool(*, chain, address, venue):
        if venue == "pancakeswap" and chain == "solana":
            return _pool("sol-cake", quote_sym="USDC", token_addr=SOL_LINK, dex="pancakeswap")
        if venue == "curve" and chain == "bsc":
            return _pool("bsc-crv", quote_sym="USDT", token_addr=BSC_LINK, dex="curve")
        if venue == "raydium" and chain == "solana":
            return _pool("sol-ray", quote_sym="USDT", token_addr=SOL_LINK, dex="raydium")
        return None

    apply_onchain_subset(
        table,
        find_pool=find_pool,
        daily_volumes=lambda chain, pool_address, window_days=10: _days("200000"),
    )
    by_venue = {}
    for r in table.mappings.values():
        if r.status.value == "active" and r.venue in ONCHAIN_VENUES:
            by_venue.setdefault(r.venue, []).append(r.venue_symbol)
    assert by_venue["pancakeswap"] == ["LINK/USDC@solana"]
    assert by_venue["curve"] == ["LINK/USDT@bsc"]
    assert by_venue["raydium"] == ["LINK/USDT@solana"]
    assert "uniswap" not in by_venue
