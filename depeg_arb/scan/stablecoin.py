"""Dedicated stablecoin depeg monitor (CEX spot + on-chain USDT/USDC pools).

Independent of the local token table. The general scan, when it loads
that table, drops this same configured ticker list from its in-memory
view so they do not generate general-scan DEPEG alerts. Rows stay in the
token table; this monitor still watches them. The scan reuses
already-fetched CEX all-market spot tickers (no second ticker request).
Standalone runs may fetch those tickers themselves.

Findings are returned to the scan and merged into the same final depeg
alert. The 5%-from-$1 check is never sent as a separate alert.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from ..adapters.factory import build_adapters
from ..adapters.onchain import quote_from_dex_pair
from ..adapters.spot_tickers import collect_all_spot_quotes, remember_spot_universe
from ..config import AppConfig, CEX_VENUES, ONCHAIN_VENUES
from ..mapping.history import HistoryFetcher, average_available, complete_window, pair_average_usd
from ..mapping.onchain_subset import (
    DEFAULT_ONCHAIN_FLOOR_USD,
    DEFAULT_ONCHAIN_WINDOW_DAYS,
    OnchainVolumeClient,
    onchain_venue_symbol,
    other_side_quote,
    venue_supported_chains,
)
from ..models import (
    AlertClass,
    DepegFinding,
    MarketType,
    NormalizedQuote,
    PriceKind,
    PriceQuote,
    ScanReport,
    utcnow,
)
from ..normalize import normalize_quotes
from .alerts import compare_group, format_scan_report
from ..mapping.table import TokenTable
from .stable_identities import (
    DEFAULT_STABLE_ASSETS,
    DEFAULT_STABLECOIN_TICKERS,
    StableAsset,
    assets_by_ticker,
    match_stable_listing,
    merge_asset_overrides,
    stable_identity_ok,
)

PEG_REASON = "deviation_from_one_dollar"
RELATIVE_REASON = "tradable_vs_median_of_other_venues"
ONE_USD = Decimal("1")
BPS = Decimal("10000")


def _cfg_section(cfg: AppConfig):
    return getattr(cfg, "stablecoin_monitor", None)


def stablecoin_enabled(cfg: AppConfig) -> bool:
    section = _cfg_section(cfg)
    if section is None:
        return True
    return bool(getattr(section, "enabled", True))


def monitor_tickers(cfg: AppConfig) -> list[str]:
    section = _cfg_section(cfg)
    raw = getattr(section, "tickers", None) if section is not None else None
    tickers = [str(x).strip().upper() for x in (raw or DEFAULT_STABLECOIN_TICKERS) if str(x).strip()]
    return tickers or list(DEFAULT_STABLECOIN_TICKERS)


def monitor_cex_venues(cfg: AppConfig) -> list[str]:
    section = _cfg_section(cfg)
    raw = getattr(section, "cex_venues", None) if section is not None else None
    venues = [str(x).strip().lower() for x in (raw or CEX_VENUES) if str(x).strip()]
    return [v for v in venues if v in CEX_VENUES] or list(CEX_VENUES)


def monitor_quotes(cfg: AppConfig) -> set[str]:
    section = _cfg_section(cfg)
    raw = getattr(section, "quotes", None) if section is not None else None
    quotes = [str(x).strip().upper() for x in (raw or ["USDT", "USDC", "USD"]) if str(x).strip()]
    return set(quotes) or {"USDT", "USDC", "USD"}


def monitor_volume_floor(cfg: AppConfig) -> Decimal:
    section = _cfg_section(cfg)
    if section is not None and getattr(section, "average_daily_volume_usd", None) is not None:
        return Decimal(str(section.average_daily_volume_usd))
    return Decimal(str(getattr(cfg, "onchain_volume_floor_usd", None) or DEFAULT_ONCHAIN_FLOOR_USD))


def monitor_window_days(cfg: AppConfig) -> int:
    section = _cfg_section(cfg)
    if section is not None and getattr(section, "window_days", None):
        return int(section.window_days)
    return int(getattr(cfg, "onchain_volume_window_days", None) or DEFAULT_ONCHAIN_WINDOW_DAYS)


def peg_threshold_bps(cfg: AppConfig) -> Decimal:
    section = _cfg_section(cfg)
    value = getattr(section, "peg_threshold_bps", None) if section is not None else None
    return Decimal(str(value if value is not None else 500))


def relative_threshold_bps(cfg: AppConfig) -> Decimal:
    section = _cfg_section(cfg)
    value = getattr(section, "relative_threshold_bps", None) if section is not None else None
    if value is not None:
        return Decimal(str(value))
    return Decimal(str(cfg.default_threshold_bps))


def monitor_onchain_venues(cfg: AppConfig) -> list[str]:
    section = _cfg_section(cfg)
    raw = getattr(section, "onchain_venues", None) if section is not None else None
    venues = [str(x).strip().lower() for x in (raw or ONCHAIN_VENUES) if str(x).strip()]
    return [v for v in venues if v in ONCHAIN_VENUES] or list(ONCHAIN_VENUES)


def monitor_onchain_chains(cfg: AppConfig) -> list[str]:
    section = _cfg_section(cfg)
    raw = getattr(section, "onchain_chains", None) if section is not None else None
    if raw:
        return [str(x).strip().lower() for x in raw if str(x).strip().lower() in {"ethereum", "solana", "bsc"}]
    return list(getattr(cfg, "onchain_allowed_chains", None) or ["ethereum", "solana", "bsc"])


def monitor_onchain_quotes(cfg: AppConfig) -> set[str]:
    section = _cfg_section(cfg)
    raw = getattr(section, "onchain_quotes", None) if section is not None else None
    if raw:
        return {str(x).strip().upper() for x in raw if str(x).strip()}
    quotes = getattr(cfg, "onchain_allowed_quotes", None) or ["USDT", "USDC"]
    return {str(x).strip().upper() for x in quotes}


def load_monitor_assets(cfg: AppConfig) -> list[StableAsset]:
    section = _cfg_section(cfg)
    overrides = getattr(section, "assets", None) if section is not None else None
    assets = merge_asset_overrides(DEFAULT_STABLE_ASSETS, overrides)
    wanted = set(monitor_tickers(cfg))
    return [a for a in assets if a.ticker.upper() in wanted]



def _norm_cg(value: str | None) -> str:
    return (value or "").strip().lower().replace("_", "-")


def _token_symbols(tok: Any) -> set[str]:
    out: set[str] = set()
    for raw in list(getattr(tok, "aliases", None) or []):
        if str(raw).strip():
            out.add(str(raw).strip().upper())
    equity = getattr(tok, "equity_ticker", None)
    if equity and str(equity).strip():
        out.add(str(equity).strip().upper())
    cid = str(getattr(tok, "canonical_id", "") or "").strip()
    if ":" in cid:
        suffix = cid.split(":")[-1].strip()
        if suffix:
            out.add(suffix.upper())
    return out


def _token_matches_asset(tok: Any, asset: StableAsset) -> bool:
    """True if this token-table row is the official monitored stable."""
    ticker = asset.ticker.upper()
    want_cg = _norm_cg(asset.coingecko_id)
    cg = _norm_cg(getattr(tok, "coingecko_id", None))
    cid = str(getattr(tok, "canonical_id", "") or "").strip()
    cid_l = cid.lower()
    name = getattr(tok, "display_name", None)

    if want_cg and cg and cg == want_cg:
        return True
    if want_cg and cid_l in {f"asset:{want_cg}", want_cg}:
        return stable_identity_ok(asset, name=name, coingecko_id=getattr(tok, "coingecko_id", None) or want_cg)

    from ..models import normalize_address

    for contract in getattr(tok, "contracts", None) or []:
        chain = getattr(contract, "chain", "") or ""
        addr = getattr(contract, "address", None)
        official = asset.contract_on(chain)
        if not official or not addr:
            continue
        if addr == official:
            return True
        try:
            if normalize_address(chain, addr) == official:
                return True
        except Exception:
            pass

    if cid_l in {f"stable:{ticker.lower()}", f"listed:{ticker.lower()}"}:
        return stable_identity_ok(asset, name=name, coingecko_id=getattr(tok, "coingecko_id", None))
    if ticker not in _token_symbols(tok):
        return False
    return stable_identity_ok(asset, name=name, coingecko_id=getattr(tok, "coingecko_id", None))


def is_monitored_stable_token(tok: Any, cfg: AppConfig) -> bool:
    """Whether a token-table row belongs to the stablecoin monitor's ticker list."""
    return any(_token_matches_asset(tok, asset) for asset in load_monitor_assets(cfg))


