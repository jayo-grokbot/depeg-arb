"""Official public REST adapters for Gate, Bitget, Bybit, Kraken, and OKX.

Each venue uses documented batch ticker endpoints (all symbols in one or a
few calls). Requested instruments are intersected locally; missing symbols
are skipped, never requested one-by-one.

Docs:
- Gate:  https://www.gate.com/docs/developers/apiv4/en/
- Bitget: https://www.bitget.com/api-doc/spot/market/Get-Tickers
- Bybit: https://bybit-exchange.github.io/docs/v5/market/tickers
         second host https://api.bytick.com (V5 guide)
- Kraken: https://docs.kraken.com/api/docs/rest-api/get-ticker-information
          futures: https://docs.kraken.com/api/docs/futures-api/trading/get-tickers
- OKX:   https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers
"""

from __future__ import annotations

from typing import Any, Optional

from ..config import VenueConfig
from ..http_util import GeoRestrictedError, HttpError
from ..models import MarketType, PriceQuote, VenueInstrument
from .base import compact_symbol
from .common import RestClient, dec, ms, quote_from_parts
from .spot_tickers import remember_spot_universe, spot_universe, stash_and_filter_spot_quotes


def _rows(data: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in keys:
            if k in data and isinstance(data[k], list):
                return [x for x in data[k] if isinstance(x, dict)]
        if "symbol" in data or "instId" in data or "currency_pair" in data:
            return [data]
    return []


def _match_native(inst: VenueInstrument, available: dict[str, Any]) -> Optional[str]:
    for alias in (inst.venue_instrument_id, inst.venue_symbol, compact_symbol(inst.venue_symbol)):
        if not alias:
            continue
        if alias in available:
            return alias
        up = alias.upper()
        if up in available:
            return up
        compact = compact_symbol(alias)
        if compact in available:
            return compact
        # case-insensitive compact scan
        for key in available:
            if compact_symbol(key) == compact:
                return key
    return None


class _BaseCex:
    name: str = ""
    docs_url: str = ""

    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        self.client = RestClient(cfg, session=session)
        self.bases = list(cfg.base_urls)
        self.fut_bases = list(cfg.futures_base_urls) or list(cfg.base_urls)
        self.market_types = set(cfg.market_types)
        self.last_errors: list[dict] = []

    def list_instruments(self) -> list[VenueInstrument]:
        self.last_errors = []
        out: list[VenueInstrument] = []
        if "spot" in self.market_types:
            try:
                spots = self._list_spot()
                remember_spot_universe(self, spots)
                out.extend(spots)
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "spot", "error": str(exc), "status": getattr(exc, "status", None)})
        if "swap" in self.market_types or "future" in self.market_types:
            try:
                out.extend(self._list_swap())
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "swap", "error": str(exc), "status": getattr(exc, "status", None)})
        return out

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = instruments if instruments is not None else self.list_instruments()
        self.last_errors = []
        out: list[PriceQuote] = []
        spots = [i for i in wanted if i.market_type == MarketType.SPOT]
        derivs = [i for i in wanted if i.market_type in {MarketType.SWAP, MarketType.FUTURE}]
        if spots or "spot" in self.market_types:
            try:
                out.extend(self._fetch_spot(spots))
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "spot", "error": str(exc), "status": getattr(exc, "status", None)})
        if derivs:
            try:
                out.extend(self._fetch_swap(derivs))
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "swap", "error": str(exc), "status": getattr(exc, "status", None)})
        return out

    def _list_spot(self) -> list[VenueInstrument]:
        return []

    def _list_swap(self) -> list[VenueInstrument]:
        return []

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        return []

    def _fetch_swap(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        return []


class GateAdapter(_BaseCex):
    name = "gate"
    docs_url = "https://www.gate.com/docs/developers/apiv4/en/"

    def _list_spot(self) -> list[VenueInstrument]:
        res = self.client.get(self.bases, "/api/v4/spot/currency_pairs")
        items = []
        for s in _rows(res.data):
            if str(s.get("trade_status") or "tradable") not in {"tradable", ""}:
                continue
            pair = str(s.get("id") or "")
            base = str(s.get("base") or "")
            quote = str(s.get("quote") or "")
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}" if base and quote else pair.replace("_", "/"),
                    market_type=MarketType.SPOT,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=pair,
                )
            )
        return items

    def _list_swap(self) -> list[VenueInstrument]:
        res = self.client.get(self.fut_bases, "/api/v4/futures/usdt/contracts")
        items = []
        for s in _rows(res.data):
            if s.get("in_delisting"):
                continue
            name = str(s.get("name") or "")
            # name like BTC_USDT
            base = name.split("_")[0] if "_" in name else name
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/USDT:USDT",
                    market_type=MarketType.SWAP,
                    base_native=base,
                    quote_native="USDT",
                    venue_instrument_id=name,
                    settle="USDT",
                )
            )
        return items

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self.client.get(self.bases, "/api/v4/spot/tickers")
        tickers = {str(t.get("currency_pair") or ""): t for t in _rows(res.data)}
        out, seen = [], set()
        for inst in spot_universe(self, wanted):
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("last"),
                    bid=t.get("highest_bid"),
                    ask=t.get("lowest_ask"),
                    volume_24h_quote=t.get("quote_volume"),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"currency_pair": native},
                )
            )
        return stash_and_filter_spot_quotes(self, out, wanted)

    def _fetch_swap(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self.client.get(self.fut_bases, "/api/v4/futures/usdt/tickers")
        tickers = {str(t.get("contract") or ""): t for t in _rows(res.data)}
        out, seen = [], set()
        for inst in wanted:
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("last"),
                    bid=t.get("highest_bid"),
                    ask=t.get("lowest_ask"),
                    mark=t.get("mark_price"),
                    volume_24h_quote=t.get("volume_24h_quote") or t.get("volume_24h_settle"),
                    funding_rate=t.get("funding_rate"),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"contract": native},
                )
            )
        return out


