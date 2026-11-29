"""Perp DEX adapters: Hyperliquid, Aster, Lighter.

Official docs:
- Hyperliquid: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
  POST https://api.hyperliquid.xyz/info  {type: metaAndAssetCtxs | spotMetaAndAssetCtxs | allMids}
- Aster: https://docs.asterdex.com/for-developers/aster-api/api-documentation
  https://asterdex.github.io/aster-api-website/futures-v3/market-data/
  Base https://fapi.asterdex.com  GET /fapi/v3/ticker/price|bookTicker|24hr  /fapi/v1/exchangeInfo
- Lighter: https://docs.lighter.xyz/developers/integration-guides/market-data
  GET https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails
"""

from __future__ import annotations

from typing import Any, Optional

from ..config import VenueConfig
from ..http_util import GeoRestrictedError, HttpError
from ..models import MarketType, PriceQuote, VenueInstrument
from .base import compact_symbol
from .common import RestClient, dec, ms, quote_from_parts


def _match(inst: VenueInstrument, available: dict[str, Any]) -> Optional[str]:
    for alias in (inst.venue_instrument_id, inst.venue_symbol, inst.base_native, compact_symbol(inst.venue_symbol)):
        if not alias:
            continue
        if alias in available:
            return alias
        if alias.upper() in available:
            return alias.upper()
        for key in available:
            if compact_symbol(key) == compact_symbol(alias):
                return key
            # BTC vs BT CUSDC etc.
            if compact_symbol(key).startswith(compact_symbol(alias)) and compact_symbol(alias) == compact_symbol(inst.base_native or alias):
                return key
    return None


class HyperliquidAdapter:
    name = "hyperliquid"
    docs_url = "https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint"

    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        self.client = RestClient(cfg, session=session)
        self.bases = list(cfg.base_urls)
        self.market_types = set(cfg.market_types)
        self.last_errors: list[dict] = []

    def _info(self, typ: str) -> Any:
        res = self.client.post(self.bases, "/info", json_body={"type": typ})
        return res

    def list_instruments(self) -> list[VenueInstrument]:
        self.last_errors = []
        items: list[VenueInstrument] = []
        if "swap" in self.market_types:
            try:
                res = self._info("meta")
                universe = ((res.data or {}).get("universe") if isinstance(res.data, dict) else None) or []
                for u in universe:
                    name = str(u.get("name") or "")
                    if not name or u.get("isDelisted"):
                        continue
                    items.append(
                        VenueInstrument(
                            venue=self.name,
                            venue_symbol=name,
                            market_type=MarketType.SWAP,
                            base_native=name,
                            quote_native="USDC",
                            venue_instrument_id=name,
                            settle="USDC",
                        )
                    )
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "swap", "error": str(exc), "status": getattr(exc, "status", None)})
        if "spot" in self.market_types:
            try:
                res = self._info("spotMeta")
                data = res.data or {}
                tokens = {int(t["index"]): t for t in data.get("tokens") or [] if "index" in t}
                for u in data.get("universe") or []:
                    name = str(u.get("name") or "")
                    toks = u.get("tokens") or []
                    base_tok = tokens.get(int(toks[0])) if len(toks) >= 1 else {}
                    quote_tok = tokens.get(int(toks[1])) if len(toks) >= 2 else {}
                    base = str((base_tok or {}).get("name") or name.split("/")[0] if "/" in name else name)
                    quote = str((quote_tok or {}).get("name") or (name.split("/")[1] if "/" in name else "USDC"))
                    items.append(
                        VenueInstrument(
                            venue=self.name,
                            venue_symbol=name,
                            market_type=MarketType.SPOT,
                            base_native=base,
                            quote_native=quote,
                            venue_instrument_id=name,
                            contract=str((base_tok or {}).get("tokenId") or "") or None,
                        )
                    )
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "spot", "error": str(exc), "status": getattr(exc, "status", None)})
        return items

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = instruments if instruments is not None else self.list_instruments()
        self.last_errors = []
        out: list[PriceQuote] = []
        swaps = [i for i in wanted if i.market_type == MarketType.SWAP]
        spots = [i for i in wanted if i.market_type == MarketType.SPOT]
        if swaps:
            try:
                out.extend(self._fetch_perp(swaps))
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "swap", "error": str(exc), "status": getattr(exc, "status", None)})
        if spots:
            try:
                out.extend(self._fetch_spot(spots))
            except (GeoRestrictedError, HttpError) as exc:
                self.last_errors.append({"market": "spot", "error": str(exc), "status": getattr(exc, "status", None)})
        return out

    def _fetch_perp(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self._info("metaAndAssetCtxs")
        data = res.data
        # [ {universe: [...]}, [ctx, ...] ]
        meta, ctxs = data[0], data[1]
        universe = meta.get("universe") or []
        by_name: dict[str, tuple[dict, dict]] = {}
        for u, ctx in zip(universe, ctxs):
            name = str(u.get("name") or "")
            if name:
                by_name[name] = (u, ctx)
        out, seen = [], set()
        for inst in wanted:
            native = _match(inst, by_name)
            if not native or native in seen:
                continue
            seen.add(native)
            _u, ctx = by_name[native]
            mid = ctx.get("midPx")
            mark = ctx.get("markPx")
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native or "USDC",
                    last=mid or mark,
                    mark=mark,
                    volume_24h_quote=ctx.get("dayNtlVlm"),
                    funding_rate=ctx.get("funding"),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    notes=["price_kind_prefers_midPx"],
                    raw={"coin": native},
                )
            )
        return out

    def _fetch_spot(self, wanted: list[VenueInstrument]) -> list[PriceQuote]:
        res = self._info("spotMetaAndAssetCtxs")
        data = res.data
        meta, ctxs = data[0], data[1]
        universe = meta.get("universe") or []
        by_name: dict[str, dict] = {}
        for u, ctx in zip(universe, ctxs):
            name = str(u.get("name") or ctx.get("coin") or "")
            if name:
                by_name[name] = ctx
            coin = ctx.get("coin")
            if coin:
                by_name[str(coin)] = ctx
        out, seen = [], set()
        for inst in wanted:
            native = _match(inst, by_name)
            if not native or native in seen:
                continue
            seen.add(native)
            ctx = by_name[native]
            mid = ctx.get("midPx")
            mark = ctx.get("markPx")
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native or "USDC",
                    last=mid or mark,
                    mark=mark,
                    volume_24h_quote=ctx.get("dayNtlVlm"),
                    tradable=True,
                    endpoint_used=res.endpoint_used,
                    raw={"coin": native},
                )
            )
        return out


