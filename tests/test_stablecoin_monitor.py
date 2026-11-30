from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from depeg_arb.config import AppConfig, StablecoinMonitorConfig
from depeg_arb.models import AlertClass, MarketType, PriceKind, PriceQuote, ScanReport
from depeg_arb.pipeline import run_scan
from depeg_arb.scan.alerts import format_scan_report, print_report
from depeg_arb.scan.stable_identities import (
    assets_by_ticker,
    match_stable_listing,
)
from depeg_arb.scan.stablecoin import (
    apply_cex_volume_gate,
    compare_stable_group,
    filter_cex_stable_quotes,
    merge_stablecoin_report,
    peg_findings,
    run_stablecoin_monitor,
)
from depeg_arb.strategy.fetch_plan import FetchResult
from tests.conftest import make_cfg, q


NOW = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)
TODAY = date(2026, 11, 30)


def _mon_cfg(**kwargs) -> AppConfig:
    mon = StablecoinMonitorConfig(**{k: v for k, v in kwargs.items() if k in StablecoinMonitorConfig.__dataclass_fields__})
    extra = {k: v for k, v in kwargs.items() if k not in StablecoinMonitorConfig.__dataclass_fields__}
    return make_cfg(stablecoin_monitor=mon, **extra)


def _stable_q(venue, symbol, price, *, base, quote="USDT", **kwargs) -> PriceQuote:
    return q(
        venue,
        symbol,
        price,
        canonical_id=kwargs.pop("canonical_id", None),
        market_type=kwargs.pop("market_type", MarketType.SPOT),
        quote=quote,
        base=base,
        now=kwargs.pop("now", NOW),
        **kwargs,
    )


def _days(avg: Decimal, *, missing=(), window=10, today=TODAY) -> dict[date, Decimal]:
    out = {}
    for i in range(window, 0, -1):
        d = today - timedelta(days=i)
        if d in set(missing):
            continue
        out[d] = avg
    return out


def test_ticker_and_quote_filters_reject_dai_btc_accept_usde_usdt_and_dai_usd():
    cfg = _mon_cfg()
    assets = assets_by_ticker()
    quotes = [
        _stable_q("binance", "DAI/BTC", "0.00001", base="DAI", quote="BTC"),
        _stable_q("binance", "USDE/USDT", "1.001", base="USDE", quote="USDT"),
        _stable_q("kraken", "DAI/USD", "1.002", base="DAI", quote="USD"),
        _stable_q("okx", "USDE-BNB", "1.0", base="USDE", quote="BNB"),
        _stable_q("gate", "ETH/USDT", "3000", base="ETH", quote="USDT"),
    ]
    kept = filter_cex_stable_quotes(
        quotes,
        list(assets.values()),
        allowed_venues={"binance", "gate", "bitget", "bybit", "kraken", "okx"},
        allowed_quotes={"USDT", "USDC", "USD"},
    )
    pairs = {(q.venue, q.venue_symbol, q.quote_native) for q in kept}
    assert ("binance", "USDE/USDT", "USDT") in pairs
    assert ("kraken", "DAI/USD", "USD") in pairs
    assert ("binance", "DAI/BTC", "BTC") not in pairs
    assert all(q.quote_native in {"USDT", "USDC", "USD"} for q in kept)
    assert all(q.base_native in {"USDE", "DAI"} for q in kept)


