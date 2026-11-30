"""Price fetch STRATEGY (not adapters).

Responsibilities:
- Intersect the local mapping table with each venue's tradable universe
  (cached) so missing symbols are skipped, not requested one-by-one.
- Fan out venue fetches concurrently.
- Retry transient failures.
- Collect errors without aborting the whole scan.
- Attach canonical_id from the mapping table after quotes return.

Adapters only receive the already-intersected instrument list and return
PriceQuotes. Alerting and volume-filter policy do not live here.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from ..config import CEX_VENUES
from ..mapping.table import TokenTable
from ..models import MappingRecord, MarketType, PriceQuote, VenueInstrument, utcnow
from ..adapters.spot_tickers import collect_all_spot_quotes, remember_spot_universe


@dataclass
class VenueFetchResult:
    venue: str
    quotes: list[PriceQuote] = field(default_factory=list)
    requested: int = 0
    skipped_not_listed: int = 0
    error: Optional[str] = None
    error_status: Optional[int] = None
    elapsed_ms: int = 0
    listed: int = 0
    all_spot_quotes: list[PriceQuote] = field(default_factory=list)


@dataclass
class FetchResult:
    quotes: list[PriceQuote]
    per_venue: list[VenueFetchResult]
    fetched_at: datetime
    all_spot_quotes: list[PriceQuote] = field(default_factory=list)

    def errors(self) -> list[dict[str, Any]]:
        return [
            {"venue": r.venue, "error": r.error, "status": r.error_status, "elapsed_ms": r.elapsed_ms}
            for r in self.per_venue
            if r.error
        ]


class UniverseCache:
    def __init__(self, ttl_seconds: int = 600):
        self.ttl = ttl_seconds
        self._data: dict[str, tuple[float, list[VenueInstrument]]] = {}

    def get(self, venue: str) -> list[VenueInstrument] | None:
        hit = self._data.get(venue)
        if not hit:
            return None
        ts, items = hit
        if time.time() - ts > self.ttl:
            return None
        return items

    def put(self, venue: str, items: list[VenueInstrument]) -> None:
        self._data[venue] = (time.time(), items)


def mappings_to_instruments(records: list[MappingRecord]) -> list[VenueInstrument]:
    items = []
    for rec in records:
        items.append(
            VenueInstrument(
                venue=rec.venue,
                venue_symbol=rec.venue_symbol,
                market_type=rec.market_type,
                base_native=rec.base_native or "",
                quote_native=rec.quote or "",
                active=True,
                venue_instrument_id=rec.venue_instrument_id,
                chain=rec.chain,
                contract=rec.contract,
                pair_address=rec.pair_address,
                dex_id=rec.dex_id,
            )
        )
    return items


def _alias_set(inst: VenueInstrument) -> set[str]:
    from ..adapters.base import instrument_aliases

    return {a.upper() for a in instrument_aliases(inst)}


def intersect_with_universe(
    requested: list[VenueInstrument],
    universe: list[VenueInstrument] | None,
) -> tuple[list[VenueInstrument], int]:
    """Return (kept, n_skipped). If universe is None/empty and this venue
    cannot list (e.g. Uniswap), keep requested as-is (table is the universe).
    """
    if not universe:
        return list(requested), 0
    avail: set[str] = set()
    for u in universe:
        avail |= _alias_set(u)
    kept = []
    skipped = 0
    for inst in requested:
        if _alias_set(inst) & avail:
            # Prefer universe's native id / symbol when we have a match.
            kept.append(inst)
        else:
            skipped += 1
    return kept, skipped


def _retry(fn: Callable[[], Any], retries: int) -> Any:
    last = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — strategy records the error
            last = exc
            if attempt < retries:
                time.sleep(0.4 * (2 ** attempt))
                continue
            raise last


class FetchStrategy:
    def __init__(
        self,
        *,
        concurrency: int = 6,
        universe_ttl_seconds: int = 600,
        retry_count: int = 2,
        cache: UniverseCache | None = None,
    ):
        self.concurrency = max(1, concurrency)
        self.retry_count = max(0, retry_count)
        self.cache = cache or UniverseCache(ttl_seconds=universe_ttl_seconds)

    def fetch(
        self,
        adapters: list[Any],
        table: TokenTable,
        *,
        only_active_tokens: bool = True,
    ) -> FetchResult:
        jobs = []
        for adapter in adapters:
            records = table.active_mappings_for_venue(adapter.name, only_active_tokens=only_active_tokens)
            requested = mappings_to_instruments(records)
            jobs.append((adapter, requested))

        results: list[VenueFetchResult] = []
        with ThreadPoolExecutor(max_workers=min(self.concurrency, max(1, len(jobs)))) as pool:
            futs = {pool.submit(self._fetch_one, adapter, requested): adapter.name for adapter, requested in jobs}
            for fut in as_completed(futs):
                results.append(fut.result())

        results.sort(key=lambda r: r.venue)
        quotes: list[PriceQuote] = []
        all_spot: list[PriceQuote] = []
        for r in results:
            for q in r.quotes:
                table.assign(q)
                quotes.append(q)
            all_spot.extend(r.all_spot_quotes or [])
        return FetchResult(quotes=quotes, per_venue=results, fetched_at=utcnow(), all_spot_quotes=all_spot)

    def _collect_all_spot(self, adapter, result: VenueFetchResult) -> None:
        result.all_spot_quotes = collect_all_spot_quotes(adapter)

    def _fetch_one(self, adapter: Any, requested: list[VenueInstrument]) -> VenueFetchResult:
        t0 = time.time()
        venue = getattr(adapter, "name", "unknown")
        result = VenueFetchResult(venue=venue, requested=len(requested))
        need_all_spot = venue in CEX_VENUES
        if not requested and not need_all_spot:
            result.elapsed_ms = int((time.time() - t0) * 1000)
            return result
        to_fetch = requested
        try:
            universe = self.cache.get(venue)
            if universe is None:
                def _list():
                    return adapter.list_instruments()
                # On-chain adapters return [] on list; treat as "no universe filter".
                universe = _retry(_list, self.retry_count)
                self.cache.put(venue, universe or [])
            remember_spot_universe(adapter, universe or [])
            result.listed = len(universe or [])
            kept, skipped = intersect_with_universe(requested, universe)
            result.skipped_not_listed = skipped
            # If the venue listed nothing (list failed soft or on-chain), still try fetch with requested.
            to_fetch = kept if (universe) else requested
            if universe and not kept and skipped == len(requested) and not need_all_spot:
                result.elapsed_ms = int((time.time() - t0) * 1000)
                return result
            # CEX with no mapped spots still fetches all-market tickers once for the stablecoin monitor.
            if need_all_spot and not to_fetch:
                to_fetch = []

            def _quotes():
                return adapter.fetch_quotes(to_fetch)

            quotes = _retry(_quotes, self.retry_count) or []
            result.quotes = quotes
            # Surface adapter-collected geo errors even if some markets succeeded.
            for err in getattr(adapter, "last_errors", []) or []:
                if result.error:
                    result.error += f"; {err.get('market')}: {err.get('error')}"
                else:
                    result.error = f"{err.get('market')}: {err.get('error')}"
                    result.error_status = err.get("status")
        except Exception as exc:
            result.error = str(exc)
            result.error_status = getattr(exc, "status", None)
            # Legitimate fallback: official REST geo-blocked -> ccxt on official hosts.
            if _should_try_ccxt(venue, exc, result):
                try:
                    fb_quotes, fb_err = _ccxt_fallback(adapter, to_fetch)
                    if fb_quotes:
                        result.quotes = fb_quotes
                        result.error = (result.error or "") + "; recovered_via=ccxt_fallback"
                    elif fb_err:
                        result.error = (result.error or "") + f"; ccxt_fallback: {fb_err}"
                except Exception as exc2:
                    result.error = (result.error or "") + f"; ccxt_fallback: {exc2}"
        else:
            if (not result.quotes) and result.error and _looks_geo_status(result.error_status, result.error):
                try:
                    fb_quotes, fb_err = _ccxt_fallback(adapter, to_fetch)
                    if fb_quotes:
                        result.quotes = fb_quotes
                        result.error = (result.error or "") + "; recovered_via=ccxt_fallback"
                    elif fb_err:
                        result.error = (result.error or "") + f"; ccxt_fallback: {fb_err}"
                except Exception as exc2:
                    result.error = (result.error or "") + f"; ccxt_fallback: {exc2}"
        self._collect_all_spot(adapter, result)
        result.elapsed_ms = int((time.time() - t0) * 1000)
        return result


def _looks_geo_status(status, text: str | None) -> bool:
    from ..http_util import looks_like_geo_block

    return looks_like_geo_block(status, text or "")


def _should_try_ccxt(venue: str, exc: Exception, result: VenueFetchResult) -> bool:
    from ..config import CEX_VENUES
    from ..adapters.ccxt_fallback import CCXT_IDS

    if venue not in CEX_VENUES or venue not in CCXT_IDS:
        return False
    return _looks_geo_status(getattr(exc, "status", None) or result.error_status, str(exc))


def _ccxt_fallback(adapter, instruments):
    from ..adapters.ccxt_fallback import CcxtFallbackAdapter

    cfg = getattr(adapter, "cfg", None)
    if cfg is None:
        return [], "no_venue_config"
    fb = CcxtFallbackAdapter(cfg)
    try:
        quotes = fb.fetch_quotes(instruments)
        return quotes, None
    finally:
        fb.close()