def canonical_id_is_monitored_stable(canonical_id: str | None, cfg: AppConfig, *, name: str | None = None) -> bool:
    """Identify a monitored stable from a canonical_id when no table row is in hand."""
    cid = (canonical_id or "").strip()
    if not cid:
        return False
    cid_l = cid.lower()
    for asset in load_monitor_assets(cfg):
        ticker = asset.ticker.lower()
        want_cg = _norm_cg(asset.coingecko_id)
        if want_cg and cid_l in {f"asset:{want_cg}", want_cg}:
            return stable_identity_ok(asset, name=name, coingecko_id=want_cg)
        if cid_l in {f"stable:{ticker}", f"listed:{ticker}", f"asset:{ticker}"}:
            return stable_identity_ok(asset, name=name)
    return False


def exclude_monitored_stables_for_general_scan(table: Any, cfg: AppConfig) -> tuple[Any, set[str]]:
    """Return an in-memory scan view of the token table without monitored stables.

    Does not write, deactivate, or mutate the on-disk table or the input table.
    Dropped mappings stay in the source table so update-mappings and the
    dedicated monitor are unaffected. An empty or non-TokenTable object is
    returned unchanged (tests may pass a stub).
    """
    canonical = getattr(table, "canonical", None)
    if not isinstance(canonical, dict) or not canonical:
        return table, set()
    dropped = {
        cid
        for cid, tok in canonical.items()
        if tok is not None and is_monitored_stable_token(tok, cfg)
    }
    if not dropped or not isinstance(table, TokenTable):
        return table, dropped
    return (
        TokenTable(
            canonical={cid: tok for cid, tok in table.canonical.items() if cid not in dropped},
            mappings={k: rec for k, rec in table.mappings.items() if rec.canonical_id not in dropped},
            tokens_path=table.tokens_path,
            mappings_path=table.mappings_path,
            contracts_path=table.contracts_path,
        ),
        dropped,
    )