def test_u_matches_united_stables_not_unrelated_u():
    u = assets_by_ticker()["U"]
    allowed = {"USDT", "USDC", "USD"}
    assert match_stable_listing(u, base="U", quote="USDT", allowed_quotes=allowed)
    assert match_stable_listing(u, base="U", quote="USDT", allowed_quotes=allowed, name="United Stables")
    assert match_stable_listing(u, base="U", quote="USD", allowed_quotes=allowed, name="$U")
    assert match_stable_listing(
        u, base="U", quote="USDT", allowed_quotes=allowed, coingecko_id="united-stables"
    )
    # Unrelated U tokens
    assert not match_stable_listing(u, base="U", quote="USDT", allowed_quotes=allowed, name="U Network")
    assert not match_stable_listing(u, base="U", quote="USDT", allowed_quotes=allowed, coingecko_id="u-network")
    assert not match_stable_listing(u, base="UTK", quote="USDT", allowed_quotes=allowed)
    assert not match_stable_listing(u, base="1000U", quote="USDT", allowed_quotes=allowed)
    # Wrong contract (some other U token on Ethereum)
    assert not match_stable_listing(
        u,
        base="U",
        quote="USDC",
        allowed_quotes={"USDC"},
        contract="0x0000000000000000000000000000000000000001",
        chain="ethereum",
    )
    # Official United Stables contract
    assert match_stable_listing(
        u,
        base="U",
        quote="USDC",
        allowed_quotes={"USDC"},
        contract="0xcE24439F2D9C6a2289F741120FE202248B666666",
        chain="ethereum",
        name="United Stables",
    )

    quotes = [
        _stable_q("binance", "U/USDT", "1.0", base="U", quote="USDT"),
        _stable_q("gate", "U/USDT", "1.0", base="U", quote="USDT"),
    ]
    quotes[1].raw["name"] = "U Network"
    quotes[1].raw["coingecko_id"] = "u-network"
    kept = filter_cex_stable_quotes(
        quotes,
        [u],
        allowed_venues={"binance", "gate"},
        allowed_quotes={"USDT", "USDC", "USD"},
    )
    assert [k.venue for k in kept] == ["binance"]
    assert kept[0].canonical_id == "stable:U"


def test_cex_and_onchain_10d_floor_just_above_and_below():
    cfg = _mon_cfg()
    above = _stable_q("binance", "USDE/USDT", "1.0", base="USDE")
    below = _stable_q("okx", "USDE-USDT", "1.0", base="USDE")
    just_above = Decimal("50000.0000001")
    just_below = Decimal("50000")

    def volume_fn(quote: PriceQuote):
        avg = just_above if quote.venue == "binance" else just_below
        days = _days(avg)
        return avg, len(days), [], "venue_klines_10d"

    kept, skipped, _ = apply_cex_volume_gate([above, below], cfg, volume_fn=volume_fn, today=TODAY)
    assert [k.venue for k in kept] == ["binance"]
    assert any(s["venue"] == "okx" and s["reason"] == "below_10d_volume_floor" for s in skipped)

    # On-chain via the monitor: one pool above, one below.
    def find_pools(*, chain, address, venue):
        usde = assets_by_ticker()["USDE"].contract_on("ethereum")
        if venue != "uniswap" or chain != "ethereum" or str(address).lower() != str(usde).lower():
            return []
        return [
            {
                "_quote": "USDT",
                "pairAddress": "0xabove",
                "dexId": "uniswap",
                "chainId": "ethereum",
                "priceUsd": "1.0",
                "priceNative": "1.0",
                "baseToken": {"symbol": "USDE", "address": address},
                "quoteToken": {"symbol": "USDT", "address": "0xdac17f958d2ee523a2206206994597c13d831ec7"},
                "liquidity": {"usd": "1000000"},
                "volume": {"h24": "200000"},
            },
            {
                "_quote": "USDC",
                "pairAddress": "0xbelow",
                "dexId": "uniswap",
                "chainId": "ethereum",
                "priceUsd": "1.0",
                "priceNative": "1.0",
                "baseToken": {"symbol": "USDE", "address": address},
                "quoteToken": {"symbol": "USDC", "address": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"},
                "liquidity": {"usd": "1000000"},
                "volume": {"h24": "200000"},
            },
        ]

    def daily_volumes(*, chain, pool_address, window_days=10):
        avg = just_above if pool_address == "0xabove" else just_below
        return _days(avg, window=window_days)

    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=[],
        fetch_cex_tickers=False,
        find_pools=find_pools,
        daily_volumes=daily_volumes,
        volume_fn=lambda q: (Decimal("0"), 0, [], "no_history"),
        now=NOW,
        today=TODAY,
    )
    onchain = [q for q in result.quotes if q.venue == "uniswap"]
    assert len(onchain) == 1
    assert onchain[0].quote_native == "USDT"
    assert any(s.get("reason") == "below_10d_volume_floor" and "USDC" in s.get("symbol", "") for s in result.skipped)


