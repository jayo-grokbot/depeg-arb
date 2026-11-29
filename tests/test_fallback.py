from datetime import datetime, timezone
from decimal import Decimal

from depeg_arb.config import VenueConfig
from depeg_arb.fallback import apply_coingecko_fallback, identify_gaps
from depeg_arb.mapping.table import TokenTable
from depeg_arb.mapping.volume_filter import aggregate_volumes, apply_volume_filter
from depeg_arb.models import (
    AlertClass,
    CanonicalInstrument,
    MappingConfidence,
    MappingRecord,
    MarketType,
    PriceKind,
    TokenStatus,
)
from depeg_arb.scan.alerts import format_alert, scan_quotes, tradable_depegs
from depeg_arb.strategy.fetch_plan import FetchResult, VenueFetchResult
from tests.conftest import make_cfg, q

NOW = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)


def _cfg(**kwargs):
    venues = {
        "binance": VenueConfig(name="binance", enabled=True, market_types=["spot", "swap"]),
        "bybit": VenueConfig(name="bybit", enabled=True, market_types=["spot", "swap"]),
        "okx": VenueConfig(name="okx", enabled=True, market_types=["spot"]),
    }
    return make_cfg(venues=venues, coingecko_fallback=True, coingecko_enabled=False, **kwargs)


def _table(*, with_gecko=True):
    t = TokenTable()
    t.canonical["asset:btc"] = CanonicalInstrument(
        canonical_id="asset:btc",
        display_name="Bitcoin",
        kind="crypto_asset",
        coingecko_id="bitcoin" if with_gecko else "",
        status=TokenStatus.ACTIVE,
        aliases=["BTC"],
    )
    t.mappings["binance|BTC/USDT|spot"] = MappingRecord(
        venue="binance", venue_symbol="BTC/USDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT",
    )
    t.mappings["binance|BTC/USDT:USDT|swap"] = MappingRecord(
        venue="binance", venue_symbol="BTC/USDT:USDT", market_type=MarketType.SWAP,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT",
    )
    t.mappings["bybit|BTC/USDT|spot"] = MappingRecord(
        venue="bybit", venue_symbol="BTC/USDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT",
    )
    t.mappings["okx|BTC-USDT|spot"] = MappingRecord(
        venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT,
        canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT",
    )
    return t


class FakeGecko:
    last_errors: list = []

    def __init__(self, markets=None, tickers=None):
        self._markets = markets or {
            "bitcoin": {
                "id": "bitcoin",
                "current_price": 60000,
                "total_volume": 5_000_000_000,
                "_endpoint": "https://api.coingecko.com/api/v3/coins/markets",
            }
        }
        self._tickers = tickers if tickers is not None else {
            "binance_futures": [
                {
                    "coin_id": "bitcoin",
                    "base": "BTC",
                    "target": "USDT",
                    "last": 60100,
                    "converted_last": {"usd": 60100},
                    "converted_volume": {"usd": 2_000_000},
                    "is_stale": False,
                    "is_anomaly": False,
                    "_endpoint": "https://api.coingecko.com/api/v3/exchanges/binance_futures/tickers",
                    "_exchange_id": "binance_futures",
                }
            ],
            "bybit_spot": [
                {
                    "coin_id": "bitcoin",
                    "base": "BTC",
                    "target": "USDT",
                    "last": 59900,
                    "converted_last": {"usd": 59900},
                    "converted_volume": {"usd": 800_000},
                    "is_stale": False,
                    "is_anomaly": False,
                    "_endpoint": "https://api.coingecko.com/api/v3/exchanges/bybit_spot/tickers",
                    "_exchange_id": "bybit_spot",
                }
            ],
        }
        self.last_errors = []

    def fetch_markets(self, ids):
        return {k: v for k, v in self._markets.items() if k in set(ids)}

    def fetch_exchange_tickers(self, exchange_id, ids):
        return list(self._tickers.get(exchange_id) or [])


