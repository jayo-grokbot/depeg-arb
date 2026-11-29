from datetime import date, timedelta
from decimal import Decimal

from depeg_arb.mapping.onchain_subset import (
    ONCHAIN_VENUES,
    apply_onchain_subset,
    is_cex_perp_admitted,
    parse_gt_ohlcv_daily_volumes,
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


def _cex_table(*, active=True, meme=False, with_eth=True, with_sol=False):
    t = TokenTable()
    t.canonical["asset:link"] = CanonicalInstrument(
        canonical_id="asset:link",
        display_name="Chainlink",
        kind="crypto_asset",
        coingecko_id="chainlink",
        aliases=["LINK"],
        status=TokenStatus.ACTIVE if active else TokenStatus.BELOW_VOLUME_FLOOR,
        is_meme=meme,
        contracts=(
            [ContractId(chain="ethereum", address="0x514910771af9ca656af840dff83e8264ecf986ca")]
            if with_eth
            else []
        )
        + ([ContractId(chain="solana", address="Linkmint111111111111111111111111111111111")] if with_sol else []),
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


def _days(value: str, n=30, today=date(2026, 11, 29)):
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


def test_onchain_mapping_added_only_when_cex_admitted_and_30d_above_floor():
    table = _cex_table()
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "uniswap"): {"pairAddress": "0xpool", "dexId": "uniswap"}}
    vols = {("ethereum", "0xpool"): _days("900000")}
    summary = apply_onchain_subset(
        table,
        floor_usd=Decimal("500000"),
        window_days=30,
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
        floor_usd=Decimal("500000"),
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
        floor_usd=Decimal("500000"),
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: vols.get((chain, pool_address), {}),
    )
    assert not [r for r in table.mappings.values() if r.venue == "uniswap" and r.status == MappingStatus.ACTIVE]
    assert is_cex_perp_admitted(table, "asset:link") is False


def test_no_30d_history_does_not_use_24h_as_average():
    table = _cex_table()
    pools = {("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca", "uniswap"): {"pairAddress": "0xpool", "dexId": "uniswap"}}
    summary = apply_onchain_subset(
        table,
        floor_usd=Decimal("500000"),
        find_pool=lambda chain, address, venue: pools.get((chain, address, venue)),
        daily_volumes=lambda chain, pool_address, window_days=30: {},  # no history
    )
    assert summary.skipped_no_history >= 1
    assert summary.uniswap_active == 0
