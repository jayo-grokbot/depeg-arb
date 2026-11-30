"""Attach official coin ids to venue listings. Never invent token mappings.

A listing gets a coingecko_id only when exactly one official market-data
ticker matches that venue's (base, quote) pair, or when a contract already
maps through CoinGecko /coins/list platforms.

Ticker identity may come from:
- official CoinGecko /exchanges/{id}/tickers (spot) or
  /derivatives/exchanges/{id}?include_tickers=... (perpetuals)
- official CoinMarketCap /v1/exchange/market-pairs/latest (requires API key)
- official CoinPaprika /exchanges/{id}/markets

Ambiguous tickers are left unset (review / ignored, not auto-merged).
Sources other than CoinGecko are recorded on `identity_source` and later
mapping evidence; they are never used to qualify 30-day volume.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Optional

from ..adapters.coingecko import CG_EXCHANGE_IDS, CG_PLATFORM_TO_CHAIN
from ..models import VenueInstrument, normalize_address, normalize_chain


def build_ticker_index(
    tickers_by_exchange: dict[str, list[dict[str, Any]]],
) -> tuple[dict[tuple[str, str, str], set[str]], dict[tuple[str, str, str], str]]:
    """(cg_exchange_id, BASE, QUOTE) -> set of coingecko ids, plus a preferred source."""
    index: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    sources: dict[tuple[str, str, str], str] = {}
    source_rank = {"coingecko": 0, "coinmarketcap": 1, "coinpaprika": 2}
    for ex_id, rows in (tickers_by_exchange or {}).items():
        for t in rows or []:
            if not isinstance(t, dict):
                continue
            coin_id = str(t.get("coin_id") or "").strip()
            base = str(t.get("base") or "").upper().strip()
            target = str(t.get("target") or "").upper().strip()
            if not coin_id or not base or not target:
                continue
            if t.get("is_stale"):
                continue
            key = (ex_id, base, target)
            index[key].add(coin_id)
            src = str(t.get("_source") or "coingecko")
            prev = sources.get(key)
            if prev is None or source_rank.get(src, 9) < source_rank.get(prev, 9):
                sources[key] = src
    return index, sources


def enrich_listings(
    listings: Iterable[VenueInstrument],
    *,
    ticker_index: Optional[dict[tuple[str, str, str], set[str]]] = None,
    ticker_sources: Optional[dict[tuple[str, str, str], str]] = None,
    contract_index: Optional[dict[str, str]] = None,
    tickers_by_exchange: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> dict[str, int]:
    """Mutate listings in place. Returns simple counters."""
    if ticker_index is not None:
        if isinstance(ticker_index, tuple) and len(ticker_index) == 2 and ticker_sources is None:
            index, sources = ticker_index
        else:
            index = ticker_index[0] if isinstance(ticker_index, tuple) else ticker_index
            sources = ticker_sources or (ticker_index[1] if isinstance(ticker_index, tuple) and len(ticker_index) == 2 else {})
    else:
        index, sources = build_ticker_index(tickers_by_exchange or {})
    contract_index = contract_index or {}
    stats = {
        "already": 0,
        "from_ticker": 0,
        "from_contract": 0,
        "ambiguous": 0,
        "unmatched": 0,
        "from_coingecko": 0,
        "from_coinmarketcap": 0,
        "from_coinpaprika": 0,
    }
    for inst in listings:
        if inst.coingecko_id:
            stats["already"] += 1
            continue
        if inst.chain and inst.contract:
            key = f"{normalize_chain(inst.chain)}:{normalize_address(inst.chain, inst.contract)}"
            gid = contract_index.get(key)
            if gid:
                inst.coingecko_id = gid
                inst.identity_source = inst.identity_source or "coingecko_contract"
                stats["from_contract"] += 1
                continue
        ex_id = CG_EXCHANGE_IDS.get((inst.venue, inst.market_type.value if hasattr(inst.market_type, "value") else str(inst.market_type)))
        if not ex_id:
            stats["unmatched"] += 1
            continue
        base = (inst.base_native or "").upper()
        quote = (inst.quote_native or "").upper()
        ids = index.get((ex_id, base, quote)) or set()
        if len(ids) == 1:
            inst.coingecko_id = next(iter(ids))
            src = sources.get((ex_id, base, quote)) or "coingecko"
            inst.identity_source = src
            stats["from_ticker"] += 1
            if src in {"coingecko", "coinmarketcap", "coinpaprika"}:
                stats[f"from_{src}"] = stats.get(f"from_{src}", 0) + 1
        elif len(ids) > 1:
            stats["ambiguous"] += 1
        else:
            stats["unmatched"] += 1
    return stats


# Re-export so callers can document the platform map they use.
PLATFORM_TO_CHAIN = CG_PLATFORM_TO_CHAIN


def ticker_usd_price(row: dict[str, Any]):
    """Best-effort official USD last from a CG / CMC / Paprika ticker row."""
    from decimal import Decimal

    if not isinstance(row, dict):
        return None

    def _dec(v):
        if v is None or v == "":
            return None
        try:
            d = Decimal(str(v))
        except Exception:
            return None
        return d if d > 0 else None

    converted = row.get("converted_last") or {}
    if isinstance(converted, dict):
        px = _dec(converted.get("usd"))
        if px is not None:
            return px
    quotes = row.get("quotes") or row.get("quote") or {}
    if isinstance(quotes, dict):
        usd = quotes.get("USD") or quotes.get("usd")
        if isinstance(usd, dict):
            px = _dec(usd.get("price") or usd.get("last") or usd.get("close"))
            if px is not None:
                return px
        # CMC quote may nest under a convert key only
    target = str(row.get("target") or row.get("quote") or "").upper().strip()
    if target in {"USD", "USDT", "USDC", "FDUSD", "USDE", "DAI", "USDTE", "USDCE"}:
        px = _dec(row.get("last") or row.get("price"))
        if px is not None:
            return px
    return None


def attach_listing_prices(
    listings: Iterable[VenueInstrument],
    tickers_by_exchange: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> int:
    """Fill VenueInstrument.price_usd from CoinGecko / CMC / Paprika identity tickers.

    Retired for the name+price identity fallback, which must use official
    venue last/mark via `attach_venue_listing_prices` instead. Left in place
    so callers that still want identity-ticker prices can opt in explicitly.
    These prices never admit volume.
    """
    index: dict[tuple[str, str, str], Any] = {}
    for ex_id, rows in (tickers_by_exchange or {}).items():
        for t in rows or []:
            if not isinstance(t, dict):
                continue
            px = ticker_usd_price(t)
            if px is None:
                continue
            base = str(t.get("base") or "").upper().strip()
            target = str(t.get("target") or "").upper().strip()
            if not base or not target:
                continue
            index[(ex_id, base, target)] = px
    attached = 0
    for inst in listings:
        if getattr(inst, "price_usd", None) is not None:
            continue
        ex_id = CG_EXCHANGE_IDS.get(
            (inst.venue, inst.market_type.value if hasattr(inst.market_type, "value") else str(inst.market_type))
        )
        if not ex_id:
            continue
        px = index.get((ex_id, (inst.base_native or "").upper(), (inst.quote_native or "").upper()))
        if px is not None:
            inst.price_usd = px
            attached += 1
    return attached



VENUE_USD_QUOTES = frozenset({"USD", "USDT", "USDC"})


def official_quote_usd_price(quote):
    """Official venue last, else mark, else the adapter's chosen price.

    Only USDT/USDC/USD quotes are treated as USD. Never invent a price or
    convert other quote currencies.
    """
    from decimal import Decimal

    if quote is None:
        return None
    q = (getattr(quote, "quote_native", None) or "").upper()
    if q not in VENUE_USD_QUOTES:
        return None

    def _pos(v):
        if v is None or v == "":
            return None
        try:
            d = v if isinstance(v, Decimal) else Decimal(str(v))
        except Exception:
            return None
        return d if d > 0 else None

    for attr in ("last", "mark", "price"):
        px = _pos(getattr(quote, attr, None))
        if px is not None:
            return px
    return None


def attach_venue_listing_prices(listings, quotes) -> int:
    """Fill VenueInstrument.price_usd from official venue last/mark when missing.

    Used by the name+price identity fallback. Does not read CoinGecko or
    CoinPaprika tickers. Existing price_usd on the instrument is left as-is
    (callers must only put official venue USD there). Quotes whose currency
    is not USD/USDT/USDC are ignored.
    """
    from ..adapters.base import compact_symbol
    from ..models import mapping_key

    index: dict[str, object] = {}
    alias_index: dict[tuple[str, str, str], object] = {}
    for quote in quotes or []:
        px = official_quote_usd_price(quote)
        if px is None:
            continue
        venue = (getattr(quote, "venue", None) or "").lower()
        symbol = getattr(quote, "venue_symbol", None) or ""
        market = getattr(quote, "market_type", None)
        key = mapping_key(venue, symbol, market)
        index[key] = px
        compact = compact_symbol(symbol)
        mt = market.value if hasattr(market, "value") else str(market or "")
        if compact:
            alias_index.setdefault((venue, compact, mt), px)
        # also index compact base+quote
        base = (getattr(quote, "base_native", None) or "").upper()
        q = (getattr(quote, "quote_native", None) or "").upper()
        if base and q:
            alias_index.setdefault((venue, compact_symbol(f"{base}{q}"), mt), px)

    attached = 0
    for inst in listings or []:
        if getattr(inst, "price_usd", None) is not None:
            continue
        if (inst.quote_native or "").upper() not in VENUE_USD_QUOTES:
            continue
        px = index.get(inst.mapping_key())
        if px is None:
            venue = (inst.venue or "").lower()
            mt = inst.market_type.value if hasattr(inst.market_type, "value") else str(inst.market_type or "")
            for raw in (inst.venue_symbol, inst.venue_instrument_id, f"{inst.base_native or ''}{inst.quote_native or ''}"):
                compact = compact_symbol(raw or "")
                if not compact:
                    continue
                px = alias_index.get((venue, compact, mt))
                if px is not None:
                    break
        if px is not None:
            inst.price_usd = px
            attached += 1
    return attached