def _result(quotes, failed=()):
    per = []
    for v in failed:
        per.append(VenueFetchResult(venue=v, quotes=[], requested=1, error="403", error_status=403))
    venues_ok = {q.venue for q in quotes}
    for v in venues_ok:
        per.append(VenueFetchResult(venue=v, quotes=[q for q in quotes if q.venue == v], requested=1))
    return FetchResult(quotes=list(quotes), per_venue=per, fetched_at=NOW)


def test_identify_gaps_price_and_volume():
    cfg = _cfg()
    # only okx spot has both price and volume; binance spot has price but no volume
    quotes = [
        q("okx", "BTC-USDT", 100, volume="400000", now=NOW),
        q("binance", "BTC/USDT", 100, volume=None, now=NOW),
    ]
    gaps = set(identify_gaps(_result(quotes, failed=("bybit",)), cfg))
    assert ("okx", "spot") not in gaps
    assert ("binance", "spot") in gaps  # missing volume
    assert ("binance", "swap") in gaps  # missing price
    assert ("bybit", "spot") in gaps
    assert ("bybit", "swap") in gaps


def test_prefer_live_venue_data_no_fill_when_complete():
    cfg = _cfg()
    quotes = [
        q("binance", "BTC/USDT", 100, volume="100", now=NOW, market_type=MarketType.SPOT),
        q("binance", "BTC/USDT:USDT", 100, volume="100", now=NOW, market_type=MarketType.SWAP),
        q("bybit", "BTC/USDT", 100, volume="100", now=NOW, market_type=MarketType.SPOT),
        q("bybit", "BTC/USDT:USDT", 100, volume="100", now=NOW, market_type=MarketType.SWAP),
        q("okx", "BTC-USDT", 100, volume="100", now=NOW),
    ]
    result = _result(quotes)
    out = apply_coingecko_fallback(cfg, _table(), result, adapter=FakeGecko())
    assert all(not str(q.venue).startswith("coingecko") for q in out.quotes)
    assert all(q.venue != "coingecko" for q in out.quotes)


def test_no_fill_without_coingecko_id():
    cfg = _cfg()
    quotes = [q("okx", "BTC-USDT", 100, volume="100", now=NOW)]
    result = _result(quotes, failed=("binance", "bybit"))
    out = apply_coingecko_fallback(cfg, _table(with_gecko=False), result, adapter=FakeGecko())
    assert [q for q in out.quotes if "coingecko" in q.venue] == []


def test_fills_blocked_venues_as_non_tradable_reference():
    from depeg_arb.adapters.coingecko import is_coingecko_quote
    cfg = _cfg()
    quotes = [q("okx", "BTC-USDT", 100, volume="400000", now=NOW)]
    result = _result(quotes, failed=("binance", "bybit"))
    out = apply_coingecko_fallback(cfg, _table(), result, adapter=FakeGecko())
    cg = [qq for qq in out.quotes if is_coingecko_quote(qq)]
    assert cg
    assert all(qq.tradable is False for qq in cg)
    assert all("source=coingecko" in (qq.notes or []) for qq in cg)
    exchange = [
        qq
        for qq in cg
        if "source=coingecko_exchange_ticker" in (qq.notes or [])
        or "cg_fill=venue_ticker" in (qq.notes or [])
    ]
    venues_filled = {qq.venue for qq in exchange}
    assert "binance" in venues_filled
    assert "bybit" in venues_filled
    assert all(qq.venue in {"binance", "bybit"} for qq in exchange)
    # live okx quote stays
    assert any(qq.venue == "okx" and qq.tradable for qq in out.quotes)


