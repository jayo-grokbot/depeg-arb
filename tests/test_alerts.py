from datetime import datetime, timezone
from decimal import Decimal

from depeg_arb.models import AlertClass, MarketType, PriceKind
from depeg_arb.scan.alerts import compare_group, format_alert, format_scan_report, print_report, scan_quotes, tradable_depegs
from depeg_arb.normalize import normalize_quotes
from tests.conftest import make_cfg, q


NOW = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)


def _used(quotes, cfg=None):
    cfg = cfg or make_cfg()
    used, _ = normalize_quotes(quotes, cfg, NOW)
    return used, cfg


def test_no_alert_when_only_one_venue():
    used, cfg = _used([q("binance", "BTC/USDT", 100000, now=NOW)])
    findings, _ = compare_group("asset:btc", used, cfg)
    assert findings == []


def test_no_alert_when_deviation_below_10_percent():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 105, now=NOW),  # 5% vs 100 if median of others is 100; 100 vs 105 is ~4.76%
        q("gate", "BTC/USDT", 101, now=NOW),
    ]
    used, cfg = _used(quotes)
    findings, _ = compare_group("asset:btc", used, cfg)
    depegs = [f for f in findings if f.alert_class == AlertClass.DEPEG]
    assert depegs == []


def test_alert_when_one_venue_deviates_10_percent_from_median_of_others():
    # others at 100 and 100, outlier at 110 -> 10% exactly. threshold is >= 1000 bps.
    # Our code uses: if bps < threshold: skip, so 1000 bps should ALERT (>=).
    # Wait: `if bps < threshold_bps: return None` so 1000 == 1000 alerts. Good.
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 110, now=NOW),
    ]
    used, cfg = _used(quotes)
    findings, _ = compare_group("asset:btc", used, cfg)
    depegs = [f for f in findings if f.alert_class == AlertClass.DEPEG]
    assert len(depegs) == 1
    f = depegs[0]
    assert f.outlier.quote.venue == "gate"
    assert f.reference_usd == Decimal("100")
    assert f.deviation_bps == Decimal("1000")


def test_just_under_10_percent_no_alert():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 109.9, now=NOW),  # 9.9%
    ]
    used, cfg = _used(quotes)
    findings, _ = compare_group("asset:btc", used, cfg)
    assert [f for f in findings if f.alert_class == AlertClass.DEPEG] == []


def test_stale_excluded_before_compare():
    cfg = make_cfg(stale_after_seconds=60)
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW, age_seconds=0),
        q("okx", "BTC-USDT", 130, now=NOW, age_seconds=0),
        q("gate", "BTC/USDT", 100, now=NOW, age_seconds=999),  # stale, would have kept median at 100
    ]
    report = scan_quotes(quotes, cfg, now=NOW)
    # gate skipped as stale; binance vs okx: 130 vs 100 = 30% -> alert
    assert any(s["reason"] == "stale" and s["venue"] == "gate" for s in report.skipped)
    depegs = tradable_depegs(report)
    assert depegs
    venues = {f.outlier.quote.venue for f in depegs}
    assert "gate" not in venues


def test_spot_vs_perp_deviation_is_depeg_not_basis():
    # Two spots at 100 and two perps at 120 used to be "same-class agree, BASIS only".
    # They now share one group: each 100 vs median(100,120,120)=120 is 16.67%;
    # each 120 vs median(100,100,120)=100 is 20%. Both sides are DEPEG.
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("okx", "BTC-USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("binance", "BTC/USDT:USDT", 120, now=NOW, market_type=MarketType.SWAP),
        q("okx", "BTC-USDT-SWAP", 120, now=NOW, market_type=MarketType.SWAP),
    ]
    cfg = make_cfg(compare_spot_vs_perp=True)  # flag is ignored; grouping is always unified
    report = scan_quotes(quotes, cfg, now=NOW)
    depegs = tradable_depegs(report)
    assert depegs
    assert all(f.alert_class == AlertClass.DEPEG for f in depegs)
    assert all(f.reason == "tradable_vs_median_of_other_venues" for f in depegs)
    assert [f for f in report.findings if f.alert_class == AlertClass.BASIS] == []
    venues = {f.outlier.quote.venue + ":" + f.outlier.quote.venue_symbol for f in depegs}
    assert "binance:BTC/USDT" in venues
    assert "binance:BTC/USDT:USDT" in venues