class BitgetAdapter(_BaseCex):
    name = "bitget"
    docs_url = "https://www.bitget.com/api-doc/spot/market/Get-Tickers"

    def _list_spot(self) -> list[VenueInstrument]:
        res = self.client.get(self.bases, "/api/v2/spot/public/symbols")
        data = res.data.get("data") if isinstance(res.data, dict) else res.data
        items = []
        for s in _rows(data):
            if str(s.get("status") or "online") not in {"online", "1", ""}:
                continue
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseCoin") or "")
            quote = str(s.get("quoteCoin") or "")
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}" if base and quote else symbol,
                    market_type=MarketType.SPOT,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=symbol,
                )
            )
        return items

    def _list_swap(self) -> list[VenueInstrument]:
        res = self.client.get(self.fut_bases, "/api/v2/mix/market/contracts", params={"productType": "USDT-FUTURES"})
        data = res.data.get("data") if isinstance(res.data, dict) else res.data
        items = []
        for s in _rows(data):
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseCoin") or "")
            quote = str(s.get("quoteCoin") or "USDT")
            typ = str(s.get("symbolType") or s.get("contractType") or "perpetual").lower()
            mt = MarketType.FUTURE if "delivery" in typ or typ == "future" else MarketType.SWAP
            if mt.value not in self.market_types and not (mt == MarketType.SWAP and "swap" in self.market_types):
                continue
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}:USDT",
                    market_type=mt,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=symbol,
                    settle="USDT",
                )
            )
        return items

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self.client.get(self.bases, "/api/v2/spot/market/tickers")
        data = res.data.get("data") if isinstance(res.data, dict) else res.data
        tickers = {str(t.get("symbol") or ""): t for t in _rows(data)}
        out, seen = [], set()
        for inst in spot_universe(self, wanted):
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("lastPr") or t.get("close"),
                    bid=t.get("bidPr"),
                    ask=t.get("askPr"),
                    volume_24h_quote=t.get("quoteVolume") or t.get("usdtVolume"),
                    quoted_at=ms(t.get("ts")),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"symbol": native},
                )
            )
        return stash_and_filter_spot_quotes(self, out, wanted)

    def _fetch_swap(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self.client.get(self.fut_bases, "/api/v2/mix/market/tickers", params={"productType": "USDT-FUTURES"})
        data = res.data.get("data") if isinstance(res.data, dict) else res.data
        tickers = {str(t.get("symbol") or ""): t for t in _rows(data)}
        out, seen = [], set()
        for inst in wanted:
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("lastPr"),
                    bid=t.get("bidPr"),
                    ask=t.get("askPr"),
                    mark=t.get("markPrice"),
                    volume_24h_quote=t.get("quoteVolume") or t.get("usdtVolume"),
                    funding_rate=t.get("fundingRate"),
                    quoted_at=ms(t.get("ts")),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"symbol": native},
                )
            )
        return out