def drop_monitored_stable_quotes(
    quotes: Iterable[PriceQuote],
    cfg: AppConfig,
    *,
    table: Any = None,
    dropped_ids: set[str] | None = None,
) -> list[PriceQuote]:
    """Remove general-scan quotes that belong to the monitored stable list."""
    dropped = set(dropped_ids or ())
    canonical = getattr(table, "canonical", None) or {}
    if isinstance(canonical, dict):
        for cid, tok in canonical.items():
            if cid in dropped:
                continue
            if tok is not None and is_monitored_stable_token(tok, cfg):
                dropped.add(cid)
    out: list[PriceQuote] = []
    for quote in quotes:
        cid = (getattr(quote, "canonical_id", None) or "").strip()
        if cid and cid in dropped:
            continue
        tok = canonical.get(cid) if cid and isinstance(canonical, dict) else None
        name = getattr(tok, "display_name", None) if tok is not None else None
        if cid and (cid in dropped or (tok is not None and is_monitored_stable_token(tok, cfg)) or canonical_id_is_monitored_stable(cid, cfg, name=name)):
            continue
        out.append(quote)
    return out


@dataclass
class StablecoinMonitorResult:
    findings: list[DepegFinding] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    quotes: list[PriceQuote] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    fetched_cex_tickers: bool = False

    @property
    def quotes_used(self) -> int:
        return len(self.quotes)


def is_allowed_cex_quote(quote: str | None, allowed: set[str]) -> bool:
    q = (quote or "").strip().upper().replace("₮", "T")
    q = "".join(ch for ch in q if ch.isalnum())
    return q in {a.upper() for a in allowed}