def test_single_spot_and_single_perp_are_compared():
    # Previously a lone spot and a lone perp were size-1 classes (no DEPEG,
    # and no BASIS when compare_spot_vs_perp was false). Now they compare.
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("binance", "BTC/USDT:USDT", 120, now=NOW, market_type=MarketType.SWAP),
    ]
    cfg = make_cfg(compare_spot_vs_perp=False)
    report = scan_quotes(quotes, cfg, now=NOW)
    depegs = tradable_depegs(report)
    assert len(depegs) == 2
    assert all(f.alert_class == AlertClass.DEPEG for f in depegs)
    assert [f for f in report.findings if f.alert_class == AlertClass.BASIS] == []
    by_sym = {f.outlier.quote.venue_symbol: f for f in depegs}
    assert by_sym["BTC/USDT"].reference_usd == Decimal("120")
    assert by_sym["BTC/USDT:USDT"].reference_usd == Decimal("100")
    assert by_sym["BTC/USDT"].deviation_bps == (Decimal("20") / Decimal("120")) * Decimal("10000")
    assert by_sym["BTC/USDT:USDT"].deviation_bps == Decimal("2000")


def test_tokenized_equity_vs_spot_and_perp_is_depeg():
    # A wild dated future must not join the group or change the median.
    quotes = [
        q("binance", "AAPL/USDT", 100, now=NOW, market_type=MarketType.SPOT, base="AAPL", canonical_id="asset:aapl"),
        q("okx", "AAPL-USDT-SWAP", 100, now=NOW, market_type=MarketType.SWAP, base="AAPL", canonical_id="asset:aapl"),
        q("bitget", "AAPLUSDT", 200, now=NOW, market_type=MarketType.FUTURE, base="AAPL", canonical_id="asset:aapl"),
        q("gate", "AAPLx/USDT", 120, now=NOW, market_type=MarketType.TOKENIZED_EQUITY, base="AAPL", canonical_id="asset:aapl"),
    ]
    used, cfg = _used(quotes)
    findings, summary = compare_group("asset:aapl", used, cfg)
    depegs = [f for f in findings if f.alert_class == AlertClass.DEPEG]
    assert [f for f in findings if f.alert_class == AlertClass.BASIS] == []
    assert summary["n_tradable"] == 3
    assert len(depegs) == 1
    assert depegs[0].outlier.quote.venue == "gate"
    assert depegs[0].outlier.quote.market_type == MarketType.TOKENIZED_EQUITY
    assert depegs[0].reference_usd == Decimal("100")
    assert depegs[0].deviation_bps == Decimal("2000")
    assert "对照报价" in depegs[0].reference_label
    assert all(f.outlier.quote.market_type != MarketType.FUTURE for f in findings)


def test_dated_future_excluded_from_median_and_alerts():
    # Two spots agree at 100; a dated future at 200 would have forced 10%+ alerts
    # if it were in the leave-one-out median. It must not.
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("okx", "BTC-USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("binance", "BTCUSDT_Q", 200, now=NOW, market_type=MarketType.FUTURE),
    ]
    cfg = make_cfg(include_aggregate_as_reference=True)
    report = scan_quotes(quotes, cfg, now=NOW)
    assert tradable_depegs(report) == []
    assert [f for f in report.findings if f.outlier.quote.market_type == MarketType.FUTURE] == []
    summaries = [g for g in report.groups if g.get("canonical_id") == "asset:btc"]
    assert summaries and summaries[0]["n_tradable"] == 2

    # A lone spot plus a 20%-off future is not a comparable pair.
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("binance", "BTCUSDT_Q", 120, now=NOW, market_type=MarketType.FUTURE),
    ]
    report = scan_quotes(quotes, cfg, now=NOW)
    assert report.findings == []


