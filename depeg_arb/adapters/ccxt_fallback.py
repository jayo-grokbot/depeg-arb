"""Optional ccxt fallback for CEX venues when official REST is geo-blocked.

Uses only ccxt's default official hosts (and VenueConfig.base_urls / httpsProxy).
Does not invent unofficial mirrors. Enabled automatically by the fetch
strategy after a GeoRestrictedError on a CEX adapter.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from ..config import VenueConfig
from ..http_util import GeoRestrictedError, looks_like_geo_block
from ..models import MarketType, PriceQuote, VenueInstrument, parse_dt, utcnow
from .base import compact_symbol
from .common import dec, quote_from_parts


# ccxt ids that match our venue names.
CCXT_IDS = {
    "binance": "binance",
    "gate": "gateio",
    "bitget": "bitget",
    "bybit": "bybit",
    "kraken": "kraken",
    "okx": "okx",
}


def hostname_from_base(base: str) -> Optional[str]:
    host = urlparse(base).hostname or ""
    if not host:
        return None
    return host


class CcxtFallbackAdapter:
    def __init__(self, cfg: VenueConfig, exchange: Any | None = None, exchange_id: str | None = None):
        self.cfg = cfg
        self.name = cfg.name
        self._exchange = exchange
        self._exchange_id = exchange_id or CCXT_IDS.get(cfg.name, cfg.name)
        self._owned = exchange is None
        self.last_errors: list[dict] = []

    def close(self) -> None:
        ex = self._exchange
        if ex is not None and self._owned and hasattr(ex, "close"):
            try:
                ex.close()
            except Exception:
                pass

    def _client(self) -> Any:
        if self._exchange is not None:
            return self._exchange
        import ccxt

        if self._exchange_id not in ccxt.exchanges:
            raise ValueError(f"ccxt does not support {self._exchange_id}")
        options: dict[str, Any] = {"enableRateLimit": True}
        if self.cfg.https_proxy:
            options["httpsProxy"] = self.cfg.https_proxy
        self._exchange = getattr(ccxt, self._exchange_id)(options)
        return self._exchange

    def list_instruments(self) -> list[VenueInstrument]:
        ex = self._client()
        markets = ex.load_markets()
        types = set(self.cfg.market_types)
        items: list[VenueInstrument] = []
        for symbol, market in markets.items():
            typ = str(market.get("type") or "spot")
            if typ == "swap" or market.get("swap"):
                mt = MarketType.SWAP
            elif typ == "future" or market.get("future"):
                mt = MarketType.FUTURE
            elif typ == "spot" or market.get("spot"):
                mt = MarketType.SPOT
            else:
                continue
            if mt.value not in types:
                continue
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=str(symbol),
                    market_type=mt,
                    base_native=str(market.get("base") or ""),
                    quote_native=str(market.get("quote") or ""),
                    active=bool(market.get("active", True)),
                    venue_instrument_id=str(market.get("id") or symbol),
                )
            )
        return items

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        inst = instruments if instruments is not None else self.list_instruments()
        by_type: dict[str, list[VenueInstrument]] = {}
        for i in inst:
            by_type.setdefault(i.market_type.value, []).append(i)
        ex = self._client()
        out: list[PriceQuote] = []
        for typ, group in by_type.items():
            symbols = [i.venue_symbol for i in group]
            params = {"type": typ}
            try:
                raw = ex.fetch_tickers(symbols if len(symbols) <= 80 else None, params=params)
            except TypeError:
                raw = ex.fetch_tickers(params=params)
            except Exception as exc:
                if looks_like_geo_block(getattr(exc, "http_status", None), str(exc)):
                    raise GeoRestrictedError(str(exc), status=getattr(exc, "http_status", None), body=str(exc)[:500]) from exc
                raise
            idx = {}
            for i in group:
                idx[i.venue_symbol] = i
                if i.venue_instrument_id:
                    idx[i.venue_instrument_id] = i
                idx[compact_symbol(i.venue_symbol)] = i
            now = utcnow()
            for symbol, ticker in (raw or {}).items():
                inst_hit = idx.get(symbol) or idx.get(compact_symbol(symbol))
                if inst_hit is None:
                    continue
                last = dec(ticker.get("last") or ticker.get("close"))
                bid = dec(ticker.get("bid"))
                ask = dec(ticker.get("ask"))
                mark = dec(ticker.get("mark"))
                quoted_at = parse_dt(ticker.get("datetime"))
                out.append(
                    quote_from_parts(
                        venue=self.name,
                        venue_symbol=inst_hit.venue_symbol,
                        market_type=inst_hit.market_type,
                        base_native=inst_hit.base_native,
                        quote_native=inst_hit.quote_native,
                        last=last,
                        bid=bid,
                        ask=ask,
                        mark=mark,
                        volume_24h_quote=ticker.get("quoteVolume"),
                        quoted_at=quoted_at or now,
                        tradable=True,
                        endpoint_used=f"ccxt:{self._exchange_id}",
                        notes=["source=ccxt_fallback"],
                        raw={"symbol": symbol},
                    )
                )
        return out
