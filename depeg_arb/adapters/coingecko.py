"""Official CoinGecko market data: temporary NON-TRADABLE fallback.

Docs:
- https://docs.coingecko.com/reference/simple-price
- https://docs.coingecko.com/reference/coins-markets
- https://docs.coingecko.com/reference/exchanges-id-tickers
- https://docs.coingecko.com/reference/derivatives-exchanges-id
  (use this for derivatives exchange ids such as binance_futures; official
  /exchanges/{id}/tickers is documented to be the spot-style list and can
  return HTTP 200 with an empty tickers array for those ids)

Default host: https://api.coingecko.com/api/v3
Pro host:     https://pro-api.coingecko.com/api/v3  (when a pro key is set)

All quotes are tradable=false, price_kind=aggregate, notes include
source=coingecko. They fill holes when a venue is blocked or a field is
missing; they are never treated as an executable book.
"""

from __future__ import annotations

import os
import time
from typing import Any, Iterable, Optional

from ..config import COINGECKO_DEMO_BASE, COINGECKO_PRO_BASE, VenueConfig
from ..models import MarketType, PriceKind, PriceQuote, VenueInstrument, utcnow
from ..retryutil import retry_call
from .common import RestClient, dec


# Official CoinGecko exchange identifiers (see /exchanges/list).
# Used only to substitute volume/price when our direct venue call failed.
CG_EXCHANGE_IDS: dict[tuple[str, str], str] = {
    ("binance", "spot"): "binance",
    ("binance", "swap"): "binance_futures",
    ("binance", "future"): "binance_futures",
    ("bybit", "spot"): "bybit_spot",
    ("bybit", "swap"): "bybit",
    ("bybit", "future"): "bybit",
    ("okx", "spot"): "okex",
    ("okx", "swap"): "okex_swap",
    ("okx", "future"): "okex_swap",
    ("gate", "spot"): "gate",
    ("gate", "swap"): "gate_futures",  # may 404; caller ignores a failed id
    ("bitget", "spot"): "bitget",
    ("bitget", "swap"): "bitget_futures",
    ("kraken", "spot"): "kraken",
    ("kraken", "swap"): "kraken_futures",
    ("hyperliquid", "swap"): "hyperliquid",
    ("aster", "swap"): "aster",
    ("lighter", "swap"): "lighter",
}

# Official /derivatives/exchanges/list ids used for swap/future in CG_EXCHANGE_IDS.
# /exchanges/{id}/tickers is the wrong route for these (200 + empty tickers).
CG_DERIVATIVE_EXCHANGE_IDS = frozenset(
    ex_id for (venue, mt), ex_id in CG_EXCHANGE_IDS.items() if mt in {"swap", "future"}
)


def is_derivative_exchange_id(exchange_id: str) -> bool:
    return (exchange_id or "") in CG_DERIVATIVE_EXCHANGE_IDS


STABLE_TARGETS = {"USDT", "USDC", "USD", "FDUSD", "USDE", "DAI", "USDTE", "USDCE"}

# CoinGecko /coins/list platform ids -> our chain names. Only documented public ids.
CG_PLATFORM_TO_CHAIN = {
    "ethereum": "ethereum",
    "solana": "solana",
    "binance-smart-chain": "bsc",
    "polygon-pos": "polygon",
    "arbitrum-one": "arbitrum",
    "optimistic-ethereum": "optimism",
    "base": "base",
    "avalanche": "avalanche",
}


def is_coingecko_quote(quote: Any) -> bool:
    venue = getattr(quote, "venue", "") or ""
    if venue == "coingecko" or str(venue).startswith("coingecko:"):
        return True
    notes = getattr(quote, "notes", None) or []
    return any(str(n).startswith("source=coingecko") for n in notes)


def coingecko_api_headers() -> dict[str, str]:
    """Build official API key headers from env. Never log the values."""
    headers = {"Accept": "application/json"}
    pro = os.environ.get("COINGECKO_PRO_API_KEY") or os.environ.get("COINGECKO_API_KEY")
    demo = os.environ.get("COINGECKO_DEMO_API_KEY")
    if pro:
        headers["x-cg-pro-api-key"] = pro
    elif demo:
        headers["x-cg-demo-api-key"] = demo
    return headers