class BybitAdapter(_BaseCex):
    name = "bybit"
    docs_url = "https://bybit-exchange.github.io/docs/v5/market/tickers"

    def _instruments_pages(self, bases: list[str], category: str) -> tuple[list[dict[str, Any]], Any]:
        """Paginate official /v5/market/instruments-info (cursor + limit 1000)."""
        from ..http_util import HttpError

        collected: list[dict[str, Any]] = []
        cursor = None
        last_res = None
        while True:
            params: dict[str, Any] = {"category": category, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            last_res = self.client.get(bases, "/v5/market/instruments-info", params=params)
            payload = last_res.data or {}
            ret = payload.get("retCode")
            if ret not in (None, 0, "0"):
                raise HttpError(
                    f"Bybit instruments-info retCode={ret} retMsg={payload.get('retMsg')}",
                    status=getattr(last_res, "status", None),
                    url=getattr(last_res, "url", None),
                    body=str(payload.get("retMsg") or "")[:300],
                )
            result = payload.get("result") or {}
            batch = [s for s in (result.get("list") or []) if isinstance(s, dict)]
            collected.extend(batch)
            cursor = str(result.get("nextPageCursor") or "").strip() or None
            if not cursor or not batch:
                break
        return collected, last_res

    def _list_spot(self) -> list[VenueInstrument]:
        rows, res = self._instruments_pages(self.bases, "spot")
        items = []
        for s in rows:
            if str(s.get("status") or "Trading") not in {"Trading", ""}:
                continue
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseCoin") or "")
            quote = str(s.get("quoteCoin") or "")
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}" if base and quote else symbol,
                    market_type=MarketType.SPOT,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=symbol,
                )
            )
        return items

    def _list_swap(self) -> list[VenueInstrument]:
        rows, res = self._instruments_pages(self.fut_bases, "linear")
        items = []
        want_swap = "swap" in self.market_types
        want_fut = "future" in self.market_types
        for s in rows:
            if str(s.get("status") or "Trading") not in {"Trading", ""}:
                continue
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseCoin") or "")
            quote = str(s.get("quoteCoin") or "")
            typ = str(s.get("contractType") or "")
            is_perp = typ == "LinearPerpetual" or typ.endswith("Perpetual") or not typ or typ == "LinearPerpetual"
            # Bybit: LinearPerpetual vs LinearFutures
            if typ == "LinearFutures":
                is_perp = False
            elif "Perpetual" in typ or typ == "":
                is_perp = True
            if is_perp and not want_swap:
                continue
            if (not is_perp) and not want_fut:
                continue
            mt = MarketType.SWAP if is_perp else MarketType.FUTURE
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}:{quote}",
                    market_type=mt,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=symbol,
                    settle=quote,
                )
            )
        return items

    def _fetch_category(self, category: str, wanted: list[VenueInstrument], bases: list[str]) -> list[PriceQuote]:
        res = self.client.get(bases, "/v5/market/tickers", params={"category": category})
        result = (res.data or {}).get("result") or {}
        tickers = {str(t.get("symbol") or ""): t for t in (result.get("list") or [])}
        out, seen = [], set()
        for inst in wanted:
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("lastPrice"),
                    bid=t.get("bid1Price"),
                    ask=t.get("ask1Price"),
                    mark=t.get("markPrice"),
                    volume_24h_quote=t.get("turnover24h"),
                    funding_rate=t.get("fundingRate"),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"symbol": native, "category": category},
                )
            )
        return out

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        quotes = self._fetch_category("spot", spot_universe(self, wanted), self.bases)
        return stash_and_filter_spot_quotes(self, quotes, wanted)

    def _fetch_swap(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        return self._fetch_category("linear", wanted, self.fut_bases)


class KrakenAdapter(_BaseCex):
    name = "kraken"
    docs_url = "https://docs.kraken.com/api/docs/rest-api/get-ticker-information"

    def _list_spot(self) -> list[VenueInstrument]:
        res = self.client.get(self.bases, "/0/public/AssetPairs")
        result = (res.data or {}).get("result") or {}
        items = []
        for pair, s in result.items():
            if not isinstance(s, dict):
                continue
            if s.get("wsname") is None and s.get("altname") is None:
                continue
            ws = str(s.get("wsname") or "")
            base = str(s.get("base") or "").lstrip("XZ") if False else str(s.get("base") or "")
            quote = str(s.get("quote") or "")
            # Kraken prefixes X/Z: XXBT -> XBT, ZUSD -> USD. Prefer wsname "XBT/USDT".
            if "/" in ws:
                base, quote = ws.split("/", 1)
            alt = str(s.get("altname") or pair)
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=ws or alt,
                    market_type=MarketType.SPOT,
                    base_native=base.replace("XBT", "BTC") if base in {"XBT", "XXBT"} else base,
                    quote_native=quote,
                    venue_instrument_id=pair,
                )
            )
        return items

    def _list_swap(self) -> list[VenueInstrument]:
        res = self.client.get(self.fut_bases, "/derivatives/api/v3/instruments")
        instruments = (res.data or {}).get("instruments") or []
        items = []
        for s in instruments:
            if not s.get("tradeable", True):
                continue
            symbol = str(s.get("symbol") or "")
            typ = str(s.get("type") or "").lower()
            # pf_xbtusd is perpetual flexible, pi_xbtusd inverse, fi_ is dated
            is_perp = typ in {"flexible_futures", "perpetual", "fv_perpetual"} or symbol.lower().startswith("pf_") or symbol.lower().startswith("pi_")
            mt = MarketType.SWAP if is_perp else MarketType.FUTURE
            if mt.value not in self.market_types and not (is_perp and "swap" in self.market_types):
                continue
            base = str(s.get("underlying") or s.get("base") or symbol)
            # underlying like pf_xbtusd or rr_xbtusd
            quote = str(s.get("quote") or "USD")
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=symbol,
                    market_type=mt,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=symbol,
                )
            )
        return items

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        # Omitting pair returns all tickers (official docs).
        res = self.client.get(self.bases, "/0/public/Ticker")
        result = (res.data or {}).get("result") or {}
        # Also index by altname-like compact forms
        tickers: dict[str, Any] = dict(result)
        out, seen = [], set()
        for inst in spot_universe(self, wanted):
            native = _match_native(inst, tickers)
            if not native:
                # Kraken uses XXBTZUSDT etc.; try matching compact of inst against compact of keys
                target = compact_symbol(inst.venue_instrument_id or inst.venue_symbol)
                # XBT <-> BTC
                targets = {target, target.replace("BTC", "XBT"), target.replace("XBT", "BTC")}
                for key in tickers:
                    c = compact_symbol(key)
                    if c in targets or c.replace("XBT", "BTC") in targets or c.replace("BTC", "XBT") in targets:
                        native = key
                        break
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            # c = last trade closed [price, lot], b = bid [price, ...], a = ask, v = volume [today, last 24h], p = vwpp
            last = (t.get("c") or [None])[0]
            bid = (t.get("b") or [None])[0]
            ask = (t.get("a") or [None])[0]
            vol_base_24h = (t.get("v") or [None, None])[1]
            vwpp = (t.get("p") or [None, None])[1]
            vol_quote = None
            if dec(vol_base_24h) is not None and dec(vwpp) is not None:
                vol_quote = dec(vol_base_24h) * dec(vwpp)
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=last,
                    bid=bid,
                    ask=ask,
                    volume_24h_quote=vol_quote,
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"pair": native},
                )
            )
        return stash_and_filter_spot_quotes(self, out, wanted)

    def _fetch_swap(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self.client.get(self.fut_bases, "/derivatives/api/v3/tickers")
        tickers = {str(t.get("symbol") or ""): t for t in (res.data or {}).get("tickers") or []}
        out, seen = [], set()
        for inst in wanted:
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("last"),
                    bid=t.get("bid"),
                    ask=t.get("ask"),
                    mark=t.get("markPrice"),
                    volume_24h_quote=t.get("volumeQuote") or t.get("vol24h"),  # vol24h may be base
                    funding_rate=t.get("fundingRate"),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"symbol": native},
                )
            )
        return out