def test_coin_level_coingecko_fill_is_depeg_not_reference():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("okx", "BTC-USDT", 100, now=NOW, market_type=MarketType.SPOT),
        q("coingecko", "bitcoin", 130, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
    ]
    quotes[2].notes = ["source=coingecko", "source=coingecko_markets"]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    assert all(f.alert_class != AlertClass.REFERENCE for f in report.findings)
    depegs = [f for f in report.findings if f.alert_class == AlertClass.DEPEG]
    assert depegs
    assert any(f.outlier.quote.venue == "coingecko" for f in depegs)
    text = format_alert(
        next(f for f in depegs if f.outlier.quote.venue == "coingecko"),
        report.scanned_at,
        report.timezone,
    )
    assert "coingecko" not in text.lower()
    assert "CoinGecko" not in text
    assert "bybit" in text  # coin-level fill labeled as the missing venue, not CoinGecko
    assert "非可交易填补" in text
    assert "DEPEG" in text
    assert "REFERENCE" not in text


def test_venue_specific_coingecko_fill_is_depeg_attributed_to_venue():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("bybit", "BTC/USDT", 120, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
    ]
    quotes[2].notes = [
        "source=coingecko",
        "filling_for=bybit",
        "source=coingecko_exchange_ticker",
        "cg_fill=venue_ticker",
        "temporary_fallback",
    ]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    assert all(f.alert_class != AlertClass.REFERENCE for f in report.findings)
    bybit = [f for f in report.findings if f.outlier.quote.venue == "bybit"]
    assert bybit
    assert bybit[0].alert_class == AlertClass.DEPEG
    assert bybit[0].reason == "coingecko_fill_vs_median_of_other_venues"
    block = format_scan_report(report)
    assert "REFERENCE" not in block
    assert "DEPEG" in block
    assert "bybit" in block
    assert "CoinGecko" not in block
    assert "coingecko" not in block.lower()
    assert "非可交易填补" in block


def test_coin_level_dropped_when_venue_fills_exist():
    quotes = [
        q("okx", "BTC-USDT", 100, now=NOW),
        q("bybit", "BTC/USDT", 100, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
        q("coingecko", "bitcoin", 200, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
    ]
    quotes[1].notes = ["source=coingecko", "filling_for=bybit", "source=coingecko_exchange_ticker", "cg_fill=venue_ticker"]
    quotes[2].notes = ["source=coingecko", "source=coingecko_markets"]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    # Live OKX and Bybit fill agree at 100; the 200 coin-level must not enter the group.
    assert report.findings == []


def test_scan_report_lists_every_group_member_price():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 120, now=NOW),
        q("bybit", "BTC/USDT", 130, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
    ]
    quotes[3].notes = [
        "source=coingecko",
        "filling_for=bybit",
        "source=coingecko_exchange_ticker",
        "cg_fill=venue_ticker",
    ]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    block = format_scan_report(report)
    assert block.count("======== 扫描预警") == 1
    assert "本组对比价格:" in block
    # all four comparison-group members appear with USD prices, once in the list
    assert "binance BTC/USDT spot  $100" in block
    assert "okx BTC-USDT spot  $100" in block
    assert "gate BTC/USDT spot  $120" in block
    assert "bybit BTC/USDT spot  $130" in block
    assert "非可交易填补" in block
    assert "CoinGecko" not in block
    assert "coingecko" not in block.lower()
    # names-only peer line is not a substitute for prices
    assert "对照平台: binance:BTC/USDT, okx:BTC-USDT" not in block
    text = format_alert(
        next(f for f in report.findings if f.alert_class == AlertClass.DEPEG and f.outlier.quote.venue == "gate"),
        report.scanned_at,
        report.timezone,
    )
    assert "本组对比价格:" in text
    assert "binance BTC/USDT spot  $100" in text
    assert "okx BTC-USDT spot  $100" in text
    assert "gate BTC/USDT spot  $120" in text
    assert "bybit BTC/USDT spot  $130" in text
    assert "非可交易填补" in text
    assert "CoinGecko" not in text
    assert "coingecko" not in text.lower()


def test_print_format_contains_timezone_and_percent():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 120, now=NOW),
    ]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    depegs = tradable_depegs(report)
    assert depegs
    text = format_alert(depegs[0], report.scanned_at, report.timezone)
    assert "Asia/Hong_Kong" in text or "Asia/Hong_Kong" in report.timezone
    assert "[预警]" in text
    assert "10" in text or "偏离" in text
    assert "gate" in text
    block = format_scan_report(report)
    assert "Asia/Hong_Kong" in block
    assert "======== 扫描预警" in block
    assert "======== 本轮预警结束 ========" in block
    assert "【asset:btc】" in block
    assert "gate" in block
    assert "DEPEG" in block
    # one token heading, not a top-level alarm per finding
    assert block.count("【asset:btc】") == 1
    assert block.count("======== 扫描预警") == 1
    # every compared venue/pair price is listed once under the token
    assert "本组对比价格:" in block
    assert "binance BTC/USDT spot  $100" in block
    assert "okx BTC-USDT spot  $100" in block
    assert "gate BTC/USDT spot  $120" in block