class AsterAdapter:
    name = "aster"
    docs_url = "https://docs.asterdex.com/for-developers/aster-api/api-documentation"

    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        self.client = RestClient(cfg, session=session)
        self.bases = list(cfg.base_urls)
        self.market_types = set(cfg.market_types)
        self.last_errors: list[dict] = []

    def list_instruments(self) -> list[VenueInstrument]:
        self.last_errors = []
        items: list[VenueInstrument] = []
        # Try v3 then v1 exchangeInfo (Binance-shaped official API).
        data = None
        endpoint = None
        for path in ("/fapi/v3/exchangeInfo", "/fapi/v1/exchangeInfo"):
            try:
                res = self.client.get(self.bases, path)
                data = res.data
                endpoint = path
                break
            except HttpError:
                continue
        if data is None:
            return items
        for s in (data or {}).get("symbols") or []:
            if s.get("status") and s.get("status") != "TRADING":
                continue
            symbol = str(s.get("symbol") or "")
            base = str(s.get("baseAsset") or "")
            quote = str(s.get("quoteAsset") or "USDT")
            ct = str(s.get("contractType") or "PERPETUAL")
            is_perp = ct == "PERPETUAL" or not ct
            mt = MarketType.SWAP if is_perp else MarketType.FUTURE
            if mt.value not in self.market_types and not (is_perp and "swap" in self.market_types):
                continue
            items.append(
                VenueInstrument(
                    venue=self.name,
                    venue_symbol=f"{base}/{quote}:USDT" if base else symbol,
                    market_type=mt,
                    base_native=base or symbol,
                    quote_native=quote,
                    venue_instrument_id=symbol,
                )
            )
        return items

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = instruments if instruments is not None else self.list_instruments()
        self.last_errors = []
        def _try(paths):
            for p in paths:
                try:
                    return self.client.get(self.bases, p)
                except HttpError:
                    continue
            raise HttpError("Aster ticker endpoints failed")

        try:
            price_res = _try(["/fapi/v3/ticker/price", "/fapi/v1/ticker/price"])
            book_res = _try(["/fapi/v3/ticker/bookTicker", "/fapi/v1/ticker/bookTicker"])
            vol_res = _try(["/fapi/v3/ticker/24hr", "/fapi/v1/ticker/24hr"])
        except (GeoRestrictedError, HttpError) as exc:
            self.last_errors.append({"market": "swap", "error": str(exc), "status": getattr(exc, "status", None)})
            return []

        def by_sym(res):
            data = res.data
            rows = data if isinstance(data, list) else [data]
            return {str(r.get("symbol") or ""): r for r in rows if isinstance(r, dict)}

        prices, books, vols = by_sym(price_res), by_sym(book_res), by_sym(vol_res)
        prem = {}
        try:
            prem_res = self.client.get(self.bases, "/fapi/v1/premiumIndex")
            prem = by_sym(prem_res)
        except HttpError:
            prem = {}
        out, seen = [], set()
        for inst in wanted:
            native = _match(inst, prices)
            if not native or native in seen:
                continue
            seen.add(native)
            p, b, v, m = prices.get(native) or {}, books.get(native) or {}, vols.get(native) or {}, prem.get(native) or {}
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
                    quoted_at=ms(p.get("time") or v.get("closeTime")),
                    tradable=True,
                    endpoint_used=price_res.endpoint_used,
                    raw={"symbol": native},
                )
            )
        return out