def filter_cex_stable_quotes(
    quotes: Iterable[PriceQuote],
    assets: list[StableAsset],
    *,
    allowed_venues: set[str],
    allowed_quotes: set[str],
) -> list[PriceQuote]:
    """Keep CEX spot USDT/USDC/USD listings of the configured stables only."""
    by_ticker = assets_by_ticker(assets)
    out: list[PriceQuote] = []
    for quote in quotes:
        if quote.market_type != MarketType.SPOT:
            continue
        if (quote.venue or "").lower() not in allowed_venues:
            continue
        asset = by_ticker.get((quote.base_native or "").strip().upper())
        if asset is None:
            continue
        name = None
        if quote.notes:
            for note in quote.notes:
                if str(note).startswith("name="):
                    name = str(note)[5:]
                    break
        raw = quote.raw or {}
        if match_stable_listing(
            asset,
            base=quote.base_native,
            quote=quote.quote_native,
            allowed_quotes=allowed_quotes,
            name=name or raw.get("name") or raw.get("display_name"),
            coingecko_id=raw.get("coingecko_id") or quote.canonical_id,
            contract=quote.contract,
            chain=quote.chain,
        ):
            tagged = replace(quote, canonical_id=asset.canonical_id)
            out.append(tagged)
    return out


def _passes_floor(avg: Decimal, floor: Decimal) -> bool:
    return avg > floor


def _onchain_monitor_symbol(
    ticker: str,
    quote_sym: str,
    chain: str,
    pair: str,
    *,
    disambiguate: bool,
) -> str:
    """BASE/USDT@chain, plus the pair address when several same-quote pools exist."""
    symbol = onchain_venue_symbol(ticker, quote_sym, chain)
    if disambiguate and pair:
        return f"{symbol}:{pair}"
    return symbol


def _history_record(quote: PriceQuote):
    return SimpleNamespace(
        venue=quote.venue,
        market_type=MarketType.SPOT,
        venue_symbol=quote.venue_symbol,
        venue_instrument_id=(quote.raw or {}).get("symbol")
        or (quote.raw or {}).get("currency_pair")
        or (quote.raw or {}).get("instId")
        or quote.venue_symbol,
        base_native=quote.base_native,
        quote=quote.quote_native,
        quote_native=quote.quote_native,
    )


def apply_cex_volume_gate(
    quotes: list[PriceQuote],
    cfg: AppConfig,
    *,
    fetcher: HistoryFetcher | None = None,
    volume_fn: Callable[[PriceQuote], tuple[Decimal, int, list, str]] | None = None,
    today=None,
) -> tuple[list[PriceQuote], list[dict[str, Any]], list[dict[str, Any]]]:
    """Drop CEX pairs whose 10d mean daily USD volume is not strictly above the floor."""
    window = monitor_window_days(cfg)
    floor = monitor_volume_floor(cfg)
    kept: list[PriceQuote] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if volume_fn is None:
        hist = fetcher or HistoryFetcher(cfg)

        def volume_fn(quote: PriceQuote):
            series = hist.fetch_series(_history_record(quote), limit=int(window) + 1)
            avg, n, missing, source = pair_average_usd(series, window, today=today)
            if getattr(series, "error", None) and source in {"blocked", "no_history"}:
                errors.append(
                    {
                        "venue": quote.venue,
                        "symbol": quote.venue_symbol,
                        "error": series.error,
                        "status": series.error_status,
                    }
                )
            return avg, n, missing, source

    for quote in quotes:
        avg, n, missing, source = volume_fn(quote)
        if n <= 0 or source in {"blocked", "no_history"} or not _passes_floor(avg, floor):
            skipped.append(
                {
                    "venue": quote.venue,
                    "symbol": quote.venue_symbol,
                    "market_type": quote.market_type.value,
                    "canonical_id": quote.canonical_id,
                    "reason": "below_10d_volume_floor" if n > 0 and source not in {"blocked", "no_history"} else source,
                    "avg_usd": format(avg, "f"),
                    "days_used": n,
                    "missing_days": [d.isoformat() for d in missing],
                }
            )
            continue
        kept.append(quote)
    return kept, skipped, errors


