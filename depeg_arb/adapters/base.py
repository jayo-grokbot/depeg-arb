"""Venue adapter protocol: given instruments, return PriceQuotes.

Adapters must not contain alerting, mapping-table writes, or volume-filter
policy. Universe discovery (`list_instruments`) is allowed so the fetch
strategy can intersect the local table with what the venue actually lists.
"""

from __future__ import annotations

from typing import Optional, Protocol

from ..models import PriceQuote, VenueInstrument


class VenueAdapter(Protocol):
    name: str

    def list_instruments(self) -> list[VenueInstrument]:
        """Return currently listed markets (or the configured universe)."""

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        """Batch-fetch quotes for the given instruments; skip symbols not listed."""


def compact_symbol(symbol: str) -> str:
    """BTC/USDT:USDT -> BTCUSDT, BTC-USDT-SWAP -> BTCUSDTSWAP, XBTUSDT -> XBTUSDT."""
    s = (symbol or "").upper().replace(" ", "")
    for ch in ("/", "_", "-", ":"):
        s = s.replace(ch, "")
    return s


def instrument_aliases(inst: VenueInstrument) -> set[str]:
    keys = {inst.venue_symbol, compact_symbol(inst.venue_symbol)}
    if inst.venue_instrument_id:
        keys.add(inst.venue_instrument_id)
        keys.add(compact_symbol(inst.venue_instrument_id))
    return {k for k in keys if k}


def index_instruments(instruments: list[VenueInstrument]) -> dict[str, VenueInstrument]:
    """Map compact symbol / native id -> instrument. First wins."""
    out: dict[str, VenueInstrument] = {}
    for inst in instruments:
        for key in instrument_aliases(inst):
            out.setdefault(key.upper(), inst)
    return out


def pick_requested(
    requested: list[VenueInstrument] | None,
    available_by_alias: dict[str, object],
) -> list[VenueInstrument]:
    """Keep only requested instruments that exist in the venue universe.

    `available_by_alias` maps compact upper-case ids to any truthy value
    (ticker row or VenueInstrument). Missing symbols are skipped, not 404'd.
    """
    if requested is None:
        # Not used for "fetch everything"; callers should pass a list.
        return []
    avail = {k.upper() for k in available_by_alias}
    kept: list[VenueInstrument] = []
    seen: set[int] = set()
    for inst in requested:
        aliases = instrument_aliases(inst)
        if any(a.upper() in avail for a in aliases):
            if id(inst) not in seen:
                kept.append(inst)
                seen.add(id(inst))
    return kept