class LighterAdapter:
    name = "lighter"
    docs_url = "https://docs.lighter.xyz/developers/integration-guides/market-data"

    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        self.client = RestClient(cfg, session=session)
        self.bases = list(cfg.base_urls)
        self.market_types = set(cfg.market_types)
        self.last_errors: list[dict] = []
        self._last_payload: Any = None
        self._last_endpoint: Optional[str] = None

    def _details(self) -> Any:
        res = self.client.get(self.bases, "/api/v1/orderBookDetails")
        self._last_payload = res.data
        self._last_endpoint = res.endpoint_used
        return res.data

    def list_instruments(self) -> list[VenueInstrument]:
        self.last_errors = []
        try:
            data = self._details()
        except (GeoRestrictedError, HttpError) as exc:
            self.last_errors.append({"market": "all", "error": str(exc), "status": getattr(exc, "status", None)})
            return []
        items: list[VenueInstrument] = []
        if "swap" in self.market_types:
            for s in data.get("order_book_details") or []:
                if str(s.get("status") or "active") not in {"active", ""}:
                    continue
                symbol = str(s.get("symbol") or "")
                mid = s.get("market_id")
                items.append(
                    VenueInstrument(
                        venue=self.name,
                        venue_symbol=symbol,
                        market_type=MarketType.SWAP,
                        base_native=symbol,
                        quote_native="USD",
                        venue_instrument_id=str(mid) if mid is not None else symbol,
                    )
                )
        if "spot" in self.market_types:
            for s in data.get("spot_order_book_details") or []:
                if str(s.get("status") or "active") not in {"active", ""}:
                    continue
                symbol = str(s.get("symbol") or "")
                mid = s.get("market_id")
                base, quote = (symbol.split("/", 1) + ["USD"])[:2] if "/" in symbol else (symbol, "USD")
                items.append(
                    VenueInstrument(
                        venue=self.name,
                        venue_symbol=symbol,
                        market_type=MarketType.SPOT,
                        base_native=base,
                        quote_native=quote,
                        venue_instrument_id=str(mid) if mid is not None else symbol,
                    )
                )
        return items

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = instruments if instruments is not None else self.list_instruments()
        self.last_errors = []
        try:
            data = self._details() if self._last_payload is None else self._last_payload
            # Always refresh for prices (list may have cached). For fetch, get fresh.
            data = self._details()
        except (GeoRestrictedError, HttpError) as exc:
            self.last_errors.append({"market": "all", "error": str(exc), "status": getattr(exc, "status", None)})
            return []
        rows: dict[str, dict] = {}
        for s in (data.get("order_book_details") or []) + (data.get("spot_order_book_details") or []):
            symbol = str(s.get("symbol") or "")
            mid = s.get("market_id")
            if symbol:
                rows[symbol] = s
            if mid is not None:
                rows[str(mid)] = s
        out, seen = [], set()
        for inst in wanted:
            native = _match(inst, rows)
            if not native:
                continue
            s = rows[native]
            key = str(s.get("market_id") or s.get("symbol"))
            if key in seen:
                continue
            seen.add(key)
            last = s.get("last_trade_price")
            mark = s.get("mark_price")
            # Lighter quotes perps typically in USD; daily_quote_token_volume is quote notional.
            out.append(
                quote_from_parts(
                    venue=self.name,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    base_native=inst.base_native,
                    quote_native=inst.quote_native or "USD",
                    last=last,
                    mark=mark,
                    volume_24h_quote=s.get("daily_quote_token_volume"),
                    tradable=str(s.get("status") or "active") == "active",
                    endpoint_used=self._last_endpoint,
                    raw={"symbol": s.get("symbol"), "market_id": s.get("market_id")},
                )
            )
        return out