def fetch_cex_spot_tickers(
    cfg: AppConfig,
    *,
    adapters: list[Any] | None = None,
) -> tuple[list[PriceQuote], list[dict[str, Any]]]:
    """Standalone path only: list + fetch official all-market CEX spot tickers."""
    venues = set(monitor_cex_venues(cfg))
    if adapters is None:
        adapters = [a for a in build_adapters(cfg) if getattr(a, "name", "") in venues]
    quotes: list[PriceQuote] = []
    errors: list[dict[str, Any]] = []
    for adapter in adapters:
        name = getattr(adapter, "name", "")
        if name not in venues:
            continue
        try:
            universe = adapter.list_instruments()
            remember_spot_universe(adapter, universe)
            spots = [i for i in universe if i.market_type == MarketType.SPOT]
            adapter.fetch_quotes(spots)
            quotes.extend(collect_all_spot_quotes(adapter))
            for err in getattr(adapter, "last_errors", []) or []:
                market = str(err.get("market") or "")
                if market in {"swap", "usd-m", "future", "futures"}:
                    continue
                errors.append({"venue": name, "error": err.get("error"), "status": err.get("status")})
        except Exception as exc:
            errors.append({"venue": name, "error": str(exc), "status": getattr(exc, "status", None)})
    return quotes, errors


def fetch_onchain_stable_quotes(
    cfg: AppConfig,
    assets: list[StableAsset],
    *,
    client: OnchainVolumeClient | None = None,
    find_pools: Callable | None = None,
    daily_volumes: Callable | None = None,
    today=None,
) -> tuple[list[PriceQuote], list[dict[str, Any]], list[dict[str, Any]]]:
    """Find every USDT/USDC pool on ETH/SOL/BSC venues and record those above the floor."""
    window = monitor_window_days(cfg)
    floor = monitor_volume_floor(cfg)
    chains = tuple(monitor_onchain_chains(cfg))
    venues = monitor_onchain_venues(cfg)
    onchain_quotes = monitor_onchain_quotes(cfg)
    volume_client = client or OnchainVolumeClient(cfg)
    find_pools = find_pools or (lambda **kw: volume_client.find_all_quote_pools(**kw))
    daily_volumes = daily_volumes or (lambda **kw: volume_client.pool_daily_volumes(**kw))
    out: list[PriceQuote] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = list(getattr(volume_client, "last_errors", []) or [])

    for asset in assets:
        for venue in venues:
            supported = venue_supported_chains(venue, chains)
            if not supported:
                continue
            for chain in supported:
                address = asset.contract_on(chain)
                if not address:
                    continue
                try:
                    pools = find_pools(chain=chain, address=address, venue=venue) or []
                except Exception as exc:
                    errors.append({"venue": venue, "chain": chain, "error": type(exc).__name__, "status": getattr(exc, "status", None)})
                    continue
                if not pools:
                    continue
                eligible: list[tuple[dict[str, Any], str]] = []
                quote_counts: dict[str, int] = {}
                for pool in pools:
                    quote_sym = str(pool.get("_quote") or other_side_quote(pool, address, chain) or "")
                    if quote_sym.upper() not in onchain_quotes:
                        continue
                    eligible.append((pool, quote_sym))
                    key = quote_sym.upper()
                    quote_counts[key] = quote_counts.get(key, 0) + 1
                for pool, quote_sym in eligible:
                    pair = str(pool.get("pairAddress") or "")
                    symbol = _onchain_monitor_symbol(
                        asset.ticker,
                        quote_sym,
                        chain,
                        pair,
                        disambiguate=quote_counts.get(quote_sym.upper(), 0) > 1,
                    )
                    days = daily_volumes(chain=chain, pool_address=pair, window_days=window) if pair else {}
                    avg, n, missing = average_available(days, complete_window(window, today=today))
                    if n <= 0 or not _passes_floor(avg, floor):
                        skipped.append(
                            {
                                "venue": venue,
                                "symbol": symbol,
                                "market_type": MarketType.SPOT.value,
                                "canonical_id": asset.canonical_id,
                                "reason": "below_10d_volume_floor" if n > 0 else "no_history",
                                "avg_usd": format(avg, "f"),
                                "days_used": n,
                                "chain": chain,
                                "pair_address": pair or None,
                                "dex_id": str(pool.get("dexId") or venue) or None,
                            }
                        )
                        continue
                    inst = SimpleNamespace(
                        venue_symbol=symbol,
                        base_native=asset.ticker,
                        quote_native=quote_sym,
                        chain=chain,
                        contract=address,
                        pair_address=pair,
                        dex_id=str(pool.get("dexId") or venue),
                    )
                    price_quote = quote_from_dex_pair(
                        pool,
                        venue=venue,
                        inst=inst,
                        notes=["source=dexscreener", "stablecoin_monitor", f"onchain_10d_avg_usd={format(avg, 'f')}"],
                        endpoint_used=str(pool.get("_endpoint") or ""),
                    )
                    price_quote.canonical_id = asset.canonical_id
                    price_quote.quote_native = quote_sym
                    price_quote.base_native = asset.ticker
                    out.append(price_quote)
    return out, skipped, errors


