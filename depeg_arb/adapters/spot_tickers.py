"""Retain all-market CEX spot quotes from an already-fetched ticker payload.

CEX adapters download the official all-market spot ticker endpoint once per
fetch. These helpers stash every listed spot quote from that payload so the
stablecoin monitor can reuse it without a second ticker request.
"""

from __future__ import annotations

from ..models import MarketType, PriceQuote, VenueInstrument
from .base import compact_symbol


def remember_spot_universe(adapter, instruments: list[VenueInstrument] | None) -> None:
    adapter.last_spot_universe = [
        i for i in (instruments or []) if getattr(i, "market_type", None) == MarketType.SPOT
    ]


def spot_universe(adapter, wanted: list[VenueInstrument] | None) -> list[VenueInstrument]:
    uni = [
        i
        for i in (getattr(adapter, "last_spot_universe", None) or [])
        if getattr(i, "market_type", None) == MarketType.SPOT
    ]
    if uni:
        return uni
    return [i for i in (wanted or []) if getattr(i, "market_type", None) == MarketType.SPOT]


def _keys(*values: object) -> set[str]:
    out: set[str] = set()
    for value in values:
        if not value:
            continue
        text = str(value).upper()
        out.add(text)
        compact = compact_symbol(text)
        if compact:
            out.add(compact)
    return out


def instrument_alias_keys(inst: VenueInstrument) -> set[str]:
    keys = _keys(inst.venue_instrument_id, inst.venue_symbol)
    base = (inst.base_native or "").upper()
    quote = (inst.quote_native or "").upper()
    if base and quote:
        keys |= _keys(f"{base}{quote}", f"{base}/{quote}", f"{base}-{quote}", f"{base}_{quote}")
    return keys


def quote_alias_keys(quote: PriceQuote) -> set[str]:
    raw = quote.raw or {}
    keys = _keys(
        quote.venue_symbol,
        raw.get("symbol"),
        raw.get("currency_pair"),
        raw.get("instId"),
        raw.get("contract"),
    )
    base = (quote.base_native or "").upper()
    q = (quote.quote_native or "").upper()
    if base and q:
        keys |= _keys(f"{base}{q}", f"{base}/{q}", f"{base}-{q}", f"{base}_{q}")
    return keys


def filter_wanted_quotes(
    all_quotes: list[PriceQuote],
    wanted: list[VenueInstrument] | None,
) -> list[PriceQuote]:
    if not wanted:
        return []
    aliases: set[str] = set()
    for inst in wanted:
        aliases |= instrument_alias_keys(inst)
    out: list[PriceQuote] = []
    seen: set[tuple[str, str, str]] = set()
    for quote in all_quotes:
        if quote.market_type != MarketType.SPOT:
            continue
        key = (quote.venue, quote.venue_symbol, quote.market_type.value)
        if key in seen:
            continue
        if quote_alias_keys(quote) & aliases:
            seen.add(key)
            out.append(quote)
    return out


def stash_and_filter_spot_quotes(
    adapter,
    all_quotes: list[PriceQuote],
    wanted: list[VenueInstrument] | None,
) -> list[PriceQuote]:
    adapter.last_all_spot_quotes = list(all_quotes)
    return filter_wanted_quotes(all_quotes, wanted)


def collect_all_spot_quotes(adapter) -> list[PriceQuote]:
    return [q for q in (getattr(adapter, "last_all_spot_quotes", None) or []) if q.market_type == MarketType.SPOT]