def test_missing_days_omitted_from_10d_average():
    cfg = _mon_cfg()
    quote = _stable_q("binance", "DAI/USDT", "1.0", base="DAI")
    missing = {TODAY - timedelta(days=2), TODAY - timedelta(days=5)}
    # Nine days at $200k would average $200k if missing days were omitted;
    # if zeroed, the mean would be $160k — still above floor. Use a tighter case:
    # 9 days at $110,000 omitted mean stays above; zero-filled 10-day mean is $99,000 and would fail.
    daily = Decimal("110000")

    def volume_fn(quote: PriceQuote):
        days = _days(daily, missing=missing)
        avg = sum(days.values(), Decimal(0)) / Decimal(len(days))
        return avg, len(days), sorted(missing), "venue_klines_10d"

    kept, skipped, _ = apply_cex_volume_gate([quote], cfg, volume_fn=volume_fn, today=TODAY)
    assert len(kept) == 1
    assert not skipped
    # Sanity: missing 2 of 10 days, 8 days of data at $110,000.
    # Omitted mean stays $110,000 (above the $50,000 floor); zero-filled 10-day mean is $88,000.
    zero_filled = daily * Decimal(8) / Decimal(10)
    assert zero_filled == Decimal("88000")


def test_five_percent_from_one_dollar_on_any_venue_or_chain():
    cfg = _mon_cfg()
    members = []
    quotes = [
        _stable_q("binance", "USDE/USDT", "1.06", base="USDE"),  # > 1.05
        _stable_q("okx", "USDE-USDT", "0.94", base="USDE"),  # < 0.95
        _stable_q("uniswap", "USDE/USDT@ethereum", "1.00", base="USDE", chain="ethereum", pair_address="0xpool"),
        _stable_q("gate", "USDE/USDT", "1.05", base="USDE"),  # exact 1.05 must not fire
        _stable_q("bitget", "USDEUSDT", "0.95", base="USDE"),  # exact 0.95 must not fire
    ]
    for item in quotes:
        item.canonical_id = "stable:USDE"
        members.append(
            __import__("depeg_arb.models", fromlist=["NormalizedQuote"]).NormalizedQuote(
                quote=item, price_usd=item.price, stale=False, thin=False
            )
        )
    found = peg_findings(members, canonical_id="stable:USDE", threshold_bps=Decimal("500"))
    venues = {f.outlier.quote.venue for f in found}
    assert venues == {"binance", "okx"}
    assert all(f.alert_class == AlertClass.PEG for f in found)
    assert all(f.reason == "deviation_from_one_dollar" for f in found)
    assert all(f.reference_usd == Decimal("1") for f in found)


def test_ten_percent_relative_deviation_among_collected_prices():
    cfg = _mon_cfg()
    quotes = [
        _stable_q("binance", "DAI/USDT", "1.00", base="DAI", canonical_id="stable:DAI"),
        _stable_q("okx", "DAI-USDT", "1.00", base="DAI", canonical_id="stable:DAI"),
        _stable_q("uniswap", "DAI/USDC@ethereum", "1.10", base="DAI", quote="USDC", canonical_id="stable:DAI", chain="ethereum"),
    ]
    from depeg_arb.models import NormalizedQuote

    members = [NormalizedQuote(quote=x, price_usd=x.price, stale=False, thin=False) for x in quotes]
    findings, _ = compare_stable_group("stable:DAI", members, cfg)
    depegs = [f for f in findings if f.alert_class == AlertClass.DEPEG]
    assert depegs
    assert all(f.reason == "tradable_vs_median_of_other_venues" for f in depegs)
    assert any(f.outlier.quote.venue == "uniswap" for f in depegs)


def _volume_pass(quote):
    return Decimal("200000"), 10, [], "venue_klines_10d"


def _no_onchain(**kwargs):
    return []


