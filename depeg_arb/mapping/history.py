"""30-day average daily USD volume across listed platforms.

Admission metric (default): arithmetic mean of daily venue sums over the last
`window_days` complete UTC calendar days (default 30), for days that actually
have data. Missing days are NOT treated as zero when the source was blocked
or the candle was unavailable — they are omitted from the mean and listed in
volume_note coverage.

Venue 1d klines (quote volume, stables ≈ 1 USD) are preferred. CoinGecko
`/coins/{id}/market_chart` is a temporary fill: those points are trailing-24h
snapshots (not hourly increments); we take one snapshot per complete UTC day
and average them. CoinGecko coin-level volume is a global aggregate and is
never added on top of venue sums. It is used as last-resort admission when
venue history is missing or listed venues were blocked.

Docs:
- Binance spot klines: https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints
- Gate candlesticks: https://www.gate.com/docs/developers/apiv4/en/#market-candlesticks
- Bitget candles: https://www.bitget.com/api-doc/spot/market/Get-Candlesticks
- Kraken spot OHLC: https://docs.kraken.com/api/docs/rest-api/get-ohlc-data
- Kraken futures candles: https://docs.kraken.com/api-reference/candles/market-candles
- OKX history-candles: https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history
- Bybit kline: https://bybit-exchange.github.io/docs/v5/market/kline
- Hyperliquid candleSnapshot: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
- Lighter candles: https://docs.lighter.xyz/api/candlesticks/candles
- Aster (Binance-shaped): https://docs.asterdex.com/for-developers/aster-api/api-documentation
- CoinGecko market_chart: https://docs.coingecko.com/reference/coins-id-market-chart
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable, Optional

from ..adapters.common import RestClient, dec
from ..adapters.coingecko import is_coingecko_quote
from ..config import AppConfig, VenueConfig
from ..http_util import GeoRestrictedError, HttpError
from ..mapping.table import TokenTable
from ..mapping.volume_filter import VolumeBreakdown
from ..models import MappingConfidence, MappingStatus, MarketType, jsonable, is_table_market_type


STABLE_DEFAULT = ["USDT", "USDC", "USD", "FDUSD", "USDE", "DAI"]


def complete_window(window_days: int, *, today: date | None = None) -> list[date]:
    """Last `window_days` complete UTC calendar days, oldest first (excludes today)."""
    today = today or datetime.now(timezone.utc).date()
    return [today - timedelta(days=i) for i in range(window_days, 0, -1)]


def average_available(
    daily: dict[date, Decimal],
    window: Iterable[date],
) -> tuple[Decimal, int, list[date]]:
    """Mean over days that have a value. Missing days are omitted, not zeroed."""
    used = []
    missing = []
    for d in window:
        if d in daily and daily[d] is not None:
            used.append(daily[d])
        else:
            missing.append(d)
    if not used:
        return Decimal(0), 0, missing
    avg = sum(used, Decimal(0)) / Decimal(len(used))
    return avg, len(used), missing


def pair_average_usd(
    series: "VenueDaySeries",
    window_days: int = 30,
    *,
    today: date | None = None,
) -> tuple[Decimal, int, list[date], str]:
    """30-day arithmetic mean of one trading pair's daily USD volume.

    Missing days are omitted, not zeroed. A blocked or empty series is not
    treated as zero volume; the source is "blocked" or "no_history".
    """
    if getattr(series, "blocked", False):
        return Decimal(0), 0, [], "blocked"
    if not getattr(series, "days", None):
        return Decimal(0), 0, [], "no_history"
    window = complete_window(window_days, today=today)
    avg, n, missing = average_available(series.days, window)
    if n <= 0:
        return Decimal(0), 0, missing, "no_history"
    return avg, n, missing, "venue_klines_30d"


def _day_from_ms(ts_ms: int | float) -> date:
    return datetime.fromtimestamp(int(ts_ms) / 1000, tz=timezone.utc).date()


def _day_from_sec(ts: int | float) -> date:
    # some APIs use seconds, some ms
    t = float(ts)
    if t > 10_000_000_000:
        t = t / 1000.0
    return datetime.fromtimestamp(int(t), tz=timezone.utc).date()


def parse_binance_style_klines(rows: Any) -> dict[date, Decimal]:
    """[openTime, o, h, l, c, volume, closeTime, quoteAssetVolume, ...]."""
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        try:
            day = _day_from_ms(row[0])
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row[7])
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_gate_spot_candles(rows: Any) -> dict[date, Decimal]:
    """[timestamp, quote_volume, close, high, low, open, base_volume, ...]."""
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        try:
            day = _day_from_sec(row[0])
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row[1])
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_gate_futures_candles(rows: Any) -> dict[date, Decimal]:
    """Objects or lists with `t` and `sum` (quote volume) when present."""
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if isinstance(row, dict):
            ts = row.get("t") or row.get("time")
            vol = dec(row.get("sum"))  # official: trading amount in quote? skip if missing
            if ts is None or vol is None:
                continue
            try:
                day = _day_from_sec(ts)
            except (TypeError, ValueError, OSError):
                continue
            out[day] = vol
        elif isinstance(row, (list, tuple)) and len(row) >= 7:
            # some gate futures responses: t,v,c,h,l,o,sum
            try:
                day = _day_from_sec(row[0])
            except (TypeError, ValueError, OSError):
                continue
            vol = dec(row[6]) if len(row) > 6 else None
            if vol is None:
                continue
            out[day] = vol
    return out


def parse_bitget_candles(rows: Any) -> dict[date, Decimal]:
    """[ts, open, high, low, close, baseVol, quoteVol, usdtVol]."""
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            continue
        try:
            day = _day_from_sec(row[0])
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row[7]) if len(row) > 7 else dec(row[6])
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_okx_candles(rows: Any) -> dict[date, Decimal]:
    """[ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]."""
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        try:
            day = _day_from_sec(row[0])
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row[7])
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_bybit_klines(rows: Any) -> dict[date, Decimal]:
    """[start, open, high, low, close, volume, turnover]."""
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            continue
        try:
            day = _day_from_sec(row[0])
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row[6])
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_kraken_ohlc(data: Any, *, close_is_usd: bool = True) -> dict[date, Decimal]:
    """Kraken volume is in base; convert with typical price (vwap or close)."""
    out: dict[date, Decimal] = {}
    rows = []
    if isinstance(data, dict):
        result = data.get("result") or {}
        for k, v in result.items():
            if k == "last":
                continue
            if isinstance(v, list):
                rows = v
                break
    elif isinstance(data, list):
        rows = data
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            continue
        try:
            day = _day_from_sec(row[0])
        except (TypeError, ValueError, OSError):
            continue
        base_vol = dec(row[6])
        px = dec(row[5]) or dec(row[4])  # vwap then close
        if base_vol is None or px is None:
            continue
        out[day] = base_vol * px if close_is_usd else base_vol
    return out


def parse_hyperliquid_candles(rows: Any) -> dict[date, Decimal]:
    """Official candleSnapshot: `n` is trade count, `v` is base volume.

    USD notional is `v *` typical price (close `c`, or vwap if present).
    Never treat `n` as volume. A true quote/notional field is used only when
    it exists under a notional name (not `n`).
    """
    out: dict[date, Decimal] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = row.get("t") or row.get("T")
        if ts is None:
            continue
        try:
            day = _day_from_sec(ts)
        except (TypeError, ValueError, OSError):
            continue
        vol = None
        for key in ("quote_volume", "quoteVolume", "notional"):
            vol = dec(row.get(key))
            if vol is not None:
                break
        if vol is None:
            base = dec(row.get("v"))
            px = dec(row.get("c")) or dec(row.get("vwap"))
            if base is not None and px is not None:
                vol = base * px
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_lighter_candles(data: Any) -> dict[date, Decimal]:
    """Lighter GET /api/v1/candles: `v` is base volume, `V` is quote notional.

    Prefer `V`. If it is missing, use `v * c`. Never treat `i` or `n` as volume.
    """
    out: dict[date, Decimal] = {}
    rows = []
    if isinstance(data, dict):
        raw = data.get("c") or data.get("candles") or data.get("data") or []
        rows = raw if isinstance(raw, list) else []
    elif isinstance(data, list):
        rows = data
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = row.get("t") or row.get("T") or row.get("time")
        if ts is None:
            continue
        try:
            day = _day_from_sec(ts)
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row.get("V")) or dec(row.get("quote_volume"))
        if vol is None:
            base = dec(row.get("v"))
            px = dec(row.get("c"))
            if base is not None and px is not None:
                vol = base * px
        if vol is None:
            continue
        out[day] = vol
    return out


def parse_kraken_futures_candles(data: Any) -> dict[date, Decimal]:
    """Kraken Futures GET /api/charts/v1/{tick_type}/{symbol}/{resolution}.

    `volume` is base size; USD notional is volume * close.
    """
    out: dict[date, Decimal] = {}
    rows = []
    if isinstance(data, dict):
        raw = data.get("candles") or data.get("data") or []
        rows = raw if isinstance(raw, list) else []
    elif isinstance(data, list):
        rows = data
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = row.get("time") or row.get("t")
        if ts is None:
            continue
        try:
            day = _day_from_sec(ts)
        except (TypeError, ValueError, OSError):
            continue
        base = dec(row.get("volume"))
        px = dec(row.get("close")) or dec(row.get("c"))
        if base is None or px is None:
            continue
        out[day] = base * px
    return out


@dataclass
class VenueDaySeries:
    venue: str
    market_type: str
    symbol: str
    days: dict[date, Decimal] = field(default_factory=dict)
    source: str = "venue"
    error: Optional[str] = None
    error_status: Optional[int] = None
    blocked: bool = False
    endpoint: Optional[str] = None


@dataclass
class HistoryBreakdown:
    canonical_id: str
    avg_usd: Decimal
    days_used: int
    window_days: int
    missing_days: list[date]
    volume_24h_usd: Optional[Decimal] = None
    venue_usd_avg: Decimal = field(default_factory=lambda: Decimal(0))
    coingecko_usd_avg: Decimal = field(default_factory=lambda: Decimal(0))
    admission_source: str = "venues_only"
    venues_contributed: list[str] = field(default_factory=list)
    blocked_venues: list[str] = field(default_factory=list)
    note: str = ""

    def as_volume_breakdown(self) -> VolumeBreakdown:
        return VolumeBreakdown(
            canonical_id=self.canonical_id,
            total_usd=self.avg_usd,
            venue_usd=self.venue_usd_avg,
            coingecko_exchange_usd=Decimal(0),
            coingecko_total_usd=self.coingecko_usd_avg,
            admission_source=self.admission_source,
            parts=[{"venue": v, "source": "venue_klines_30d"} for v in self.venues_contributed],
            missing_venues=list(self.blocked_venues),
            mapped_venues=len(self.venues_contributed) + len(self.blocked_venues),
            venues_with_volume=len(self.venues_contributed),
            note=self.note,
        )


def merge_canonical_history(
    canonical_id: str,
    series: list[VenueDaySeries],
    *,
    window_days: int = 30,
    today: date | None = None,
    cg_days: Optional[dict[date, Decimal]] = None,
    volume_24h_diagnostic: Optional[Decimal] = None,
) -> HistoryBreakdown:
    window = complete_window(window_days, today=today)
    venue_daily: dict[date, Decimal] = {}
    contributed: set[str] = set()
    blocked: list[str] = []
    for s in series:
        label = f"{s.venue}/{s.market_type}"
        if s.blocked or s.error_status in {403, 451}:
            if label not in blocked:
                blocked.append(label)
            continue
        if not s.days:
            if s.error:
                if label not in blocked:
                    blocked.append(label)
            continue
        contributed.add(label)
        for d, v in s.days.items():
            if v is None:
                continue
            venue_daily[d] = venue_daily.get(d, Decimal(0)) + v

    venue_avg, venue_n, venue_missing = average_available(venue_daily, window)
    cg_days = cg_days or {}
    cg_avg, cg_n, _cg_missing = average_available(cg_days, window)

    # Last complete day's venue sum (diagnostic 24h if no ticker 24h was passed).
    last_day = window[-1] if window else None
    vol_24h = volume_24h_diagnostic
    if vol_24h is None and last_day and last_day in venue_daily:
        vol_24h = venue_daily[last_day]
    elif vol_24h is None and last_day and last_day in cg_days:
        vol_24h = cg_days[last_day]

    admission = venue_avg
    source = "venues_only"
    # Do not treat blocked venues as zero and never add CG global volume on top
    # of venue sums. CG is last-resort when we have no venue days, or when
    # listed venues were blocked and the caller later sees venue_avg < floor.
    if venue_n == 0 and cg_avg > 0:
        admission = cg_avg
        source = "temporary_coingecko_market_chart"
    elif blocked and cg_avg > 0:
        source = "venues_only; blocked_venues_not_zeroed; coingecko_total_available"

    missing_s = ",".join(d.isoformat() for d in venue_missing[:5])
    if len(venue_missing) > 5:
        missing_s += "..."
    note = (
        f"window_days={window_days}; days_used={venue_n if source.startswith('venues') or venue_n else cg_n}/{window_days}; "
        f"missing_days_omitted_not_zeroed={missing_s or 'none'}; "
        f"venue_30d_avg_usd={format(venue_avg, 'f')}; "
        f"coingecko_30d_avg_usd={format(cg_avg, 'f')}; "
        f"admission_usd={format(admission, 'f')}; admission_source={source}; "
        f"venues={','.join(sorted(contributed)) or 'none'}; "
        f"blocked={','.join(blocked) or 'none'}; "
        "spot_and_perp_both_counted; stables_assumed_1_usd; not_unique_flow"
    )
    used_days = venue_n if admission == venue_avg and venue_n else (cg_n if source.startswith("temporary_coingecko") else venue_n)
    return HistoryBreakdown(
        canonical_id=canonical_id,
        avg_usd=admission,
        days_used=used_days,
        window_days=window_days,
        missing_days=venue_missing if venue_n else _cg_missing_days(cg_days, window),
        volume_24h_usd=vol_24h,
        venue_usd_avg=venue_avg,
        coingecko_usd_avg=cg_avg,
        admission_source=source,
        venues_contributed=sorted(contributed),
        blocked_venues=blocked,
        note=note,
    )


def _cg_missing_days(cg_days: dict[date, Decimal], window: list[date]) -> list[date]:
    return [d for d in window if d not in cg_days]


class HistoryFetcher:
    """Fetch official 1d candles for mapped instruments. Stops a book after geo-block."""

    def __init__(self, cfg: AppConfig, adapters: list | None = None):
        self.cfg = cfg
        self.adapters = {getattr(a, "name", ""): a for a in (adapters or [])}
        self.blocked: set[tuple[str, str]] = set()  # (venue, market_type)
        self.errors: list[dict[str, Any]] = []
        self._clients: dict[str, RestClient] = {}

    def _client_for(self, venue: str, path: str = "") -> tuple[RestClient, VenueConfig] | None:
        vcfg = (self.cfg.venues or {}).get(venue)
        if vcfg is None:
            return None
        key = venue
        if venue == "binance":
            # fapi/dapi may use futures_https_proxy; spot klines stay direct.
            key = "binance:futures" if str(path).startswith(("/fapi/", "/dapi/")) else "binance:spot"
        if key not in self._clients:
            adapter = self.adapters.get(venue)
            if venue == "binance" and key == "binance:futures":
                if adapter is not None and hasattr(adapter, "fut_client"):
                    self._clients[key] = adapter.fut_client
                else:
                    self._clients[key] = RestClient(replace(vcfg, https_proxy=getattr(vcfg, "futures_https_proxy", None)))
            elif venue == "binance":
                if adapter is not None and hasattr(adapter, "spot_client"):
                    self._clients[key] = adapter.spot_client
                else:
                    self._clients[key] = RestClient(replace(vcfg, https_proxy=None))
            elif adapter is not None and hasattr(adapter, "client"):
                self._clients[key] = adapter.client
            else:
                self._clients[key] = RestClient(vcfg)
        return self._clients[key], vcfg

    def fetch_series(self, rec, limit: int = 31) -> VenueDaySeries:
        venue = rec.venue
        mt = rec.market_type.value if hasattr(rec.market_type, "value") else str(rec.market_type)
        symbol = rec.venue_instrument_id or rec.venue_symbol
        base = VenueDaySeries(venue=venue, market_type=mt, symbol=symbol or "")
        if (venue, mt) in self.blocked:
            base.blocked = True
            base.error = "venue_market_blocked"
            return base
        fn = {
            ("binance", "spot"): self._binance_spot,
            ("binance", "swap"): self._binance_swap,
            ("gate", "spot"): self._gate_spot,
            ("gate", "swap"): self._gate_swap,
            ("bitget", "spot"): self._bitget_spot,
            ("bitget", "swap"): self._bitget_swap,
            ("okx", "spot"): self._okx,
            ("okx", "swap"): self._okx,
            ("kraken", "spot"): self._kraken_spot,
            ("kraken", "swap"): self._kraken_swap,
            ("bybit", "spot"): self._bybit,
            ("bybit", "swap"): self._bybit,
            ("aster", "swap"): self._aster,
            ("hyperliquid", "swap"): self._hyperliquid,
            ("lighter", "swap"): self._lighter,
        }.get((venue, mt))
        if fn is None:
            base.error = "no_official_history_endpoint"
            return base
        try:
            days, endpoint = fn(rec, limit=limit)
            base.days = days
            base.endpoint = endpoint
        except (GeoRestrictedError, HttpError) as exc:
            status = getattr(exc, "status", None)
            base.error = str(exc)
            base.error_status = status
            if status in {403, 451} or isinstance(exc, GeoRestrictedError):
                base.blocked = True
                self.blocked.add((venue, mt))
            self.errors.append({"venue": venue, "market_type": mt, "symbol": symbol, "status": status, "error": type(exc).__name__})
        except Exception as exc:
            base.error = type(exc).__name__
            self.errors.append({"venue": venue, "market_type": mt, "symbol": symbol, "error": type(exc).__name__})
        return base

    def _get(self, venue: str, bases: list[str], path: str, params=None):
        pair = self._client_for(venue, path)
        if pair is None:
            raise RuntimeError(f"no_venue_config:{venue}")
        client, _ = pair
        return client.get(bases, path, params=params)

    def _binance_spot(self, rec, limit=31):
        vcfg = self.cfg.venues["binance"]
        symbol = rec.venue_instrument_id or (rec.base_native or "") + (rec.quote or rec.quote_native or "")
        res = self._get("binance", list(vcfg.base_urls), "/api/v3/klines", {"symbol": symbol, "interval": "1d", "limit": limit})
        return parse_binance_style_klines(res.data), res.endpoint_used

    def _binance_swap(self, rec, limit=31):
        vcfg = self.cfg.venues["binance"]
        bases = list(vcfg.futures_base_urls)
        symbol = rec.venue_instrument_id or (rec.base_native or "") + (rec.quote or "")
        res = self._get("binance", bases, "/fapi/v1/klines", {"symbol": symbol, "interval": "1d", "limit": limit})
        return parse_binance_style_klines(res.data), res.endpoint_used

    def _gate_spot(self, rec, limit=31):
        vcfg = self.cfg.venues["gate"]
        pair = rec.venue_instrument_id or f"{rec.base_native}_{rec.quote or rec.quote_native}"
        res = self._get("gate", list(vcfg.base_urls), "/api/v4/spot/candlesticks", {"currency_pair": pair, "interval": "1d", "limit": limit})
        return parse_gate_spot_candles(res.data), res.endpoint_used

    def _gate_swap(self, rec, limit=31):
        vcfg = self.cfg.venues["gate"]
        pair = rec.venue_instrument_id or rec.venue_symbol
        res = self._get("gate", list(vcfg.futures_base_urls or vcfg.base_urls), "/api/v4/futures/usdt/candlesticks", {"contract": pair, "interval": "1d", "limit": limit})
        return parse_gate_futures_candles(res.data), res.endpoint_used

    def _bitget_spot(self, rec, limit=31):
        vcfg = self.cfg.venues["bitget"]
        symbol = rec.venue_instrument_id or rec.venue_symbol.replace("/", "")
        res = self._get("bitget", list(vcfg.base_urls), "/api/v2/spot/market/candles", {"symbol": symbol, "granularity": "1day", "limit": str(limit)})
        data = res.data
        rows = (data.get("data") if isinstance(data, dict) else data) or []
        return parse_bitget_candles(rows), res.endpoint_used

    def _bitget_swap(self, rec, limit=31):
        vcfg = self.cfg.venues["bitget"]
        symbol = rec.venue_instrument_id or rec.venue_symbol.replace("/", "")
        res = self._get(
            "bitget",
            list(vcfg.futures_base_urls or vcfg.base_urls),
            "/api/v2/mix/market/candles",
            {"symbol": symbol, "productType": "USDT-FUTURES", "granularity": "1D", "limit": str(limit)},
        )
        data = res.data
        rows = (data.get("data") if isinstance(data, dict) else data) or []
        return parse_bitget_candles(rows), res.endpoint_used

    def _okx(self, rec, limit=31):
        vcfg = self.cfg.venues["okx"]
        inst_id = rec.venue_instrument_id or rec.venue_symbol.replace("/", "-")
        res = self._get("okx", list(vcfg.base_urls), "/api/v5/market/history-candles", {"instId": inst_id, "bar": "1D", "limit": str(limit)})
        data = res.data
        rows = (data.get("data") if isinstance(data, dict) else data) or []
        return parse_okx_candles(rows), res.endpoint_used

    def _kraken_spot(self, rec, limit=31):
        vcfg = self.cfg.venues["kraken"]
        pair = rec.venue_instrument_id or rec.venue_symbol.replace("/", "")
        res = self._get("kraken", list(vcfg.base_urls), "/0/public/OHLC", {"pair": pair, "interval": 1440})
        return parse_kraken_ohlc(res.data), res.endpoint_used

    def _kraken_swap(self, rec, limit=31):
        vcfg = self.cfg.venues["kraken"]
        symbol = rec.venue_instrument_id or rec.venue_symbol
        res = self._get(
            "kraken",
            list(vcfg.futures_base_urls or vcfg.base_urls),
            f"/api/charts/v1/trade/{symbol}/1d",
            {"count": int(limit)},
        )
        return parse_kraken_futures_candles(res.data), res.endpoint_used

    def _bybit(self, rec, limit=31):
        vcfg = self.cfg.venues["bybit"]
        mt = rec.market_type.value if hasattr(rec.market_type, "value") else str(rec.market_type)
        category = "spot" if mt == "spot" else "linear"
        symbol = rec.venue_instrument_id or rec.venue_symbol.replace("/", "").replace(":", "")
        res = self._get("bybit", list(vcfg.base_urls if mt == "spot" else (vcfg.futures_base_urls or vcfg.base_urls)), "/v5/market/kline", {"category": category, "symbol": symbol, "interval": "D", "limit": str(limit)})
        data = res.data if isinstance(res.data, dict) else {}
        rows = ((data.get("result") or {}).get("list") if isinstance(data.get("result"), dict) else None) or []
        return parse_bybit_klines(rows), res.endpoint_used

    def _aster(self, rec, limit=31):
        vcfg = self.cfg.venues["aster"]
        symbol = rec.venue_instrument_id or rec.venue_symbol.replace("/", "")
        res = self._get("aster", list(vcfg.base_urls), "/fapi/v1/klines", {"symbol": symbol, "interval": "1d", "limit": limit})
        return parse_binance_style_klines(res.data), res.endpoint_used

    def _hyperliquid(self, rec, limit=31):
        vcfg = self.cfg.venues["hyperliquid"]
        pair = self._client_for("hyperliquid")
        if pair is None:
            raise RuntimeError("no_hyperliquid")
        client, _ = pair
        coin = rec.base_native or rec.venue_instrument_id or rec.venue_symbol
        end = int(datetime.now(timezone.utc).timestamp() * 1000)
        start = end - (limit + 2) * 86400 * 1000
        # official POST /info candleSnapshot
        res = client.post(
            list(vcfg.base_urls),
            "/info",
            json_body={"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start, "endTime": end}},
        )
        return parse_hyperliquid_candles(res.data), res.endpoint_used

    def _lighter(self, rec, limit=31):
        vcfg = self.cfg.venues["lighter"]
        market_id = rec.venue_instrument_id or rec.venue_symbol
        end = int(datetime.now(timezone.utc).timestamp() * 1000)
        start = end - (int(limit) + 2) * 86400 * 1000
        res = self._get(
            "lighter",
            list(vcfg.base_urls),
            "/api/v1/candles",
            {
                "market_id": market_id,
                "resolution": "1d",
                "start_timestamp": start,
                "end_timestamp": end,
                "count_back": int(limit),
            },
        )
        return parse_lighter_candles(res.data), res.endpoint_used


def _stable_quote(rec, stables: set[str]) -> bool:
    q = (getattr(rec, "quote", None) or getattr(rec, "quote_native", None) or "").upper()
    if q in stables:
        return True
    # venue_symbol like BTC/USDT or BTC-USDT-SWAP
    sym = (rec.venue_symbol or "").upper()
    return any(s in sym for s in stables)


def collect_mapped_instruments(table: TokenTable, stables: list[str]) -> list:
    """CEX/perp instruments only. On-chain mappings use the 10d pool path later."""
    from .onchain_subset import ONCHAIN_VENUES

    want = {s.upper() for s in stables}
    out = []
    for rec in table.mappings.values():
        if rec.confidence != MappingConfidence.CANONICAL:
            continue
        if rec.status == MappingStatus.DELISTED:
            continue
        if not is_table_market_type(rec.market_type):
            continue
        if rec.canonical_id not in table.canonical:
            continue
        if (rec.venue or "").lower() in ONCHAIN_VENUES:
            continue
        if not _stable_quote(rec, want):
            continue
        out.append(rec)
    return out


REVIEW_HISTORY_CANONICAL_ID = "review:pending"


def _market_type_value(mt) -> str:
    return mt.value if hasattr(mt, "value") else str(mt or "")


def history_target_from_review_item(item: dict[str, Any]):
    """Minimal record HistoryFetcher.fetch_series can use (not a table mapping)."""
    from types import SimpleNamespace

    mt = item.get("market_type") or "spot"
    if hasattr(mt, "value"):
        mt_val = mt.value
        mt_obj = mt
    else:
        mt_val = str(mt)
        try:
            mt_obj = MarketType(mt_val)
        except Exception:
            mt_obj = mt_val
    quote = item.get("quote_native") or item.get("quote")
    return SimpleNamespace(
        venue=str(item.get("venue") or "").lower(),
        venue_symbol=str(item.get("venue_symbol") or ""),
        market_type=mt_obj,
        venue_instrument_id=item.get("venue_instrument_id") or None,
        base_native=item.get("base_native"),
        quote=quote,
        quote_native=quote,
        canonical_id=str(item.get("suggested_canonical_id") or REVIEW_HISTORY_CANONICAL_ID),
    )


def _lookup_cached_series(fetch_cache, venue: str, market_type: str, *symbols: str) -> VenueDaySeries:
    """Replay lookup that does not fail the rebuild if a review key is absent."""
    last_exc = None
    seen: set[str] = set()
    for raw in symbols:
        sym = str(raw or "")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        try:
            return fetch_cache.require_history_series(venue, market_type, sym)
        except Exception as exc:
            last_exc = exc
            if type(exc).__name__ != "MappingCacheMiss":
                raise
    return VenueDaySeries(
        venue=venue,
        market_type=market_type,
        symbol=next((str(s) for s in symbols if s), ""),
        days={},
        error="no_history" if last_exc is None else "cache_miss",
    )


def _index_review_series(rec, series: VenueDaySeries) -> dict[tuple[str, str, str], VenueDaySeries]:
    mt = _market_type_value(rec.market_type)
    out: dict[tuple[str, str, str], VenueDaySeries] = {}
    for sym in (rec.venue_symbol, rec.venue_instrument_id, getattr(series, "symbol", None)):
        if sym:
            out[(rec.venue, str(sym), mt)] = series
    return out


def review_history_for_cache(
    series_by_key: dict[tuple[str, str, str], VenueDaySeries],
) -> dict[str, list[VenueDaySeries]]:
    unique: list[VenueDaySeries] = []
    seen: set[int] = set()
    for series in series_by_key.values():
        sid = id(series)
        if sid in seen:
            continue
        seen.add(sid)
        unique.append(series)
    return {REVIEW_HISTORY_CANONICAL_ID: unique} if unique else {}


def fetch_review_candidate_history(
    cfg: AppConfig,
    items: list[dict[str, Any]],
    *,
    adapters=None,
    fetcher: HistoryFetcher | None = None,
    concurrency: int | None = None,
    fetch_cache=None,
) -> dict[tuple[str, str, str], VenueDaySeries]:
    """Official 1d klines for review candidates. Reuses HistoryFetcher; same metric path."""
    recs = [history_target_from_review_item(item) for item in (items or [])]
    out: dict[tuple[str, str, str], VenueDaySeries] = {}
    if not recs:
        return out
    if fetch_cache is not None and getattr(fetch_cache, "is_replay", False):
        for rec in recs:
            mt = _market_type_value(rec.market_type)
            series = _lookup_cached_series(
                fetch_cache,
                rec.venue,
                mt,
                rec.venue_instrument_id,
                rec.venue_symbol,
            )
            out.update(_index_review_series(rec, series))
        return out
    fetcher = fetcher or HistoryFetcher(cfg, adapters)
    workers = max(1, int(concurrency or cfg.fetch_concurrency or 4))
    limit = int(cfg.volume_window_days or 30) + 1

    def _one(rec):
        return rec, fetcher.fetch_series(rec, limit=limit)

    if workers == 1:
        done = [_one(r) for r in recs]
    else:
        done = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_one, r) for r in recs]
            for fut in as_completed(futs):
                done.append(fut.result())
    for rec, series in done:
        out.update(_index_review_series(rec, series))
    return out


def fetch_all_venue_history(
    cfg: AppConfig,
    table: TokenTable,
    *,
    adapters=None,
    fetcher: HistoryFetcher | None = None,
    concurrency: int | None = None,
    fetch_cache=None,
    extra_series: dict[str, list[VenueDaySeries]] | None = None,
) -> dict[str, list[VenueDaySeries]]:
    recs = collect_mapped_instruments(table, cfg.stable_quotes or STABLE_DEFAULT)
    if fetch_cache is not None and getattr(fetch_cache, "is_replay", False):
        out: dict[str, list[VenueDaySeries]] = {}
        for rec in recs:
            mt = rec.market_type.value if hasattr(rec.market_type, "value") else str(rec.market_type)
            symbol = rec.venue_instrument_id or rec.venue_symbol or ""
            series = fetch_cache.require_history_series(rec.venue, mt, symbol)
            out.setdefault(rec.canonical_id, []).append(series)
        return out
    fetcher = fetcher or HistoryFetcher(cfg, adapters)
    out: dict[str, list[VenueDaySeries]] = {}
    workers = max(1, int(concurrency or cfg.fetch_concurrency or 4))

    def _one(rec):
        return rec.canonical_id, fetcher.fetch_series(rec, limit=int(cfg.volume_window_days) + 1)

    if workers == 1:
        done = [_one(r) for r in recs]
    else:
        done = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_one, r) for r in recs]
            for fut in as_completed(futs):
                done.append(fut.result())
    for cid, series in done:
        out.setdefault(cid, []).append(series)
    if extra_series:
        for cid, series_list in extra_series.items():
            out.setdefault(cid, []).extend(series_list)
    if fetch_cache is not None and getattr(fetch_cache, "is_record", False):
        fetch_cache.save_history(out)
    return out


def build_history_breakdowns(
    table: TokenTable,
    venue_series: dict[str, list[VenueDaySeries]],
    *,
    window_days: int,
    cg_by_canonical: Optional[dict[str, dict[date, Decimal]]] = None,
    volume_24h_by_canonical: Optional[dict[str, Decimal]] = None,
    today: date | None = None,
) -> dict[str, HistoryBreakdown]:
    cg_by_canonical = cg_by_canonical or {}
    volume_24h_by_canonical = volume_24h_by_canonical or {}
    out: dict[str, HistoryBreakdown] = {}
    for cid in table.canonical:
        out[cid] = merge_canonical_history(
            cid,
            venue_series.get(cid) or [],
            window_days=window_days,
            today=today,
            cg_days=cg_by_canonical.get(cid),
            volume_24h_diagnostic=volume_24h_by_canonical.get(cid),
        )
    return out
