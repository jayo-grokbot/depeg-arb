"""Admission / retention filter based on per-trading-pair 30-day volume.

Rule (configurable, default USD 500,000 over 30 complete UTC days):
  each mapping row is a single trading pair (venue + market_type +
  venue_symbol / instrument). That pair is written to mappings.csv only
  when *its own* 30-day arithmetic mean daily USD volume is strictly
  greater than the floor. Pairs on the same venue are never summed.
  A token stays in tokens.csv only if at least one pair qualifies.

How a pair is judged
--------------------
- Official 1-day klines supply each CEX/perp pair's daily USD volume.
  On-chain venues are judged later by the on-chain subset (and the stock
  product-line module) using an independent 10-complete-UTC-day per-pool
  average, not this 30-day CEX/perp floor. Stable quotes
  (USDT/USDC/USD/...) are treated as 1 USD.
- Missing days are omitted from the average, not zeroed. A blocked or
  empty history does not qualify the pair (and is not treated as 0).
- Dated futures are never admitted (is_table_market_type).
- CoinGecko coin-level total_volume / market_chart must not qualify a
  pair. A CoinGecko exchange ticker may be used only when it is clearly
  that venue's volume for that pair and the source is labelled; this
  module does not treat a 24h ticker or a coin-level chart as a 30-day
  average.
- 24h figures (aggregate_volumes) stay diagnostic only (`volume_24h_usd`).

Status changes are written back to the same local token table:
- Below-floor pairs are removed from mappings (not written / not kept).
- New candidates with no qualifying pair never become active (pruned later).
- Existing active tokens that later have no qualifying pair are set to
  `below_volume_floor` (not silently left active, not deleted).
- Tokens that recover (at least one pair above the floor) are set back
  to `active`. `volume_30d_avg_usd` stores the best admitted pair's average.
- Meme-flagged tokens are never auto-activated, regardless of volume.
- On-chain (Uniswap / Raydium / Curve / PancakeSwap) mappings are left
  for the on-chain subset pass, which applies an independent 10-complete-
  UTC-day per-pool floor (default strictly greater than $50,000; the
  stock product-line uses its own 10d floor, default strictly greater
  than $10,000) and only to tokens that already have at least one
  qualifying CEX/perp pair.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from ..adapters.coingecko import is_coingecko_quote
from ..models import (
    CanonicalInstrument,
    MappingStatus,
    PriceQuote,
    TokenStatus,
    jsonable,
    is_table_market_type,
)
from .table import TokenTable

# On-chain pairs are judged later, per pool, and only for CEX/perp-admitted tokens.
# Keep this in sync with onchain_subset.ONCHAIN_VENUES (all four venues).
ONCHAIN_VENUES = {"uniswap", "raydium", "curve", "pancakeswap"}


@dataclass
class VolumeBreakdown:
    canonical_id: str
    total_usd: Decimal
    venue_usd: Decimal = field(default_factory=lambda: Decimal(0))
    coingecko_exchange_usd: Decimal = field(default_factory=lambda: Decimal(0))
    coingecko_total_usd: Decimal = field(default_factory=lambda: Decimal(0))
    admission_source: str = "venues_only"
    parts: list[dict] = field(default_factory=list)
    missing_venues: list[str] = field(default_factory=list)
    mapped_venues: int = 0
    venues_with_volume: int = 0
    note: str = ""

    def as_dict(self) -> dict:
        return jsonable(
            {
                "canonical_id": self.canonical_id,
                "total_usd": self.total_usd,
                "venue_usd": self.venue_usd,
                "coingecko_exchange_usd": self.coingecko_exchange_usd,
                "coingecko_total_usd": self.coingecko_total_usd,
                "admission_source": self.admission_source,
                "mapped_venues": self.mapped_venues,
                "venues_with_volume": self.venues_with_volume,
                "missing_venues": self.missing_venues,
                "note": self.note,
                "parts": self.parts,
            }
        )


def volume_quote_to_usd(quote: PriceQuote, stable_quotes: list[str]) -> Optional[Decimal]:
    if quote.volume_24h_quote is None:
        return None
    ccy = (quote.quote_native or "").upper()
    if ccy in {s.upper() for s in stable_quotes} | {"USD"}:
        return quote.volume_24h_quote
    # If the quote currency itself is the asset priced in a stable, callers
    # should pre-convert. We do not invent an FX here.
    return None


def aggregate_volumes(
    table: TokenTable,
    quotes: list[PriceQuote],
    *,
    stable_quotes: list[str],
) -> dict[str, VolumeBreakdown]:
    # Assign canonical ids when missing.
    for q in quotes:
        if not q.canonical_id:
            table.assign(q)

    quotes_by_cid: dict[str, list[PriceQuote]] = {}
    for q in quotes:
        if q.canonical_id:
            quotes_by_cid.setdefault(q.canonical_id, []).append(q)

    out: dict[str, VolumeBreakdown] = {}
    for cid, tok in table.canonical.items():
        mapped = [
            m
            for m in table.mappings.values()
            if m.canonical_id == cid and m.status.value == "active" and is_table_market_type(m.market_type)
        ]
        mapped_keys = {(m.venue, m.venue_symbol, m.market_type.value) for m in mapped}
        parts = []
        seen = set()
        venue_usd = Decimal(0)
        cg_ex_usd = Decimal(0)
        cg_total_usd = Decimal(0)
        cg_ex_seen: set[tuple[str, str]] = set()  # (filling_for, market_type)
        for q in quotes_by_cid.get(cid, []):
            if not is_table_market_type(q.market_type):
                continue
            usd = volume_quote_to_usd(q, stable_quotes)
            if usd is None and (q.quote_native or "").upper() == "USD" and q.volume_24h_quote is not None:
                usd = q.volume_24h_quote
            if usd is None:
                continue
            if is_coingecko_quote(q):
                notes = q.notes or []
                filling = None
                for n in notes:
                    if str(n).startswith("filling_for="):
                        filling = str(n).split("=", 1)[1].split(",")[0]
                        break
                if q.venue.startswith("coingecko:") and not filling:
                    filling = q.venue.split(":", 1)[1]
                is_total = q.venue == "coingecko" and any("coingecko_markets" in str(n) or "total_volume" in str(n) for n in notes)
                if is_total and filling is None:
                    if usd > cg_total_usd:
                        cg_total_usd = usd
                    parts.append(
                        {
                            "venue": "coingecko",
                            "symbol": q.venue_symbol,
                            "market_type": "aggregate",
                            "volume_24h_usd": format(usd, "f"),
                            "source": "coingecko_total",
                        }
                    )
                    continue
                if filling:
                    key_ex = (filling, q.market_type.value)
                    if key_ex in cg_ex_seen:
                        continue
                    cg_ex_seen.add(key_ex)
                    cg_ex_usd += usd
                    parts.append(
                        {
                            "venue": f"coingecko:{filling}",
                            "symbol": q.venue_symbol,
                            "market_type": q.market_type.value,
                            "volume_24h_usd": format(usd, "f"),
                            "source": "coingecko_exchange",
                            "filling_for": filling,
                        }
                    )
                    # Mark the failed venue's mapped rows as covered for the note.
                    for mv, ms, mt in list(mapped_keys):
                        if mv == filling and mt == q.market_type.value:
                            seen.add((mv, ms, mt))
                    continue
                # Unclassified CG volume: keep as total if larger
                if usd > cg_total_usd:
                    cg_total_usd = usd
                continue

            key = (q.venue, q.venue_symbol, q.market_type.value)
            parts.append(
                {
                    "venue": q.venue,
                    "symbol": q.venue_symbol,
                    "market_type": q.market_type.value,
                    "volume_24h_usd": format(usd, "f"),
                    "source": "venue",
                }
            )
            venue_usd += usd
            seen.add(key)
        missing = sorted({f"{v}/{s}/{t}" for (v, s, t) in mapped_keys - seen})
        combined = venue_usd + cg_ex_usd
        admission = combined
        source = "venues_only"
        if cg_ex_usd > 0:
            source = "venues_plus_coingecko_exchange"
        # Last resort: some mapped books still missing, exchange tickers did
        # not fill enough, but CoinGecko global 24h volume clears the floor.
        # Do NOT add total_volume on top of venue_usd (it already includes them).
        if missing and cg_total_usd > 0:
            source = source + "; coingecko_total_available"
        note = (
            f"coverage={len(seen)}/{len(mapped_keys)}; "
            f"venue_usd={format(venue_usd, 'f')}; "
            f"coingecko_exchange_usd={format(cg_ex_usd, 'f')}; "
            f"coingecko_total_usd={format(cg_total_usd, 'f')}; "
            f"admission_usd={format(admission, 'f')}; "
            f"admission_source={source}; "
            "spot_and_perp_both_counted; not_unique_flow"
        )
        if missing:
            note += f"; missing={','.join(missing[:8])}" + ("..." if len(missing) > 8 else "")
        out[cid] = VolumeBreakdown(
            canonical_id=cid,
            total_usd=admission,
            venue_usd=venue_usd,
            coingecko_exchange_usd=cg_ex_usd,
            coingecko_total_usd=cg_total_usd,
            admission_source=source,
            parts=parts,
            missing_venues=missing,
            mapped_venues=len(mapped_keys),
            venues_with_volume=len(seen),
            note=note,
        )
    return out


@dataclass
class FilterDecision:
    canonical_id: str
    previous_status: str
    new_status: str
    total_usd: Decimal
    reason: str


def _series_for_mapping(rec, series_list):
    mt = rec.market_type.value if hasattr(rec.market_type, "value") else str(rec.market_type)
    for s in series_list:
        if (getattr(s, "venue", "") or "").lower() != (rec.venue or "").lower():
            continue
        if getattr(s, "market_type", "") != mt:
            continue
        sym = getattr(s, "symbol", None)
        if sym == rec.venue_symbol:
            return s
        if rec.venue_instrument_id and sym == rec.venue_instrument_id:
            return s
    return None


def apply_volume_filter(
    table: TokenTable,
    breakdowns: dict[str, VolumeBreakdown],
    *,
    floor_usd: Decimal,
    now: datetime | None = None,
    meme_ids: set[str] | None = None,
    meme_tickers: set[str] | None = None,
    history: dict | None = None,
    window_days: int = 30,
    venue_series: dict | None = None,
    today=None,
) -> list[FilterDecision]:
    """Write volume + status back onto the in-memory table (caller saves).

    When `venue_series` is provided, admission is per trading pair using
    that pair's 30-day average daily USD volume. Token-level
    `history` / 24h `breakdowns` are diagnostic only and never admit a
    pair (including CoinGecko coin-level totals).
    """
    from .history import pair_average_usd

    now = now or datetime.now(timezone.utc)
    if today is None:
        today = now.astimezone(timezone.utc).date() if now.tzinfo else now.date()
    meme_ids = {x.lower() for x in (meme_ids or set())}
    meme_tickers = {x.upper() for x in (meme_tickers or set())}
    decisions: list[FilterDecision] = []
    floor = Decimal(floor_usd)
    series_by_cid = venue_series or {}

    by_cid: dict[str, list[tuple[str, object]]] = {}
    for key, rec in list(table.mappings.items()):
        by_cid.setdefault(rec.canonical_id, []).append((key, rec))

    drop_keys: list[str] = []

    for cid, tok in table.canonical.items():
        bd = breakdowns.get(cid) if breakdowns else None
        hb = (history or {}).get(cid) if history else None
        series_list = series_by_cid.get(cid) or []

        admitted: list[tuple[object, Decimal, int, str]] = []
        dropped: list[tuple[object, Decimal, int, str]] = []

        if venue_series is not None:
            for key, rec in by_cid.get(cid, []):
                if (rec.venue or "").lower() in ONCHAIN_VENUES:
                    continue
                if rec.status == MappingStatus.DELISTED:
                    continue
                if not is_table_market_type(rec.market_type):
                    drop_keys.append(key)
                    dropped.append((rec, Decimal(0), 0, "dated_future_excluded"))
                    continue
                s = _series_for_mapping(rec, series_list)
                if s is None:
                    drop_keys.append(key)
                    dropped.append((rec, Decimal(0), 0, "no_pair_history"))
                    continue
                avg, n, _missing, src = pair_average_usd(s, window_days, today=today)
                # 大于 floor (strict): a pair at exactly the floor is not admitted.
                if src in {"blocked", "no_history"} or n <= 0 or avg <= floor:
                    drop_keys.append(key)
                    reason = "blocked" if src == "blocked" else (
                        "no_pair_history" if src == "no_history" or n <= 0 else "below_pair_volume_floor"
                    )
                    dropped.append((rec, avg, n, reason))
                    continue
                admitted.append((rec, avg, n, src))

        # Diagnostic token-level fields. Best admitted pair average is the
        # token's volume_30d_avg_usd (not a sum of pairs or venues).
        if admitted:
            best_rec, best_avg, best_days, _src = max(admitted, key=lambda x: x[1])
            tok.volume_30d_avg_usd = best_avg
            tok.volume_30d_days = best_days
            best_label = f"{best_rec.venue}/{best_rec.market_type.value}/{best_rec.venue_symbol}"
        elif dropped:
            # Diagnostic: best pair average even when none cleared the floor.
            best_rec, best_avg, best_days, _src = max(dropped, key=lambda x: x[1])
            tok.volume_30d_avg_usd = best_avg
            tok.volume_30d_days = best_days
            best_label = f"{best_rec.venue}/{best_rec.market_type.value}/{best_rec.venue_symbol}"
        elif hb is not None and venue_series is None:
            # Legacy path for callers that only pass token-level history: do not
            # admit from CoinGecko coin-level averages.
            tok.volume_30d_avg_usd = hb.avg_usd if hb.avg_usd is not None else Decimal(0)
            tok.volume_30d_days = hb.days_used
            best_avg = Decimal(0)
            best_days = hb.days_used
            best_label = ""
        else:
            tok.volume_30d_avg_usd = Decimal(0)
            tok.volume_30d_days = 0
            best_avg = Decimal(0)
            best_days = 0
            best_label = ""

        if hb is not None and hb.volume_24h_usd is not None:
            tok.volume_24h_usd = hb.volume_24h_usd
        elif bd is not None:
            tok.volume_24h_usd = bd.venue_usd if hasattr(bd, "venue_usd") else bd.total_usd
        tok.volume_asof = now

        drop_bits = []
        for rec, avg, n, reason in dropped[:12]:
            drop_bits.append(
                f"{rec.venue}/{rec.market_type.value}/{rec.venue_symbol}:{reason}:avg={avg}:days={n}"
            )
        if venue_series is not None:
            tok.volume_note = (
                f"pair_admission; admitted={len(admitted)}/"
                f"{len(admitted) + len(dropped)}; floor={floor}; "
                f"window_days={window_days}; best_pair={best_label or '-'}"
                f"{'; dropped=' + ','.join(drop_bits) if drop_bits else ''}"
            )
        elif hb is not None:
            tok.volume_note = (hb.note or "") + "; admission=per_pair_requires_venue_series"
        else:
            tok.volume_note = (bd.note if bd else "no_volume_quotes") + "; admission=per_pair_requires_venue_series"

        tok.updated_at = now
        is_meme = tok.is_meme or _is_meme(tok, meme_ids, meme_tickers)
        if is_meme and not tok.is_meme:
            tok.is_meme = True
        prev = tok.status
        qualifies = bool(admitted)
        if is_meme:
            if tok.status == TokenStatus.ACTIVE:
                tok.status = TokenStatus.INACTIVE
                reason = "meme_denylist"
            else:
                reason = "meme_denylist_kept"
        elif qualifies:
            tok.status = TokenStatus.ACTIVE
            reason = "above_pair_volume_floor" if prev != TokenStatus.ACTIVE else "still_above_floor"
        else:
            if prev == TokenStatus.ACTIVE:
                tok.status = TokenStatus.BELOW_VOLUME_FLOOR
                reason = "no_qualifying_pair" if venue_series is not None else "fell_below_volume_floor"
            elif prev == TokenStatus.BELOW_VOLUME_FLOOR:
                reason = "still_below_floor"
            else:
                reason = "below_floor_not_admitted"
        decisions.append(
            FilterDecision(
                canonical_id=cid,
                previous_status=prev.value,
                new_status=tok.status.value,
                total_usd=best_avg,
                reason=reason,
            )
        )

    for key in drop_keys:
        table.mappings.pop(key, None)
    return decisions


def _is_meme(tok: CanonicalInstrument, meme_ids: set[str], meme_tickers: set[str]) -> bool:
    if tok.coingecko_id and tok.coingecko_id.lower() in meme_ids:
        return True
    names = {tok.canonical_id.split(":")[-1].upper(), *(a.upper() for a in tok.aliases)}
    return bool(names & meme_tickers)


def load_meme_denylist(data: dict | None) -> tuple[set[str], set[str]]:
    if not data:
        return set(), set()
    ids = {str(x).lower() for x in (data.get("coingecko_ids") or [])}
    tickers = {str(x).upper() for x in (data.get("tickers") or [])}
    return ids, tickers