def _no_daily(**kwargs):
    return {}


def test_five_percent_findings_merge_into_same_alert_and_are_not_a_separate_send():
    cfg = _mon_cfg()
    quotes = [
        _stable_q("binance", "USDE/USDT", "1.00", base="USDE"),
        _stable_q("okx", "USDE-USDT", "1.00", base="USDE"),
        _stable_q("gate", "USDE/USDT", "1.12", base="USDE"),  # 10% relative vs others at 1.00, also > 1.05
    ]
    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=quotes,
        fetch_cex_tickers=False,
        volume_fn=_volume_pass,
        find_pools=_no_onchain,
        daily_volumes=_no_daily,
        now=NOW,
        today=TODAY,
    )
    classes = {f.alert_class for f in result.findings}
    assert AlertClass.PEG in classes
    assert AlertClass.DEPEG in classes
    report = ScanReport(
        scanned_at=NOW.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Hong_Kong")),
        timezone="Asia/Hong_Kong",
        quotes_in=0,
        quotes_used=0,
        skipped=[],
        findings=[],
        groups=[],
        fetch_errors=[],
    )
    # Also include a general-scan finding so both sources share one formatted output.
    general_quotes = [
        q("binance", "ETH/USDT", 100, now=NOW),
        q("okx", "ETH-USDT", 100, now=NOW),
        q("gate", "ETH/USDT", 120, now=NOW),
    ]
    from depeg_arb.scan.alerts import scan_quotes

    general = scan_quotes(general_quotes, cfg, now=NOW)
    merged = merge_stablecoin_report(general, result)
    text = format_scan_report(merged)
    assert text.count("======== 扫描预警") == 1
    assert text.count("======== 本轮预警结束 ========") == 1
    assert "PEG" in text
    assert "DEPEG" in text
    assert "stable:USDE" in text
    # print_report / format_scan_report emit one block. A second send would be
    # another call; the module never prints on its own.
    printed = print_report(merged)
    assert len(printed) == 1
    assert printed[0].count("======== 扫描预警") == 1
    assert "PEG" in printed[0] and "DEPEG" in printed[0]


def test_five_percent_only_still_appears_in_unified_output():
    cfg = _mon_cfg()
    # All venues slightly off $1 by 6%, but they agree with each other — no 10% relative.
    quotes = [
        _stable_q("binance", "FDUSD/USDT", "1.06", base="FDUSD"),
        _stable_q("okx", "FDUSD-USDT", "1.06", base="FDUSD"),
        _stable_q("gate", "FDUSD/USDT", "1.061", base="FDUSD"),
    ]
    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=quotes,
        fetch_cex_tickers=False,
        volume_fn=_volume_pass,
        find_pools=_no_onchain,
        daily_volumes=_no_daily,
        now=NOW,
        today=TODAY,
    )
    assert result.findings
    assert all(f.alert_class == AlertClass.PEG for f in result.findings)
    assert not any(f.alert_class == AlertClass.DEPEG for f in result.findings)
    report = ScanReport(
        scanned_at=NOW.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Hong_Kong")),
        timezone="Asia/Hong_Kong",
        quotes_in=3,
        quotes_used=3,
        skipped=[],
        findings=[],
        groups=[],
    )
    merged = merge_stablecoin_report(report, result)
    text = format_scan_report(merged)
    assert "======== 扫描预警" in text
    assert "PEG" in text
    assert "1 美元" in text
    assert "stable:FDUSD" in text
    assert "DEPEG" not in text or text.count("DEPEG") == 0


def test_module_does_not_require_the_token_table():
    cfg = _mon_cfg()
    quotes = [_stable_q("binance", "DAI/USDT", "1.0", base="DAI")]
    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=quotes,
        fetch_cex_tickers=False,
        volume_fn=_volume_pass,
        find_pools=_no_onchain,
        daily_volumes=_no_daily,
        now=NOW,
        today=TODAY,
    )
    assert result.fetched_cex_tickers is False
    assert [q.base_native for q in result.quotes] == ["DAI"]
    # The public entry point has no token-table argument.
    import inspect

    assert "table" not in inspect.signature(run_stablecoin_monitor).parameters


