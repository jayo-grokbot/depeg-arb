"""Collect venue-ticker identity from official market-data APIs.

Primary: CoinGecko (spot /exchanges/{id}/tickers, derivatives
/derivatives/exchanges/{id}?include_tickers=...).

Also always wired (not only mid-run failure handling):
- CoinMarketCap official market-pairs, when an API key is present
- CoinPaprika official /exchanges/{id}/markets (keyless public API)

These feeds fill identity gaps so listings can auto-map. They must not be used
to admit a pair on 30-day volume. When a non-CoinGecko row is used, it is
labelled with `_source` (and later mapping evidence / quote notes).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Optional

from ..adapters.coinmarketcap import CoinMarketCapAdapter, CoinMarketCapKeyMissing
from ..adapters.coinpaprika import CoinPaprikaAdapter
from ..adapters.coingecko import CG_EXCHANGE_IDS, CoinGeckoAdapter
from ..logutil import echo, redact
from ..models import is_table_market_type


PERP_CONTRACT_TYPES = {"perpetual", "perpetuals", "swap", "current", "perpetual_swap", ""}


def _is_dated_future_ticker(row: dict[str, Any]) -> bool:
    ct = str(row.get("contract_type") or "").strip().lower()
    if ct in {"futures", "future", "dated", "delivery", "quarterly"}:
        return True
    if row.get("expired_at") and ct not in PERP_CONTRACT_TYPES:
        return True
    return False


def _keep_ticker(row: dict[str, Any], *, exchange_id: str) -> bool:
    if not isinstance(row, dict):
        return False
    if not str(row.get("coin_id") or "").strip():
        return False
    if not str(row.get("base") or "").strip() or not str(row.get("target") or "").strip():
        return False
    if row.get("is_stale"):
        return False
    # Derivative exchange indexes are used for swap listings only.
    from ..adapters.coingecko import CG_EXCHANGE_IDS as ids

    mt = None
    for (venue, market), ex in ids.items():
        if ex == exchange_id:
            mt = market
            break
    if mt in {"swap", "future"} and _is_dated_future_ticker(row):
        return False
    return True


def merge_identity_tickers(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    *,
    exchange_id: str,
) -> tuple[list[dict[str, Any]], int]:
    """Add incoming tickers only for (base, target) pairs that have no coin yet.

    Does not overwrite a unique CoinGecko (or earlier) match, so a second
    source cannot make an unambiguous pair ambiguous.
    """
    have: set[tuple[str, str]] = set()
    out = list(existing)
    for t in existing:
        if not isinstance(t, dict):
            continue
        base = str(t.get("base") or "").upper().strip()
        target = str(t.get("target") or "").upper().strip()
        if base and target and t.get("coin_id"):
            have.add((base, target))
    added = 0
    for t in incoming or []:
        if not _keep_ticker(t, exchange_id=exchange_id):
            continue
        base = str(t.get("base") or "").upper().strip()
        target = str(t.get("target") or "").upper().strip()
        if (base, target) in have:
            continue
        have.add((base, target))
        t = dict(t)
        t["base"] = base
        t["target"] = target
        t["_exchange_id"] = t.get("_exchange_id") or exchange_id
        out.append(t)
        added += 1
    return out, added


def collect_identity_tickers(
    exchange_ids: Iterable[str],
    *,
    gecko: Optional[CoinGeckoAdapter] = None,
    cmc: Optional[CoinMarketCapAdapter] = None,
    paprika: Optional[CoinPaprikaAdapter] = None,
    known_gecko_ids: Optional[Iterable[str]] = None,
    fetch_cache=None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Fetch and merge identity tickers for each CoinGecko exchange id.

    CMC and CoinPaprika are invoked as first-class sources whenever the
    adapters are provided — not only if CoinGecko throws mid-run. CMC still
    requires a key; a missing key is recorded and that source is not pretended
    to have succeeded.
    """
    wanted = [ex for ex in dict.fromkeys(exchange_ids) if ex]
    known = set(known_gecko_ids or [])
    tickers_by_ex: dict[str, list[dict[str, Any]]] = {ex: [] for ex in wanted}
    stats: dict[str, Any] = {
        "coingecko": {},
        "coinmarketcap": {},
        "coinpaprika": {},
        "merged": {},
        "cmc_key_missing": False,
        "sources_used": [],
    }

    if fetch_cache is not None and getattr(fetch_cache, "is_replay", False):
        _markets, _contracts, tickers, stats, _errors = fetch_cache.require_identity()
        return tickers, stats

    if gecko is not None:
        echo("CoinGecko: fetching official exchange / derivatives tickers for identity...", flush=True)
        for ex in wanted:
            rows = gecko.fetch_identity_tickers(ex)
            if fetch_cache is not None and getattr(fetch_cache, "is_record", False):
                fetch_cache.save_source_tickers("coingecko", ex, rows)
            kept = [t for t in rows if _keep_ticker(t, exchange_id=ex)]
            for t in kept:
                t.setdefault("_source", "coingecko")
                t.setdefault("_exchange_id", ex)
            tickers_by_ex[ex] = kept
            stats["coingecko"][ex] = len(kept)
            echo(f"  CoinGecko {ex}: {len(kept)} identity tickers", flush=True)
        if any(stats["coingecko"].values()):
            stats["sources_used"].append("coingecko")

    if cmc is not None:
        if not cmc.has_key():
            stats["cmc_key_missing"] = True
            echo(
                "CoinMarketCap: not used — no official API key in "
                "CMC_PRO_API_KEY / COINMARKETCAP_API_KEY / CMC_API_KEY. "
                "Market-pairs officially require a key (error 1005 / HTTP 403 without one). "
                "Identity enrichment will continue with CoinGecko and CoinPaprika.",
                flush=True,
            )
        else:
            echo(
                "CoinMarketCap: fetching official /v1/exchange/market-pairs/latest for identity "
                "(not used for 30d volume admission)...",
                flush=True,
            )
            used = False
            for ex in wanted:
                try:
                    rows = cmc.fetch_tickers_for_cg_exchange(ex, known_gecko_ids=known)
                except CoinMarketCapKeyMissing as exc:
                    stats["cmc_key_missing"] = True
                    echo(redact(f"CoinMarketCap: {exc}"), flush=True)
                    break
                except Exception as exc:
                    cmc.last_errors.append({"exchange": ex, "error": str(exc), "status": getattr(exc, "status", None)})
                    echo(redact(f"  CoinMarketCap {ex}: ERR {type(exc).__name__}: {exc}"), flush=True)
                    rows = []
                if fetch_cache is not None and getattr(fetch_cache, "is_record", False):
                    fetch_cache.save_source_tickers("coinmarketcap", ex, rows)
                merged, added = merge_identity_tickers(tickers_by_ex.get(ex) or [], rows, exchange_id=ex)
                tickers_by_ex[ex] = merged
                stats["coinmarketcap"][ex] = {"fetched": len(rows), "added": added}
                echo(f"  CoinMarketCap {ex}: fetched={len(rows)} added_new_pairs={added}", flush=True)
                if rows:
                    used = True
            if used:
                stats["sources_used"].append("coinmarketcap")

    if paprika is not None:
        echo(
            "CoinPaprika: fetching official /exchanges/{id}/markets for identity "
            "(not used for 30d volume admission)...",
            flush=True,
        )
        used = False
        for ex in wanted:
            try:
                rows = paprika.fetch_tickers_for_cg_exchange(ex, known_gecko_ids=known)
            except Exception as exc:
                paprika.last_errors.append({"exchange": ex, "error": str(exc), "status": getattr(exc, "status", None)})
                echo(redact(f"  CoinPaprika {ex}: ERR {type(exc).__name__}: {exc}"), flush=True)
                rows = []
            if fetch_cache is not None and getattr(fetch_cache, "is_record", False):
                fetch_cache.save_source_tickers("coinpaprika", ex, rows)
            merged, added = merge_identity_tickers(tickers_by_ex.get(ex) or [], rows, exchange_id=ex)
            tickers_by_ex[ex] = merged
            stats["coinpaprika"][ex] = {"fetched": len(rows), "added": added}
            echo(f"  CoinPaprika {ex}: fetched={len(rows)} added_new_pairs={added}", flush=True)
            if rows:
                used = True
        if used:
            stats["sources_used"].append("coinpaprika")

    for ex, rows in tickers_by_ex.items():
        stats["merged"][ex] = len(rows)
        echo(f"  identity tickers merged {ex}: {len(rows)}", flush=True)
    return tickers_by_ex, stats


def wanted_cg_exchange_ids(enabled_venues) -> list[str]:
    wanted: list[str] = []
    for vcfg in enabled_venues:
        for mt in vcfg.market_types or ["spot"]:
            if not is_table_market_type(mt):
                continue
            ex = CG_EXCHANGE_IDS.get((vcfg.name, mt))
            if ex and ex not in wanted:
                wanted.append(ex)
    return wanted