def test_print_report_merges_depeg_and_reference_under_one_token():
    # Non-CoinGecko aggregate still emits REFERENCE when explicitly opted in,
    # and is merged with DEPEG under the same token heading.
    from depeg_arb.models import PriceKind
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 120, now=NOW),
        q("index", "BTC-INDEX", 90, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
    ]
    cfg = make_cfg(include_aggregate_as_reference=True)
    report = scan_quotes(quotes, cfg, now=NOW)
    block = format_scan_report(report)
    assert block.count("【asset:btc】") == 1
    assert "DEPEG" in block and "REFERENCE" in block
    gate_idx = block.index("gate BTC/USDT")
    depeg_idx = block.index("DEPEG", gate_idx)
    ref_idx = block.index("REFERENCE")
    assert gate_idx < depeg_idx
    assert "REFERENCE" in block
    assert "本轮无预警" not in block
    # print_report emits the whole block once
    calls: list[str] = []

    def _capture(message, **kwargs):
        calls.append(message)

    import depeg_arb.scan.alerts as alerts_mod
    orig = alerts_mod.echo
    alerts_mod.echo = _capture
    try:
        out = print_report(report)
    finally:
        alerts_mod.echo = orig
    assert len(calls) == 1
    assert calls[0] == block
    assert out == [block]


def test_print_report_groups_usdt_and_usdc_under_same_token():
    quotes = [
        q("binance", "BTC/USDT", 120, now=NOW),
        q("binance", "BTC/USDC", 121, now=NOW, quote="USDC"),
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 100, now=NOW),
    ]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    block = format_scan_report(report)
    assert block.count("【asset:btc】") == 1
    assert "binance BTC/USDT" in block
    assert "binance BTC/USDC" in block


def test_print_report_no_alerts_heartbeat():
    quotes = [
        q("binance", "BTC/USDT", 100, now=NOW),
        q("okx", "BTC-USDT", 101, now=NOW),
    ]
    cfg = make_cfg()
    report = scan_quotes(quotes, cfg, now=NOW)
    report.fetch_errors = [{"venue": "bybit", "error": "geo", "status": 403}]
    block = format_scan_report(report)
    assert "本轮无预警" in block
    assert "======== 扫描预警" in block
    assert "======== 本轮预警结束 ========" in block
    assert "报价 " in block
    assert "bybit" in block
    assert "【" not in block
    calls: list[str] = []

    import depeg_arb.scan.alerts as alerts_mod
    orig = alerts_mod.echo
    alerts_mod.echo = lambda message, **kwargs: calls.append(message)
    try:
        print_report(report)
    finally:
        alerts_mod.echo = orig
    assert len(calls) == 1
    assert "本轮无预警" in calls[0]