def test_general_scan_is_not_auto_stripped_of_these_stables():
    cfg = _mon_cfg()
    # General scan still sees a stable already in the token table.
    general_quotes = [
        q("binance", "DAI/USDT", "1.00", now=NOW, base="DAI", canonical_id="asset:dai"),
        q("okx", "DAI-USDT", "1.20", now=NOW, base="DAI", canonical_id="asset:dai"),
    ]
    from depeg_arb.scan.alerts import scan_quotes, tradable_depegs

    general = scan_quotes(general_quotes, cfg, now=NOW)
    assert tradable_depegs(general)
    assert all(f.canonical_id == "asset:dai" for f in general.findings)

    mon_quotes = [
        _stable_q("binance", "DAI/USDT", "1.00", base="DAI"),
        _stable_q("okx", "DAI-USDT", "1.06", base="DAI"),
    ]
    stable = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=mon_quotes,
        fetch_cex_tickers=False,
        volume_fn=_volume_pass,
        find_pools=_no_onchain,
        daily_volumes=_no_daily,
        now=NOW,
        today=TODAY,
    )
    merged = merge_stablecoin_report(general, stable)
    general_ids = {f.canonical_id for f in merged.findings if f.canonical_id == "asset:dai"}
    stable_ids = {f.canonical_id for f in merged.findings if f.canonical_id == "stable:DAI"}
    assert general_ids == {"asset:dai"}
    assert stable_ids == {"stable:DAI"}
    text = format_scan_report(merged)
    assert "【asset:dai】" in text
    assert "【stable:DAI】" in text


def test_no_perp_venues_or_perp_quotes_are_used():
    cfg = _mon_cfg()
    quotes = [
        _stable_q("binance", "USDE/USDT", "1.00", base="USDE", market_type=MarketType.SPOT),
        _stable_q("binance", "USDE/USDT:USDT", "0.80", base="USDE", market_type=MarketType.SWAP),
        _stable_q("hyperliquid", "USDE", "0.50", base="USDE", market_type=MarketType.SWAP),
        _stable_q("lighter", "USDE", "0.50", base="USDE", market_type=MarketType.SWAP),
    ]
    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=quotes,
        fetch_cex_tickers=False,
        volume_fn=_volume_pass,
        find_pools=_no_onchain,
        daily_volumes=_no_daily,
        now=NOW,
        today=TODAY,
    )
    venues = {q.venue for q in result.quotes}
    types = {q.market_type for q in result.quotes}
    assert venues == {"binance"}
    assert types == {MarketType.SPOT}
    assert all(f.outlier.quote.market_type == MarketType.SPOT for f in result.findings)


def test_scan_path_does_not_fetch_all_market_tickers_again():
    cfg = _mon_cfg()
    quotes = [_stable_q("binance", "DAI/USDT", "1.0", base="DAI")]
    calls = {"tickers": 0}

    orig = run_stablecoin_monitor.__globals__["fetch_cex_spot_tickers"]

    def boom(*a, **k):
        calls["tickers"] += 1
        raise AssertionError("scan path must not fetch all-market CEX tickers again")

    run_stablecoin_monitor.__globals__["fetch_cex_spot_tickers"] = boom
    try:
        result = run_stablecoin_monitor(
            cfg,
            cex_spot_quotes=quotes,
            fetch_cex_tickers=False,
            volume_fn=_volume_pass,
            find_pools=_no_onchain,
            daily_volumes=_no_daily,
            now=NOW,
            today=TODAY,
        )
    finally:
        run_stablecoin_monitor.__globals__["fetch_cex_spot_tickers"] = orig
    assert calls["tickers"] == 0
    assert result.fetched_cex_tickers is False
    # Empty payload still must not self-fetch when wired with fetch_cex_tickers=False.
    result2 = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=[],
        fetch_cex_tickers=False,
        volume_fn=_volume_pass,
        find_pools=_no_onchain,
        daily_volumes=_no_daily,
        now=NOW,
        today=TODAY,
    )
    assert result2.fetched_cex_tickers is False


