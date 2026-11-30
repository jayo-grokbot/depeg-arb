"""Legacy CoinGecko scan-fill helpers (price substitution is disabled).

`apply_coingecko_fallback` is a no-op: scan and fetch use only official
venue quotes. If a venue cannot be priced, the caller logs the error and
continues with whatever tradable quotes were obtained.

CoinGecko is still used during `update-mappings` for identity
(ticker / coin-id matching) via `depeg_arb.adapters.coingecko` and
`pipeline.run_update_mappings`. That path does not go through this
module.
"""

from __future__ import annotations

from typing import Any, Iterable

from .adapters.coingecko import is_coingecko_quote
from .config import AppConfig
from .mapping.table import TokenTable
from .strategy.fetch_plan import FetchResult


def identify_gaps(result: FetchResult, cfg: AppConfig) -> list[tuple[str, str]]:
    """Return (venue, market_type) pairs missing a live official price or 24h volume.

    Used for diagnostics only. It does not trigger a CoinGecko price fill.
    """
    live_price: set[tuple[str, str]] = set()
    live_volume: set[tuple[str, str]] = set()
    for q in result.quotes:
        if is_coingecko_quote(q):
            continue
        key = (q.venue, q.market_type.value)
        if q.price is not None and q.price > 0:
            live_price.add(key)
        if q.volume_24h_quote is not None and q.volume_24h_quote > 0:
            live_volume.add(key)
    gaps: list[tuple[str, str]] = []
    for vcfg in cfg.enabled_venues():
        if vcfg.name == "coingecko":
            continue
        types = vcfg.market_types or ["spot"]
        for mt in types:
            key = (vcfg.name, mt)
            if key in live_price and key in live_volume:
                continue
            gaps.append(key)
    return gaps


def apply_coingecko_fallback(
    cfg: AppConfig,
    table: TokenTable,
    result: FetchResult,
    *,
    session=None,
    min_interval: float = 1.2,
    adapter=None,
) -> FetchResult:
    """Do not substitute CoinGecko prices for missing venue quotes.

    Kept so older call sites and tests can import the name. Scan/fetch no
    longer invoke this. Flags `coingecko.fallback` / `coingecko.enabled`
    do not attach quotes.
    """
    return result


def gap_summary(gaps: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"venue": v, "market_type": mt} for v, mt in gaps]