def _as_normalized(quotes: list[PriceQuote], cfg: AppConfig, now: datetime) -> tuple[list[NormalizedQuote], list[dict[str, Any]]]:
    # Treat USDT/USDC/USD as $1 for this module even if the general stable_quotes differ.
    mon_cfg = replace(cfg, stable_quotes=sorted(monitor_quotes(cfg) | {"USDT", "USDC", "USD"}))
    # Volume already gated; do not drop CEX spots for missing liquidity_usd.
    mon_cfg = replace(mon_cfg, min_liquidity_usd=0, min_quote_volume_24h_usd=0)
    return normalize_quotes(quotes, mon_cfg, now)


def peg_findings(
    members: list[NormalizedQuote],
    *,
    canonical_id: str,
    threshold_bps: Decimal,
) -> list[DepegFinding]:
    """Flag any USD price strictly below 0.95 or strictly above 1.05 (default 5%)."""
    findings: list[DepegFinding] = []
    if threshold_bps <= 0:
        return findings
    low = ONE_USD * (ONE_USD - threshold_bps / BPS)
    high = ONE_USD * (ONE_USD + threshold_bps / BPS)
    peers = list(members)
    for outlier in members:
        price = outlier.price_usd
        if price is None:
            continue
        if not (price < low or price > high):
            continue
        ratio = abs(price - ONE_USD) / ONE_USD
        findings.append(
            DepegFinding(
                alert_class=AlertClass.PEG,
                canonical_id=canonical_id,
                outlier=outlier,
                reference_usd=ONE_USD,
                reference_label="1 美元",
                peers=[p for p in peers if p is not outlier],
                deviation_ratio=ratio,
                deviation_bps=ratio * BPS,
                threshold_bps=threshold_bps,
                reason=PEG_REASON,
            )
        )
    return findings


def compare_stable_group(
    canonical_id: str,
    members: list[NormalizedQuote],
    cfg: AppConfig,
) -> tuple[list[DepegFinding], dict]:
    """5%-from-$1, then the existing leave-one-out 10% comparison on the same set."""
    findings: list[DepegFinding] = []
    findings.extend(peg_findings(members, canonical_id=canonical_id, threshold_bps=peg_threshold_bps(cfg)))
    rel_cfg = replace(cfg, default_threshold_bps=float(relative_threshold_bps(cfg)), thresholds_bps={})
    rel, summary = compare_group(canonical_id, members, rel_cfg, family=False)
    findings.extend(rel)
    summary["n_peg"] = sum(1 for f in findings if f.alert_class == AlertClass.PEG)
    summary["peg_threshold_bps"] = format(peg_threshold_bps(cfg), "f")
    return findings, summary