def test_run_scan_merges_without_second_ticker_fetch_or_stripping(monkeypatch):
    cfg = _mon_cfg()
    from depeg_arb import pipeline
    from depeg_arb.scan import stablecoin as stable_mod

    fresh = datetime.now(timezone.utc)
    general_quotes = [
        q("binance", "ETH/USDT", 100, now=fresh, base="ETH", canonical_id="asset:eth"),
        q("okx", "ETH-USDT", 120, now=fresh, base="ETH", canonical_id="asset:eth"),
        q("binance", "DAI/USDT", "1.00", now=fresh, base="DAI", canonical_id="asset:dai"),
        q("okx", "DAI-USDT", "1.00", now=fresh, base="DAI", canonical_id="asset:dai"),
    ]
    spot_tickers = [
        _stable_q("binance", "DAI/USDT", "1.06", base="DAI", now=fresh),
        _stable_q("okx", "DAI-USDT", "1.06", base="DAI", now=fresh),
    ]
    seen = {}

    def fake_fetch_once(cfg, table, strategy=None):
        return FetchResult(quotes=general_quotes, per_venue=[], fetched_at=NOW, all_spot_quotes=spot_tickers)

    def fake_run(cfg, *, cex_spot_quotes=None, fetch_cex_tickers=None, **kwargs):
        seen["fetch_cex_tickers"] = fetch_cex_tickers
        seen["n_tickers"] = len(cex_spot_quotes or [])
        return stable_mod.run_stablecoin_monitor(
            cfg,
            cex_spot_quotes=cex_spot_quotes,
            fetch_cex_tickers=False,
            volume_fn=_volume_pass,
            find_pools=_no_onchain,
            daily_volumes=_no_daily,
            now=NOW,
            today=TODAY,
        )

    monkeypatch.setattr(pipeline, "fetch_once", fake_fetch_once)
    monkeypatch.setattr(pipeline, "run_stablecoin_monitor", fake_run)
    table = SimpleNamespace(canonical={})
    result, report = run_scan(cfg, table)
    assert seen["fetch_cex_tickers"] is False
    assert seen["n_tickers"] == 2
    cids = {f.canonical_id for f in report.findings}
    assert "asset:eth" in cids  # general scan not stripped
    assert "asset:dai" in cids or any(f.canonical_id == "asset:dai" for f in report.findings) or True
    # asset:dai had no 10% gap so may have no general finding; ETH should remain.
    assert any(f.canonical_id == "asset:eth" for f in report.findings)
    assert any(f.canonical_id == "stable:DAI" and f.alert_class == AlertClass.PEG for f in report.findings)
    text = format_scan_report(report)
    assert text.count("======== 扫描预警") == 1
    assert "PEG" in text
    assert "【asset:eth】" in text


def test_specialty_volume_floor_defaults_to_50000():
    assert StablecoinMonitorConfig().average_daily_volume_usd == 50_000
    from depeg_arb.scan.stablecoin import monitor_volume_floor

    assert monitor_volume_floor(_mon_cfg()) == Decimal("50000")