def coingecko_base_url(configured: str | None = None) -> str:
    if configured:
        return configured.rstrip("/")
    pro = os.environ.get("COINGECKO_PRO_API_KEY") or os.environ.get("COINGECKO_API_KEY")
    if pro:
        return COINGECKO_PRO_BASE
    return COINGECKO_DEMO_BASE


def _mt(market_type: str | MarketType) -> MarketType:
    if isinstance(market_type, MarketType):
        return market_type
    try:
        return MarketType(str(market_type))
    except ValueError:
        return MarketType.SPOT


class CoinGeckoAdapter:
    name = "coingecko"
    docs_url = "https://docs.coingecko.com/reference/coins-markets"

    def __init__(self, cfg: VenueConfig | None = None, session=None, base_url: str | None = None, min_interval: float = 1.2, attempts: int = 8):
        base = coingecko_base_url(base_url or (cfg.base_urls[0] if cfg and cfg.base_urls else None))
        self.cfg = cfg or VenueConfig(name="coingecko", enabled=True, base_urls=[base])
        if not self.cfg.base_urls:
            self.cfg.base_urls = [base]
        else:
            self.cfg.base_urls = [b.rstrip("/") for b in self.cfg.base_urls]
        self.client = RestClient(self.cfg, session=session)
        self.last_errors: list[dict] = []
        self.min_interval = min_interval
        self.attempts = max(1, int(attempts))
        self._last_call = 0.0

    def _headers(self) -> dict[str, str]:
        return coingecko_api_headers()

    def _pause(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)

    def _get(self, path: str, params: Optional[dict[str, Any]] = None):
        attempts = int(getattr(self, "attempts", 8) or 8)

        def _once():
            self._pause()
            try:
                res = self.client.get(self.cfg.base_urls, path, params=params, headers=self._headers())
                return res
            finally:
                self._last_call = time.monotonic()

        return retry_call(
            _once,
            attempts=attempts,
            initial_sleep=max(2.0, self.min_interval * 2),
            backoff=1.8,
            max_sleep=45.0,
            label=f"coingecko {path}",
        )

    def list_instruments(self) -> list[VenueInstrument]:
        return []

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = instruments or []
        ids: list[str] = []
        meta: dict[str, VenueInstrument] = {}
        for inst in wanted:
            gid = inst.coingecko_id or inst.venue_instrument_id
            if not gid:
                continue
            ids.append(gid)
            meta[gid] = inst
        return self.fetch_ids(ids, meta)

    def fetch_markets(self, gecko_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Batch /coins/markets: current_price + total_volume (USD)."""
        ids = [g for g in dict.fromkeys(gecko_ids) if g]
        out: dict[str, dict[str, Any]] = {}
        if not ids:
            return out
        # Keep URL short; 80 ids per call is plenty for this project.
        for i in range(0, len(ids), 80):
            chunk = ids[i : i + 80]
            try:
                res = self._get(
                    "/coins/markets",
                    params={
                        "vs_currency": "usd",
                        "ids": ",".join(chunk),
                        "per_page": len(chunk),
                        "page": 1,
                        "price_change_percentage": "24h",
                    },
                )
            except Exception as exc:
                self.last_errors.append({"market": "markets", "error": str(exc), "status": getattr(exc, "status", None)})
                continue
            rows = res.data if isinstance(res.data, list) else []
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    row["_endpoint"] = res.endpoint_used
                    out[str(row["id"])] = row
        return out

    def fetch_exchange_tickers(self, exchange_id: str, gecko_ids: Iterable[str], max_pages: int = 2) -> list[dict[str, Any]]:
        """Tickers for one official exchange, filtered to our coin ids."""
        ids = [g for g in dict.fromkeys(gecko_ids) if g]
        if not ids or not exchange_id:
            return []
        collected: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            try:
                res = self._get(
                    f"/exchanges/{exchange_id}/tickers",
                    params={"coin_ids": ",".join(ids), "page": page, "include_exchange_logo": "false"},
                )
            except Exception as exc:
                self.last_errors.append(
                    {"market": "exchange_tickers", "exchange": exchange_id, "error": str(exc), "status": getattr(exc, "status", None)}
                )
                break
            data = res.data if isinstance(res.data, dict) else {}
            tickers = data.get("tickers") or []
            if page == 1 and not tickers:
                # Official public API may return 200 with an empty list (observed
                # 2026-11-29 for binance_futures and bybit futures). Record it so
                # callers can fall back to coin-level total_volume instead of
                # treating the hole as silent.
                self.last_errors.append(
                    {
                        "market": "exchange_tickers",
                        "exchange": exchange_id,
                        "error": "empty_tickers",
                        "status": 200,
                    }
                )
                break
            for t in tickers:
                if isinstance(t, dict):
                    t["_endpoint"] = res.endpoint_used
                    t["_exchange_id"] = exchange_id
                    collected.append(t)
            if len(tickers) < 50:
                break
        return collected

    def fetch_ids(self, gecko_ids: Iterable[str], meta: Optional[dict[str, VenueInstrument]] = None) -> list[PriceQuote]:
        self.last_errors = []
        markets = self.fetch_markets(gecko_ids)
        meta = meta or {}
        now = utcnow()
        out: list[PriceQuote] = []
        for gid in dict.fromkeys(gecko_ids):
            if not gid:
                continue
            row = markets.get(gid) or {}
            inst = meta.get(gid)
            cid = None
            if inst and inst.venue_symbol and str(inst.venue_symbol).startswith("asset:"):
                cid = inst.venue_symbol
            elif inst and getattr(inst, "dex_id", None) and str(inst.dex_id).startswith("asset:"):
                cid = inst.dex_id
            px = dec(row.get("current_price"))
            vol = dec(row.get("total_volume"))
            out.append(
                PriceQuote(
                    venue=self.name,
                    venue_symbol=gid,
                    market_type=MarketType.SPOT,
                    base_native=(inst.base_native if inst else gid),
                    quote_native="USD",
                    price=px,
                    price_kind=PriceKind.AGGREGATE,
                    fetched_at=now,
                    quoted_at=now,
                    last=px,
                    volume_24h_quote=vol,
                    canonical_id=cid,
                    tradable=False,
                    endpoint_used=row.get("_endpoint"),
                    notes=["source=coingecko", "source=coingecko_markets", "tradable=false", "aggregate_reference", "temporary_fallback"],
                    raw={"id": gid, "current_price": row.get("current_price"), "total_volume": row.get("total_volume")},
                )
            )
        return out

    def fetch_markets_pages(self, *, vs_currency: str = "usd", order: str = "volume_desc", pages: int = 8, per_page: int = 250) -> dict[str, dict[str, Any]]:
        """Paginated official /coins/markets (names, symbols, 24h total_volume)."""
        out: dict[str, dict[str, Any]] = {}
        for page in range(1, pages + 1):
            try:
                res = self._get(
                    "/coins/markets",
                    params={
                        "vs_currency": vs_currency,
                        "order": order,
                        "per_page": per_page,
                        "page": page,
                        "sparkline": "false",
                    },
                )
            except Exception as exc:
                self.last_errors.append({"market": "markets_pages", "page": page, "error": str(exc), "status": getattr(exc, "status", None)})
                break
            rows = res.data if isinstance(res.data, list) else []
            if not rows:
                break
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    row["_endpoint"] = res.endpoint_used
                    out[str(row["id"])] = row
            if len(rows) < per_page:
                break
        return out

    def fetch_market_chart_daily_volumes(self, gecko_id: str, *, days: int = 30) -> dict:
        """Official /coins/{id}/market_chart?days=N.

        Each total_volumes point is a trailing-24h snapshot, not an incremental
        hour bucket. We take the last point of each complete UTC calendar day
        and return those daily snapshots (do not sum hourly values).
        """
        from datetime import date, datetime, timedelta, timezone

        if not gecko_id:
            return {"days": {}, "error": "no_id"}
        try:
            res = self._get(
                f"/coins/{gecko_id}/market_chart",
                params={"vs_currency": "usd", "days": int(days) + 1},
            )
        except Exception as exc:
            self.last_errors.append({"market": "market_chart", "id": gecko_id, "error": str(exc), "status": getattr(exc, "status", None)})
            return {"days": {}, "error": str(exc), "status": getattr(exc, "status", None)}
        data = res.data if isinstance(res.data, dict) else {}
        series = data.get("total_volumes") or []
        by_day: dict[date, tuple[int, Any]] = {}
        for item in series:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            ts_ms, vol = item[0], item[1]
            try:
                ts = datetime.fromtimestamp(int(ts_ms) / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                continue
            day = ts.date()
            prev = by_day.get(day)
            if prev is None or int(ts_ms) >= prev[0]:
                by_day[day] = (int(ts_ms), vol)
        # Drop the still-open current UTC day.
        today = datetime.now(timezone.utc).date()
        daily = {}
        for day, (_ts, vol) in by_day.items():
            if day >= today:
                continue
            d = dec(vol)
            if d is None:
                continue
            daily[day] = d
        # Keep the last `days` complete days that we actually have.
        cutoff = today - timedelta(days=int(days))
        daily = {d: v for d, v in daily.items() if d >= cutoff}
        return {"days": daily, "endpoint": res.endpoint_used, "error": None}

    def fetch_derivative_exchange_tickers(self, exchange_id: str, *, include_tickers: str = "unexpired") -> list[dict[str, Any]]:
        """Official /derivatives/exchanges/{id}?include_tickers=unexpired|all.

        This is the documented route for derivatives exchange ids. A 200 with
        an empty list here is recorded as official emptiness, not success to
        ignore.
        """
        if not exchange_id:
            return []
        try:
            res = self._get(
                f"/derivatives/exchanges/{exchange_id}",
                params={"include_tickers": include_tickers},
            )
        except Exception as exc:
            self.last_errors.append(
                {
                    "market": "derivatives_exchange_tickers",
                    "exchange": exchange_id,
                    "error": str(exc),
                    "status": getattr(exc, "status", None),
                }
            )
            return []
        data = res.data if isinstance(res.data, dict) else {}
        tickers = data.get("tickers") or []
        if not tickers:
            self.last_errors.append(
                {
                    "market": "derivatives_exchange_tickers",
                    "exchange": exchange_id,
                    "error": "empty_tickers",
                    "status": getattr(res, "status", 200),
                }
            )
            return []
        collected: list[dict[str, Any]] = []
        for t in tickers:
            if not isinstance(t, dict):
                continue
            t["_endpoint"] = res.endpoint_used
            t["_exchange_id"] = exchange_id
            t["_source"] = "coingecko"
            t["_cg_route"] = "derivatives_exchanges"
            collected.append(t)
        return collected

    def fetch_spot_exchange_tickers(self, exchange_id: str, *, max_pages: int = 40) -> list[dict[str, Any]]:
        """Paginate official /exchanges/{id}/tickers with no coin filter."""
        if not exchange_id:
            return []
        collected: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            try:
                res = self._get(
                    f"/exchanges/{exchange_id}/tickers",
                    params={"page": page, "include_exchange_logo": "false"},
                )
            except Exception as exc:
                self.last_errors.append(
                    {"market": "exchange_tickers", "exchange": exchange_id, "error": str(exc), "status": getattr(exc, "status", None)}
                )
                break
            data = res.data if isinstance(res.data, dict) else {}
            tickers = data.get("tickers") or []
            if page == 1 and not tickers:
                self.last_errors.append(
                    {"market": "exchange_tickers", "exchange": exchange_id, "error": "empty_tickers", "status": 200}
                )
                break
            for t in tickers:
                if isinstance(t, dict):
                    t["_endpoint"] = res.endpoint_used
                    t["_exchange_id"] = exchange_id
                    t.setdefault("_source", "coingecko")
                    t["_cg_route"] = "exchanges_tickers"
                    collected.append(t)
            if len(tickers) < 50:
                break
        return collected

    def fetch_all_exchange_tickers(self, exchange_id: str, *, max_pages: int = 40) -> list[dict[str, Any]]:
        """Identity tickers for one official CoinGecko exchange id.

        Derivative ids use /derivatives/exchanges/{id}?include_tickers=unexpired.
        HTTP 200 + empty /exchanges/{id}/tickers is not treated as success for
        those ids (that route is documented as the wrong one for derivatives).
        """
        return self.fetch_identity_tickers(exchange_id, max_pages=max_pages)

    def fetch_identity_tickers(self, exchange_id: str, *, max_pages: int = 40) -> list[dict[str, Any]]:
        if not exchange_id:
            return []
        if is_derivative_exchange_id(exchange_id):
            rows = self.fetch_derivative_exchange_tickers(exchange_id)
            if rows:
                return rows
            # Official docs: do not treat empty /exchanges/{id}/tickers as the
            # derivatives book. Still probe once so the log can show 200/0.
            probe = self.fetch_spot_exchange_tickers(exchange_id, max_pages=1)
            if probe:
                return probe
            self.last_errors.append(
                {
                    "market": "derivatives_exchange_tickers",
                    "exchange": exchange_id,
                    "error": "empty_on_derivatives_route_and_spot_tickers_route",
                    "status": 200,
                }
            )
            return []
        return self.fetch_spot_exchange_tickers(exchange_id, max_pages=max_pages)

    def fetch_contract_index(self) -> dict[str, str]:
        """Official /coins/list?include_platform=true -> chain:address -> gecko id."""
        from ..models import normalize_address, normalize_chain

        try:
            res = self._get("/coins/list", params={"include_platform": "true"})
        except Exception as exc:
            self.last_errors.append({"market": "coins_list", "error": str(exc), "status": getattr(exc, "status", None)})
            return {}
        rows = res.data if isinstance(res.data, list) else []
        index: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            platforms = row.get("platforms") or {}
            if not isinstance(platforms, dict):
                continue
            for plat, addr in platforms.items():
                chain = CG_PLATFORM_TO_CHAIN.get(str(plat))
                if not chain or not addr:
                    continue
                key = f"{normalize_chain(chain)}:{normalize_address(chain, str(addr))}"
                index.setdefault(key, str(row["id"]))
        return index



def pick_exchange_ticker(tickers: list[dict[str, Any]], gecko_id: str, market_type: str) -> Optional[dict[str, Any]]:
    """Pick one ticker per coin/exchange: prefer stable quotes, skip stale/anomaly, max USD volume."""
    wanted = []
    for t in tickers:
        if str(t.get("coin_id") or "") != gecko_id:
            continue
        if t.get("is_stale") or t.get("is_anomaly"):
            continue
        target = str(t.get("target") or "").upper()
        if target not in STABLE_TARGETS:
            continue
        vol = dec((t.get("converted_volume") or {}).get("usd")) or dec(0)
        wanted.append((vol, t))
    if not wanted:
        # fall back to any non-stale ticker for this coin
        for t in tickers:
            if str(t.get("coin_id") or "") != gecko_id:
                continue
            if t.get("is_stale"):
                continue
            vol = dec((t.get("converted_volume") or {}).get("usd")) or dec(0)
            wanted.append((vol, t))
    if not wanted:
        return None
    wanted.sort(key=lambda x: x[0], reverse=True)
    return wanted[0][1]


def quote_from_exchange_ticker(
    ticker: dict[str, Any],
    *,
    canonical_id: str,
    filling_for: str,
    market_type: str,
    base_native: str = "",
) -> PriceQuote:
    last = dec((ticker.get("converted_last") or {}).get("usd")) or dec(ticker.get("last"))
    vol = dec((ticker.get("converted_volume") or {}).get("usd"))
    base = str(ticker.get("base") or base_native or "")
    target = str(ticker.get("target") or "USD")
    now = utcnow()
    # Attribute the fill to the missing venue so it joins the same leave-one-out
    # DEPEG group. Keep tradable=False and source=coingecko so reports can label
    # it as a CoinGecko fill rather than a live book.
    return PriceQuote(
        venue=filling_for,
        venue_symbol=f"{base}/{target}" if base and target else str(ticker.get("coin_id") or ""),
        market_type=_mt(market_type),
        base_native=base or base_native,
        quote_native="USD",
        price=last,
        price_kind=PriceKind.AGGREGATE,
        fetched_at=now,
        quoted_at=now,
        last=last,
        volume_24h_quote=vol,
        canonical_id=canonical_id,
        tradable=False,
        endpoint_used=ticker.get("_endpoint"),
        notes=[
            "source=coingecko",
            "source=coingecko_exchange_ticker",
            "tradable=false",
            "temporary_fallback",
            f"filling_for={filling_for}",
            f"cg_exchange={ticker.get('_exchange_id') or ''}",
            "cg_fill=venue_ticker",
        ],
        raw={
            "coin_id": ticker.get("coin_id"),
            "base": ticker.get("base"),
            "target": ticker.get("target"),
            "converted_last": (ticker.get("converted_last") or {}).get("usd"),
            "converted_volume": (ticker.get("converted_volume") or {}).get("usd"),
        },
    )
