"""On-chain (Uniswap / Raydium) mappings are a SUBSET of CEX + perp DEX admissions.

Admission order:
1. Canonical tokens are admitted only from CEX and perp DEX 30-day average
   daily USD volume > floor (binance, gate, bitget, bybit, kraken, okx,
   hyperliquid, aster, lighter). Uniswap/Raydium listings never create a
   new canonical row and never admit a meme or a token that is not already
   active on those venues.
2. For admitted tokens only, look up a high-confidence contract / mint
   already on the token (or CoinGecko platform index) on Uniswap (EVM)
   and/or Raydium (Solana). Measure that venue's own 30-day average daily
   USD volume (selected pool, highest liquidity, dexId filtered).
3. Write an active uniswap/raydium mapping only when that on-chain average
   also meets the same configurable floor. Otherwise the CEX/DEX row stays,
   and the on-chain mapping is omitted or marked inactive.

Metric: arithmetic mean of daily USD volume of the selected pool over the
last `window_days` complete UTC calendar days. Missing days are omitted,
not zeroed. Source: official GeckoTerminal pool OHLCV
(https://www.geckoterminal.com/docs/api) after the pool is identified via
DexScreener (dexId filter). A 24h snapshot is never treated as a 30-day
average. If 30d on-chain history is unavailable, no active mapping is added.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

from ..adapters.common import RestClient, dec
from ..adapters.onchain import (
    RAYDIUM_DEX_IDS,
    UNISWAP_DEX_IDS,
    DexScreenerIndex,
    pick_deepest,
)
from ..config import AppConfig, VenueConfig, DEXSCREENER_OFFICIAL_BASES
from ..http_util import HttpError
from ..logutil import echo, log_event
from ..mapping.history import average_available, complete_window
from ..mapping.table import TokenTable
from ..models import (
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    TokenStatus,
    normalize_address,
    normalize_chain,
    utcnow,
)

CEX_PERP_VENUES = frozenset(
    {"binance", "gate", "bitget", "bybit", "kraken", "okx", "hyperliquid", "aster", "lighter"}
)
ONCHAIN_VENUES = frozenset({"uniswap", "raydium"})

GECKOTERMINAL_OFFICIAL_BASE = "https://api.geckoterminal.com/api/v2"
GECKOTERMINAL_DOCS = "https://www.geckoterminal.com/docs/api"

# Our chain names -> GeckoTerminal network ids (public docs).
CHAIN_TO_GT_NETWORK = {
    "ethereum": "eth",
    "solana": "solana",
    "bsc": "bsc",
    "polygon": "polygon_pos",
    "arbitrum": "arbitrum",
    "optimism": "optimism",
    "base": "base",
    "avalanche": "avax",
}

UNISWAP_CHAINS = ("ethereum", "base", "arbitrum", "optimism", "polygon", "bsc")
RAYDIUM_CHAINS = ("solana",)


@dataclass
class OnchainDecision:
    canonical_id: str
    venue: str
    action: str  # added | kept_active | inactivated | skipped
    reason: str
    avg_usd: Optional[Decimal] = None
    days_used: int = 0
    pool: Optional[str] = None
    chain: Optional[str] = None
    note: str = ""


@dataclass
class OnchainSubsetSummary:
    admitted_cex_perp: int = 0
    uniswap_active: int = 0
    raydium_active: int = 0
    inactivated: int = 0
    skipped_no_contract: int = 0
    skipped_no_pool: int = 0
    skipped_no_history: int = 0
    skipped_below_floor: int = 0
    decisions: list[OnchainDecision] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "admitted_cex_perp": self.admitted_cex_perp,
            "uniswap_active": self.uniswap_active,
            "raydium_active": self.raydium_active,
            "inactivated": self.inactivated,
            "skipped_no_contract": self.skipped_no_contract,
            "skipped_no_pool": self.skipped_no_pool,
            "skipped_no_history": self.skipped_no_history,
            "skipped_below_floor": self.skipped_below_floor,
            "decisions": [
                {
                    "canonical_id": d.canonical_id,
                    "venue": d.venue,
                    "action": d.action,
                    "reason": d.reason,
                    "avg_usd": format(d.avg_usd, "f") if d.avg_usd is not None else None,
                    "days_used": d.days_used,
                    "pool": d.pool,
                    "chain": d.chain,
                    "note": d.note,
                }
                for d in self.decisions
            ],
        }


def is_cex_perp_admitted(table: TokenTable, canonical_id: str) -> bool:
    tok = table.canonical.get(canonical_id)
    if tok is None or tok.is_meme or tok.status != TokenStatus.ACTIVE:
        return False
    for rec in table.mappings.values():
        if rec.canonical_id != canonical_id:
            continue
        if rec.venue not in CEX_PERP_VENUES:
            continue
        if rec.confidence != MappingConfidence.CANONICAL:
            continue
        if rec.status != MappingStatus.ACTIVE:
            continue
        return True
    return False


def parse_gt_ohlcv_daily_volumes(payload: Any, *, today: date | None = None, window_days: int = 30) -> dict[date, Decimal]:
    """GeckoTerminal OHLCV list: [timestamp, open, high, low, close, volume]. Volume is USD when currency=usd."""
    rows = []
    if isinstance(payload, dict):
        data = payload.get("data") or payload
        if isinstance(data, dict):
            attrs = data.get("attributes") or {}
            rows = attrs.get("ohlcv_list") or []
        elif isinstance(data, list):
            rows = data
    elif isinstance(payload, list):
        rows = payload
    out: dict[date, Decimal] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts = float(row[0])
            if ts > 10_000_000_000:
                ts = ts / 1000.0
            day = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
        except (TypeError, ValueError, OSError):
            continue
        vol = dec(row[5])
        if vol is None:
            continue
        out[day] = vol
    today = today or datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=int(window_days))
    return {d: v for d, v in out.items() if cutoff <= d < today}


class OnchainVolumeClient:
    def __init__(self, cfg: AppConfig | None = None, session=None, min_interval: float = 1.2):
        import time

        self._time = time
        self.min_interval = min_interval
        self._last = 0.0
        ds_cfg = (cfg.venues or {}).get("uniswap") if cfg else None
        self.ds = DexScreenerIndex(
            RestClient(ds_cfg or VenueConfig(name="uniswap", enabled=True, base_urls=list(DEXSCREENER_OFFICIAL_BASES)), session=session),
            list((ds_cfg.base_urls if ds_cfg and ds_cfg.base_urls else DEXSCREENER_OFFICIAL_BASES)),
        )
        gt_cfg = VenueConfig(name="geckoterminal", enabled=True, base_urls=[GECKOTERMINAL_OFFICIAL_BASE], timeout_seconds=25)
        if cfg:
            gt_cfg.https_proxy = getattr(cfg, "relay_url", None) and None
            # inherit proxy from any venue if set globally via env (RestClient/env_proxy)
            if cfg.venues:
                any_v = next(iter(cfg.venues.values()), None)
                if any_v and any_v.https_proxy:
                    gt_cfg.https_proxy = any_v.https_proxy
                gt_cfg.relay_url = cfg.relay_url
                gt_cfg.relay_token = cfg.relay_token
                gt_cfg.relay_mode = cfg.relay_mode
        self.gt = RestClient(gt_cfg, session=session)
        self.last_errors: list[dict[str, Any]] = []

    def _pause(self) -> None:
        wait = self.min_interval - (self._time.monotonic() - self._last)
        if wait > 0:
            self._time.sleep(wait)
        self._last = self._time.monotonic()

    def find_pool(self, *, chain: str, address: str, venue: str) -> Optional[dict[str, Any]]:
        dex_ids = UNISWAP_DEX_IDS if venue == "uniswap" else RAYDIUM_DEX_IDS
        try:
            pairs, endpoint = self.ds.tokens(chain, [address])
        except Exception as exc:
            self.last_errors.append({"venue": venue, "chain": chain, "error": type(exc).__name__, "status": getattr(exc, "status", None)})
            return None
        chosen = pick_deepest(pairs, dex_ids)
        if chosen:
            chosen = dict(chosen)
            chosen["_endpoint"] = endpoint
        return chosen

    def pool_daily_volumes(self, *, chain: str, pool_address: str, window_days: int = 30) -> dict[date, Decimal]:
        network = CHAIN_TO_GT_NETWORK.get(normalize_chain(chain))
        if not network or not pool_address:
            return {}
        self._pause()
        path = f"/networks/{network}/pools/{pool_address}/ohlcv/day"
        try:
            res = self.gt.get([GECKOTERMINAL_OFFICIAL_BASE], path, params={"limit": int(window_days) + 1, "currency": "usd"})
        except Exception as exc:
            self.last_errors.append(
                {"market": "gt_ohlcv", "chain": chain, "pool": pool_address, "error": type(exc).__name__, "status": getattr(exc, "status", None)}
            )
            return {}
        return parse_gt_ohlcv_daily_volumes(res.data, window_days=window_days)


def _contracts_for(tok, chains: tuple[str, ...]) -> list[tuple[str, str]]:
    out = []
    seen = set()
    for c in tok.contracts or []:
        chain = normalize_chain(c.chain)
        if chain not in chains:
            continue
        addr = c.address
        if chain != "solana":
            addr = normalize_address(chain, addr)
        key = (chain, addr)
        if not addr or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _inactivate(rec: MappingRecord, reason: str) -> MappingRecord:
    rec.status = MappingStatus.INACTIVE
    rec.evidence = list(rec.evidence or []) + [reason]
    rec.source = rec.source or "onchain_subset"
    rec.updated_at = utcnow()
    return rec


def _upsert_active(
    table: TokenTable,
    *,
    tok,
    venue: str,
    chain: str,
    address: str,
    pool: dict[str, Any],
    evidence: list[str],
) -> MappingRecord:
    base = (tok.aliases[0] if tok.aliases else tok.canonical_id.split(":")[-1]).upper()
    symbol = f"{base}/USD"
    pair = str(pool.get("pairAddress") or "")
    rec = MappingRecord(
        venue=venue,
        venue_symbol=symbol,
        market_type=MarketType.SPOT,
        canonical_id=tok.canonical_id,
        confidence=MappingConfidence.CANONICAL,
        evidence=evidence,
        source="onchain_subset",
        updated_at=utcnow(),
        venue_instrument_id=address,
        quote="USD",
        base_native=base,
        status=MappingStatus.ACTIVE,
        chain=chain,
        contract=address,
        pair_address=pair or None,
        dex_id=str(pool.get("dexId") or venue),
    )
    table.mappings[rec.key()] = rec
    return rec


def apply_onchain_subset(
    table: TokenTable,
    *,
    floor_usd: Decimal,
    window_days: int = 30,
    cfg: AppConfig | None = None,
    client: OnchainVolumeClient | None = None,
    find_pool: Callable | None = None,
    daily_volumes: Callable | None = None,
) -> OnchainSubsetSummary:
    """Mutate `table` in place. Safe to run after a CEX/DEX admission pass."""
    summary = OnchainSubsetSummary()
    floor = Decimal(floor_usd)
    client = client or OnchainVolumeClient(cfg)
    custom_find = find_pool is not None
    daily_volumes = daily_volumes or (lambda **kw: client.pool_daily_volumes(**kw))

    admitted = [cid for cid in table.canonical if is_cex_perp_admitted(table, cid)]
    summary.admitted_cex_perp = len(admitted)
    admitted_set = set(admitted)

    # Batch DexScreener lookups when using the live client (tests inject find_pool).
    if not custom_find:
        wanted_pairs = (
            ("uniswap", UNISWAP_CHAINS),
            ("raydium", RAYDIUM_CHAINS),
        )
        by_chain_venue: dict[tuple[str, str], list[str]] = {}
        for cid in admitted:
            tok = table.canonical[cid]
            for venue, chains in wanted_pairs:
                for chain, addr in _contracts_for(tok, chains):
                    by_chain_venue.setdefault((chain, venue), []).append(addr)
        cache: dict[tuple[str, str, str], dict] = {}
        for (chain, venue), addrs in by_chain_venue.items():
            uniq = list(dict.fromkeys(addrs))
            echo(f"  DexScreener pool lookup {venue} {chain} n={len(uniq)}", flush=True)
            try:
                pairs, endpoint = client.ds.tokens(chain, uniq)
            except Exception as exc:
                client.last_errors.append({"venue": venue, "chain": chain, "error": type(exc).__name__, "status": getattr(exc, "status", None)})
                continue
            dex_ids = UNISWAP_DEX_IDS if venue == "uniswap" else RAYDIUM_DEX_IDS
            buckets: dict[str, list] = {}
            for p in pairs:
                for side in ("baseToken", "quoteToken"):
                    tokaddr = (p.get(side) or {}).get("address")
                    if not tokaddr:
                        continue
                    key = normalize_address(chain, tokaddr) if chain != "solana" else tokaddr
                    buckets.setdefault(key, []).append(p)
            for addr in uniq:
                key = normalize_address(chain, addr) if chain != "solana" else addr
                chosen = pick_deepest(buckets.get(key, []), dex_ids)
                if chosen:
                    chosen = dict(chosen)
                    chosen["_endpoint"] = endpoint
                    cache[(chain, addr, venue)] = chosen
                    cache[(chain, key, venue)] = chosen
        find_pool = lambda chain, address, venue, _c=cache: _c.get((chain, address, venue)) or _c.get((chain, normalize_address(chain, address), venue))

    # First drop or inactivate on-chain rows whose token is not CEX/DEX-admitted.
    for key, rec in list(table.mappings.items()):
        if rec.venue not in ONCHAIN_VENUES:
            continue
        if rec.canonical_id in admitted_set and rec.status == MappingStatus.ACTIVE:
            continue
        if rec.status in {MappingStatus.DELISTED, MappingStatus.INACTIVE}:
            if rec.canonical_id not in admitted_set and rec.status == MappingStatus.ACTIVE:
                table.mappings[key] = _inactivate(rec, "not_admitted_on_cex_perp")
                summary.inactivated += 1
                summary.decisions.append(
                    OnchainDecision(rec.canonical_id, rec.venue, "inactivated", "not_admitted_on_cex_perp")
                )
            continue
        if rec.canonical_id not in admitted_set:
            table.mappings[key] = _inactivate(rec, "not_admitted_on_cex_perp")
            summary.inactivated += 1
            summary.decisions.append(
                OnchainDecision(rec.canonical_id, rec.venue, "inactivated", "not_admitted_on_cex_perp")
            )

    wanted = (
        ("uniswap", UNISWAP_CHAINS),
        ("raydium", RAYDIUM_CHAINS),
    )
    for i, cid in enumerate(admitted, 1):
        if i == 1 or i % 25 == 0 or i == len(admitted):
            echo(f"  onchain lookup {i}/{len(admitted)} {cid}", flush=True)
        tok = table.canonical[cid]
        for venue, chains in wanted:
            contracts = _contracts_for(tok, chains)
            if not contracts:
                summary.skipped_no_contract += 1
                summary.decisions.append(OnchainDecision(cid, venue, "skipped", "no_contract_on_supported_chain"))
                # inactivate any stale active row for this venue
                for key, rec in list(table.mappings.items()):
                    if rec.venue == venue and rec.canonical_id == cid and rec.status == MappingStatus.ACTIVE:
                        table.mappings[key] = _inactivate(rec, "no_contract_on_supported_chain")
                        summary.inactivated += 1
                continue

            chosen = None
            chosen_chain = None
            chosen_addr = None
            for chain, addr in contracts:
                pool = find_pool(chain=chain, address=addr, venue=venue)
                if pool:
                    chosen, chosen_chain, chosen_addr = pool, chain, addr
                    break
            if not chosen:
                summary.skipped_no_pool += 1
                summary.decisions.append(OnchainDecision(cid, venue, "skipped", "no_matching_pool"))
                for key, rec in list(table.mappings.items()):
                    if rec.venue == venue and rec.canonical_id == cid and rec.status == MappingStatus.ACTIVE:
                        table.mappings[key] = _inactivate(rec, "no_matching_pool")
                        summary.inactivated += 1
                continue

            pair = str(chosen.get("pairAddress") or "")
            days = daily_volumes(chain=chosen_chain, pool_address=pair, window_days=window_days) if pair else {}
            avg, n, missing = average_available(days, complete_window(window_days))
            note = (
                f"onchain_30d_avg_usd={format(avg, 'f')}; days_used={n}/{window_days}; "
                f"missing_omitted_not_zeroed; pool={pair}; chain={chosen_chain}; "
                f"source=geckoterminal_pool_ohlcv_day; dex={chosen.get('dexId')}"
            )
            if n <= 0 or not days:
                summary.skipped_no_history += 1
                summary.decisions.append(
                    OnchainDecision(cid, venue, "skipped", "no_30d_onchain_history", pool=pair, chain=chosen_chain, note=note)
                )
                for key, rec in list(table.mappings.items()):
                    if rec.venue == venue and rec.canonical_id == cid and rec.status == MappingStatus.ACTIVE:
                        table.mappings[key] = _inactivate(rec, "no_30d_onchain_history")
                        summary.inactivated += 1
                continue
            if avg < floor:
                summary.skipped_below_floor += 1
                summary.decisions.append(
                    OnchainDecision(cid, venue, "skipped", "below_onchain_volume_floor", avg, n, pair, chosen_chain, note)
                )
                for key, rec in list(table.mappings.items()):
                    if rec.venue == venue and rec.canonical_id == cid and rec.status == MappingStatus.ACTIVE:
                        table.mappings[key] = _inactivate(rec, "below_onchain_volume_floor")
                        summary.inactivated += 1
                continue

            # Remove other active rows for this venue+canonical (e.g. old symbol) then upsert.
            for key, rec in list(table.mappings.items()):
                if rec.venue == venue and rec.canonical_id == cid and rec.key() != MappingRecord(
                    venue=venue, venue_symbol=f"{(tok.aliases[0] if tok.aliases else 'X').upper()}/USD",
                    market_type=MarketType.SPOT, canonical_id=cid, confidence=MappingConfidence.CANONICAL,
                ).key() and rec.status == MappingStatus.ACTIVE:
                    # leave them; upsert uses a stable symbol
                    pass
            rec = _upsert_active(
                table,
                tok=tok,
                venue=venue,
                chain=chosen_chain,
                address=chosen_addr,
                pool=chosen,
                evidence=["cex_perp_admitted", "contract_match", "onchain_30d_avg_above_floor", note],
            )
            summary.decisions.append(
                OnchainDecision(cid, venue, "added", "onchain_30d_avg_above_floor", avg, n, pair, chosen_chain, note)
            )

    summary.uniswap_active = sum(
        1 for r in table.mappings.values() if r.venue == "uniswap" and r.status == MappingStatus.ACTIVE
    )
    summary.raydium_active = sum(
        1 for r in table.mappings.values() if r.venue == "raydium" and r.status == MappingStatus.ACTIVE
    )
    return summary