class OkxAdapter(_BaseCex):
    name = "okx"
    docs_url = "https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers"

    def _list_type(self, inst_type: str, mt: MarketType) -> list[VenueInstrument]:
        res = self.client.get(self.bases if mt == MarketType.SPOT else self.fut_bases, "/api/v5/public/instruments", params={"instType": inst_type})
        data = (res.data or {}).get("data") or []
        items = []
        for s in data:
            if str(s.get("state") or "live") not in {"live", ""}:
                continue
            inst_id = str(s.get("instId") or "")
            base = str(s.get("baseCcy") or s.get("ctValCcy") or "")
            quote = str(s.get("quoteCcy") or s.get("settleCcy") or "")
            if mt == MarketType.SWAP:
                # BTC-USDT-SWAP
                parts = inst_id.split("-")
                base = parts[0] if parts else base
                quote = parts[1] if len(parts) > 1 else quote
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=inst_id,
                    market_type=mt,
                    base_native=base,
                    quote_native=quote,
                    venue_instrument_id=inst_id,
                    settle=str(s.get("settleCcy") or "") or None,
                )
            )
        return items

    def _list_spot(self) -> list[VenueInstrument]:
        return self._list_type("SPOT", MarketType.SPOT)

    def _list_swap(self) -> list[VenueInstrument]:
        items = []
        if "swap" in self.market_types:
            items.extend(self._list_type("SWAP", MarketType.SWAP))
        if "future" in self.market_types:
            items.extend(self._list_type("FUTURES", MarketType.FUTURE))
        return items

    def _fetch_type(self, inst_type: str, wanted: list[VenueInstrument], bases: list[str]) -> list[PriceQuote]:
        res = self.client.get(bases, "/api/v5/market/tickers", params={"instType": inst_type})
        tickers = {str(t.get("instId") or ""): t for t in (res.data or {}).get("data") or []}
        out, seen = [], set()
        for inst in wanted:
            native = _match_native(inst, tickers)
            if not native or native in seen:
                continue
            seen.add(native)
            t = tickers[native]
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native,
                    last=t.get("last"),
                    bid=t.get("bidPx"),
                    ask=t.get("askPx"),
                    volume_24h_quote=t.get("volCcy24h"),
                    quoted_at=ms(t.get("ts")),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"instId": native, "instType": inst_type},
                )
            )
        return out

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        quotes = self._fetch_type("SPOT", spot_universe(self, wanted), self.bases)
        return stash_and_filter_spot_quotes(self, quotes, wanted)

    def _fetch_swap(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        swaps = [i for i in wanted if i.market_type == MarketType.SWAP]
        futs = [i for i in wanted if i.market_type == MarketType.FUTURE]
        out = []
        if swaps:
            out.extend(self._fetch_type("SWAP", swaps, self.fut_bases))
        if futs:
            out.extend(self._fetch_type("FUTURES", futs, self.fut_bases))
        return out