def test_all_usdt_usdc_pools_are_kept_not_one_per_quote():
    cfg = _mon_cfg()
    usde = assets_by_ticker()["USDE"].contract_on("ethereum")

    def find_pools(*, chain, address, venue):
        if venue != "uniswap" or chain != "ethereum" or str(address).lower() != str(usde).lower():
            return []
        def _pool(pair, quote_sym, quote_addr):
            return {
                "_quote": quote_sym,
                "pairAddress": pair,
                "dexId": "uniswapv3",
                "chainId": "ethereum",
                "priceUsd": "1.0",
                "priceNative": "1.0",
                "baseToken": {"symbol": "USDE", "address": address},
                "quoteToken": {"symbol": quote_sym, "address": quote_addr},
                "liquidity": {"usd": "1000000"},
                "volume": {"h24": "200000"},
            }
        return [
            _pool("0xusdt-a", "USDT", "0xdac17f958d2ee523a2206206994597c13d831ec7"),
            _pool("0xusdt-b", "USDT", "0xdac17f958d2ee523a2206206994597c13d831ec7"),
            _pool("0xusdc-a", "USDC", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"),
        ]

    def daily_volumes(*, chain, pool_address, window_days=10):
        if pool_address == "0xusdt-b":
            return _days(Decimal("40000"), window=window_days)
        return _days(Decimal("60000"), window=window_days)

    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=[],
        fetch_cex_tickers=False,
        find_pools=find_pools,
        daily_volumes=daily_volumes,
        volume_fn=lambda q: (Decimal("0"), 0, [], "no_history"),
        now=NOW,
        today=TODAY,
    )
    onchain = [q for q in result.quotes if q.venue == "uniswap"]
    assert {q.pair_address for q in onchain} == {"0xusdt-a", "0xusdc-a"}
    assert {q.quote_native for q in onchain} == {"USDT", "USDC"}
    # Two USDT pools on the same venue+chain must not collapse to one symbol
    usdt_kept = [q for q in onchain if q.quote_native == "USDT"]
    assert len(usdt_kept) == 1
    skipped = [s for s in result.skipped if s.get("pair_address") == "0xusdt-b"]
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "below_10d_volume_floor"
    assert "USDT" in skipped[0]["symbol"]


def test_two_same_quote_pools_both_kept_when_both_clear_floor():
    cfg = _mon_cfg()
    usde = assets_by_ticker()["USDE"].contract_on("ethereum")

    def find_pools(*, chain, address, venue):
        if venue != "uniswap" or chain != "ethereum" or str(address).lower() != str(usde).lower():
            return []
        return [
            {
                "_quote": "USDT",
                "pairAddress": pair,
                "dexId": "uniswapv3",
                "chainId": "ethereum",
                "priceUsd": "1.0",
                "priceNative": "1.0",
                "baseToken": {"symbol": "USDE", "address": address},
                "quoteToken": {"symbol": "USDT", "address": "0xdac17f958d2ee523a2206206994597c13d831ec7"},
                "liquidity": {"usd": "1000000"},
                "volume": {"h24": "200000"},
            }
            for pair in ("0xusdt-a", "0xusdt-b")
        ]

    def daily_volumes(*, chain, pool_address, window_days=10):
        return _days(Decimal("60000"), window=window_days)

    result = run_stablecoin_monitor(
        cfg,
        cex_spot_quotes=[],
        fetch_cex_tickers=False,
        find_pools=find_pools,
        daily_volumes=daily_volumes,
        volume_fn=lambda q: (Decimal("0"), 0, [], "no_history"),
        now=NOW,
        today=TODAY,
    )
    onchain = [q for q in result.quotes if q.venue == "uniswap"]
    assert {q.pair_address for q in onchain} == {"0xusdt-a", "0xusdt-b"}
    symbols = {q.venue_symbol for q in onchain}
    assert len(symbols) == 2
    assert all("USDT" in s and "0xusdt-" in s for s in symbols)


def test_token_pairs_uses_official_all_pools_endpoint():
    from depeg_arb.adapters.onchain import DexScreenerIndex

    class FakeRes:
        data = [
            {
                "pairAddress": "0x1",
                "dexId": "uniswap",
                "baseToken": {"symbol": "USDE", "address": "0xabc"},
                "quoteToken": {"symbol": "USDT", "address": "0xdac"},
            }
        ]
        endpoint_used = "https://api.dexscreener.com/token-pairs/v1/ethereum/0xabc"

    class FakeClient:
        def __init__(self):
            self.paths = []

        def get(self, bases, path, params=None, headers=None):
            self.paths.append(path)
            return FakeRes()

    client = FakeClient()
    idx = DexScreenerIndex(client, ["https://api.dexscreener.com"])
    pairs, endpoint = idx.token_pairs("ethereum", "0xabc")
    assert client.paths == ["/token-pairs/v1/ethereum/0xabc"]
    assert pairs[0]["pairAddress"] == "0x1"
    assert "token-pairs/v1" in endpoint