def test_volume_adds_exchange_not_double_counts_total():
    table = _table()
    quotes = [
        q("okx", "BTC-USDT", 100, volume="400000", now=NOW),
        q(
            "coingecko:binance",
            "BTC/USDT",
            60100,
            volume="2000000",
            now=NOW,
            market_type=MarketType.SWAP,
            quote="USD",
            tradable=False,
            kind=PriceKind.AGGREGATE,
        ),
        q(
            "coingecko",
            "bitcoin",
            60000,
            volume="5000000000",
            now=NOW,
            quote="USD",
            tradable=False,
            kind=PriceKind.AGGREGATE,
        ),
    ]
    # attach notes the filter expects
    quotes[1].notes = ["source=coingecko", "filling_for=binance", "source=coingecko_exchange_ticker"]
    quotes[2].notes = ["source=coingecko", "source=coingecko_markets"]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT", "USD"])
    row = bd["asset:btc"]
    assert row.venue_usd == Decimal("400000")
    assert row.coingecko_exchange_usd == Decimal("2000000")
    assert row.coingecko_total_usd == Decimal("5000000000")
    # must not add global total on top of venue+exchange
    assert row.total_usd == Decimal("2400000")
    # 24h breakdown still records venue vs exchange vs coin-level portions.
    # Admission itself is per-pair 30d history; without venue_series nothing
    # is admitted, including CoinGecko 24h exchange volume.
    decisions = apply_volume_filter(table, bd, floor_usd=Decimal("1000000"))
    d = {x.canonical_id: x for x in decisions}
    assert d["asset:btc"].new_status != "active"
    assert "temporary_coingecko_total" not in (table.canonical["asset:btc"].volume_note or "")


def test_last_resort_coingecko_total_when_venues_failed():
    table = _table()
    quotes = [
        q("okx", "BTC-USDT", 100, volume="100000", now=NOW),  # well below floor
        q(
            "coingecko",
            "bitcoin",
            60000,
            volume="5000000000",
            now=NOW,
            quote="USD",
            tradable=False,
            kind=PriceKind.AGGREGATE,
        ),
    ]
    quotes[1].notes = ["source=coingecko", "source=coingecko_markets"]
    bd = aggregate_volumes(table, quotes, stable_quotes=["USDT", "USD"])
    assert bd["asset:btc"].total_usd == Decimal("100000")
    decisions = apply_volume_filter(table, bd, floor_usd=Decimal("1000000"))
    d = {x.canonical_id: x for x in decisions}["asset:btc"]
    # Coin-level CoinGecko total_volume must not qualify the token or a pair.
    assert d.new_status != "active"
    assert d.reason != "above_volume_floor_via_temporary_coingecko_total"
    assert "admission_used=temporary_coingecko_total_volume" not in (table.canonical["asset:btc"].volume_note or "")


def test_depeg_does_not_treat_coingecko_as_tradable_venue():
    quotes = [
        q("okx", "BTC-USDT", 100, now=NOW),
        q("gate", "BTC/USDT", 100, now=NOW),
        q("coingecko", "bitcoin", 130, now=NOW, tradable=False, kind=PriceKind.AGGREGATE, quote="USD"),
    ]
    quotes[2].notes = ["source=coingecko"]
    cfg = make_cfg(include_aggregate_as_reference=False)
    report = scan_quotes(quotes, cfg, now=NOW)
    assert all(f.alert_class != AlertClass.REFERENCE for f in report.findings)
    depegs = [f for f in report.findings if f.alert_class == AlertClass.DEPEG]
    assert depegs
    cg_findings = [f for f in depegs if f.outlier.quote.venue == "coingecko"]
    assert cg_findings
    text = format_alert(cg_findings[0], report.scanned_at, report.timezone)
    assert "CoinGecko" not in text
    assert "coingecko" not in text.lower()
    assert "binance" in text  # coin-level fill labeled as the missing venue
    assert "tradable=false" in text
    assert "非可交易填补" in text
    assert "DEPEG" in text
    assert "REFERENCE" not in text


def test_plain_depeg_print_has_no_coingecko_disclaimer():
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
    assert "CoinGecko" not in text
