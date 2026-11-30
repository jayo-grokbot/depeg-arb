"""Binance public REST tickers (spot + USD-M futures).

Official hosts (do not invent others):
- Spot: https://api.binance.com and market-data-only https://data-api.binance.vision
  https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only
  https://github.com/binance/binance-spot-api-docs/blob/master/faqs/market_data_only.md
- USD-M futures: https://fapi.binance.com
  https://developers.binance.com/docs/derivatives/usds-margined-futures
  No official futures market-data-only host was verified.

Public endpoints (security type NONE):
- GET /api/v3/exchangeInfo, /api/v3/ticker/price, /api/v3/ticker/bookTicker, /api/v3/ticker/24hr
- GET /fapi/v1/exchangeInfo, /fapi/v1/ticker/price, /fapi/v1/ticker/bookTicker, /fapi/v1/ticker/24hr
- GET /fapi/v1/premiumIndex

USD-M ``contractType=PERPETUAL`` and ``TRADIFI_PERPETUAL`` (TradFi perps:
equities, HK equities, commodities such as XAU/XAG, some FX / premarket)
are listed as ``market_type=swap``. Dated futures (``CURRENT_QUARTER``,
``NEXT_QUARTER``, and other delivery contracts) stay ``future`` and are
excluded from mapping when futures are not wanted.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Optional

from ..config import VenueConfig
from ..http_util import GeoRestrictedError, HttpError
from ..models import MarketType, PriceQuote, VenueInstrument
from .base import compact_symbol, index_instruments
from .common import RestClient, dec, ms, quote_from_parts
from .spot_tickers import remember_spot_universe, spot_universe, stash_and_filter_spot_quotes



# Official USD-M perpetual contract types. TRADIFI_PERPETUAL is a perp, not a dated future.
USD_M_PERPETUAL_CONTRACT_TYPES = frozenset({"PERPETUAL", "TRADIFI_PERPETUAL"})


def is_usd_m_perpetual(contract_type: str | None) -> bool:
    """True for regular and TradFi USD-M perpetuals; false for dated delivery contracts."""
    return str(contract_type or "") in USD_M_PERPETUAL_CONTRACT_TYPES


def _as_rows(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict) and "symbol" in data:
        return [data]
    return []


def _by_symbol(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(r.get("symbol") or ""): r for r in rows if r.get("symbol")}


class BinanceAdapter:
    name = "binance"
    docs_url = "https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only"

    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        # Spot keeps existing official hosts/paths and must not use a venue proxy.
        self.spot_client = RestClient(replace(cfg, https_proxy=None), session=session)
        fut_proxy = getattr(cfg, "futures_https_proxy", None)
        self.fut_client = RestClient(replace(cfg, https_proxy=fut_proxy), session=session)
        self.client = self.spot_client
        self.spot_bases = list(cfg.base_urls)
        self.fut_bases = list(cfg.futures_base_urls)
        self.market_types = set(cfg.market_types)
        self.last_errors: list[dict] = []

    def list_instruments(self) -> list[VenueInstrument]:
        self.last_errors = []
        out: list[VenueInstrument] = []
        if "spot" in self.market_types:
            spots = self._list_spot()
            remember_spot_universe(self, spots)
            out.extend(spots)
        if "swap" in self.market_types or "future" in self.market_types:
            try:
                out.extend(self._list_usd_m())
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "usd-m", "error": str(exc), "status": getattr(exc, "status", None)})
        return out

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = instruments if instruments is not None else self.list_instruments()
        spots = [i for i in wanted if i.market_type == MarketType.SPOT]
        derivs = [i for i in wanted if i.market_type in {MarketType.SWAP, MarketType.FUTURE}]
        out: list[PriceQuote] = []
        self.last_errors = []
        if spots or "spot" in self.market_types:
            out.extend(self._fetch_spot(spots))
        if derivs:
            try:
                out.extend(self._fetch_usd_m(derivs))
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "usd-m", "error": str(exc), "status": getattr(exc, "status", None)})
        return out

    def _list_spot(self) -> list[VenueInstrument]:
        res = self.client.get(self.spot_bases, "/api/v3/exchangeInfo")
        items = []
        for s in (res.data or {}).get("symbols") or []:
            if s.get("status") not in {"TRADING", "HALT", None} and s.get("status") != "TRADING":
                if s.get("status") not in {"TRADING"}:
                    continue
            if s.get("status") and s.get("status") != "TRADING":
                continue
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseAsset") or "")
            quote = str(s.get("quoteAsset") or "")
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}" if base and quote else symbol,
                    market_type=MarketType.SPOT,
                    base_native=base,
                    quote_native=quote,
                    active=s.get("status") == "TRADING",
                    venue_instrument_id=symbol,
                )
            )
        return items

    def _list_usd_m(self) -> list[VenueInstrument]:
        res = self.fut_client.get(self.fut_bases, "/fapi/v1/exchangeInfo")
        items = []
        want_swap = "swap" in self.market_types
        want_fut = "future" in self.market_types
        for s in (res.data or {}).get("symbols") or []:
            if s.get("status") and s.get("status") != "TRADING":
                continue
            contract_type = str(s.get("contractType") or "")
            is_perp = is_usd_m_perpetual(contract_type)
            if is_perp and not want_swap:
                continue
            if (not is_perp) and not want_fut:
                continue
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseAsset") or "")
            quote = str(s.get("quoteAsset") or s.get("marginAsset") or "")
            mt = MarketType.SWAP if is_perp else MarketType.FUTURE
            unified = f"{base}/{quote}:USDT" if is_perp else symbol
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=unified,
                    market_type=mt,
                    base_native=base,
                    quote_native=quote,
                    active=True,
                    venue_instrument_id=symbol,
                    settle=str(s.get("marginAsset") or "") or None,
                    expiry=str(s.get("deliveryDate") or "") or None,
                )
            )
        return items

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        price_res = self.client.get(self.spot_bases, "/api/v3/ticker/price")
        book_res = self.client.get(self.spot_bases, "/api/v3/ticker/bookTicker")
        vol_res = self.client.get(self.spot_bases, "/api/v3/ticker/24hr")
        prices = _by_symbol(_as_rows(price_res.data))
        books = _by_symbol(_as_rows(book_res.data))
        vols = _by_symbol(_as_rows(vol_res.data))
        idx = index_instruments(wanted)
        # available aliases: native symbol
        avail = {s.upper(): s for s in prices}
        out: list[PriceQuote] = []
        seen = set()
        for inst in spot_universe(self, wanted):
            native = None
            for alias in (inst.venue_instrument_id, compact_symbol(inst.venue_symbol), inst.venue_symbol):
                if alias and alias.upper() in avail:
                    native = avail[alias.upper()]
                    break
            if not native or native in seen:
                continue
            seen.add(native)
            p, b, v = prices.get(native) or {}, books.get(native) or {}, vols.get(native) or {}
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=p.get("price") or v.get("lastPrice"),
                    bid=b.get("bidPrice"),
                    ask=b.get("askPrice"),
                    volume_24h_quote=v.get("quoteVolume"),
                    quoted_at=ms(v.get("closeTime")),
                    tradable=True,
                    endpoint_used=price_res.endpoint_used,
                    raw={"symbol": native},
                )
            )
        return stash_and_filter_spot_quotes(self, out, wanted)

    def _fetch_usd_m(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        price_res = self.fut_client.get(self.fut_bases, "/fapi/v1/ticker/price")
        book_res = self.fut_client.get(self.fut_bases, "/fapi/v1/ticker/bookTicker")
        vol_res = self.fut_client.get(self.fut_bases, "/fapi/v1/ticker/24hr")
        prem_res = self.fut_client.get(self.fut_bases, "/fapi/v1/premiumIndex")
        prices = _by_symbol(_as_rows(price_res.data))
        books = _by_symbol(_as_rows(book_res.data))
        vols = _by_symbol(_as_rows(vol_res.data))
        prems = _by_symbol(_as_rows(prem_res.data))
        avail = {s.upper(): s for s in prices}
        out: list[PriceQuote] = []
        seen = set()
        for inst in wanted:
            native = None
            for alias in (inst.venue_instrument_id, compact_symbol(inst.venue_symbol), inst.venue_symbol):
                if alias and alias.upper() in avail:
                    native = avail[alias.upper()]
                    break
            if not native or native in seen:
                continue
            seen.add(native)
            p, b, v, m = prices.get(native) or {}, books.get(native) or {}, vols.get(native) or {}, prems.get(native) or {}
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=p.get("price") or v.get("lastPrice"),
                    bid=b.get("bidPrice"),
                    ask=b.get("askPrice"),
                    mark=m.get("markPrice"),
                    volume_24h_quote=v.get("quoteVolume"),
                    funding_rate=m.get("lastFundingRate"),
                    quoted_at=ms(p.get("time") or m.get("time") or v.get("closeTime")),
                    tradable=True,
                    endpoint_used=price_res.endpoint_used,
                    raw={"symbol": native},
                )
            )
        return out