def merge_stablecoin_report(report: ScanReport, stable: StablecoinMonitorResult) -> ScanReport:
    """Fold stable findings into the scan report for one unified alert output."""
    findings = list(report.findings) + list(stable.findings)
    findings.sort(key=lambda f: f.deviation_bps, reverse=True)
    skipped = list(report.skipped) + list(stable.skipped)
    errors = list(report.fetch_errors) + list(stable.errors)
    groups = list(report.groups) + list(stable.groups)
    return replace(
        report,
        findings=findings,
        skipped=skipped,
        fetch_errors=errors,
        groups=groups,
        quotes_in=report.quotes_in + len(stable.quotes),
        quotes_used=report.quotes_used + stable.quotes_used,
    )


def format_unified_alert(report: ScanReport, *, also_basis: bool = True) -> str:
    """Single alert text for general + stable findings. Never a second send."""
    return format_scan_report(report, also_basis=also_basis)


def run_stablecoin_monitor(
    cfg: AppConfig,
    *,
    cex_spot_quotes: list[PriceQuote] | None = None,
    fetch_cex_tickers: bool | None = None,
    adapters: list[Any] | None = None,
    history_fetcher: HistoryFetcher | None = None,
    volume_fn: Callable[[PriceQuote], tuple[Decimal, int, list, str]] | None = None,
    onchain_client: OnchainVolumeClient | None = None,
    find_pools: Callable | None = None,
    daily_volumes: Callable | None = None,
    now: datetime | None = None,
    today=None,
) -> StablecoinMonitorResult:
    """Collect CEX+on-chain stable prices, flag 5%-from-$1 and 10% relative depegs.

    When ``cex_spot_quotes`` is provided (including an empty list) and
    ``fetch_cex_tickers`` is not True, this does not issue a CEX all-market
    ticker request. That is the scan path. Standalone callers may omit
    ``cex_spot_quotes`` to fetch tickers themselves.
    """
    result = StablecoinMonitorResult()
    if not stablecoin_enabled(cfg):
        return result
    assets = load_monitor_assets(cfg)
    tz = ZoneInfo(cfg.timezone)
    scanned_at = (now or datetime.now(tz)).astimezone(tz)

    if fetch_cex_tickers is None:
        fetch_cex_tickers = cex_spot_quotes is None
    if fetch_cex_tickers:
        raw_tickers, ticker_errors = fetch_cex_spot_tickers(cfg, adapters=adapters)
        result.fetched_cex_tickers = True
        result.errors.extend(ticker_errors)
    else:
        raw_tickers = list(cex_spot_quotes or [])
        result.fetched_cex_tickers = False

    cex_filtered = filter_cex_stable_quotes(
        raw_tickers,
        assets,
        allowed_venues=set(monitor_cex_venues(cfg)),
        allowed_quotes=monitor_quotes(cfg),
    )
    cex_kept, cex_skipped, cex_vol_errors = apply_cex_volume_gate(
        cex_filtered,
        cfg,
        fetcher=history_fetcher,
        volume_fn=volume_fn,
        today=today,
    )
    result.skipped.extend(cex_skipped)
    result.errors.extend(cex_vol_errors)

    onchain_quotes, onchain_skipped, onchain_errors = fetch_onchain_stable_quotes(
        cfg,
        assets,
        client=onchain_client,
        find_pools=find_pools,
        daily_volumes=daily_volumes,
        today=today,
    )
    result.skipped.extend(onchain_skipped)
    result.errors.extend(onchain_errors)

    all_quotes = cex_kept + onchain_quotes
    used, skipped = _as_normalized(all_quotes, cfg, scanned_at)
    result.skipped.extend(skipped)
    result.quotes = [n.quote for n in used]

    by_cid: dict[str, list[NormalizedQuote]] = {}
    for nq in used:
        cid = nq.quote.canonical_id
        if not cid:
            continue
        by_cid.setdefault(cid, []).append(nq)

    findings: list[DepegFinding] = []
    groups: list[dict] = []
    for cid, members in sorted(by_cid.items()):
        found, summary = compare_stable_group(cid, members, cfg)
        findings.extend(found)
        groups.append(summary)
    findings.sort(key=lambda f: f.deviation_bps, reverse=True)
    result.findings = findings
    result.groups = groups
    return result
