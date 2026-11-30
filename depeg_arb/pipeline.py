"""Glue: load table, fetch via strategy, scan, optional mapping/volume update."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .adapters.factory import build_adapters
from .config import AppConfig, load_config
from .mapping.table import TokenTable, load_json_list_or_dict, load_table
from .mapping.updater import (
    apply_and_write,
    apply_review_volume_filter,
    load_ticker_allowlist,
    proposal_summary,
    propose_updates,
)
from .mapping.volume_filter import aggregate_volumes, apply_volume_filter, load_meme_denylist
from .mapping.enrich import enrich_listings, build_ticker_index, attach_venue_listing_prices
from .mapping.ticker_sources import collect_identity_tickers, wanted_cg_exchange_ids
from .mapping.history import (
    HistoryFetcher,
    build_history_breakdowns,
    fetch_all_venue_history,
    fetch_review_candidate_history,
    review_history_for_cache,
)
from .mapping.onchain_subset import apply_onchain_subset
from .mapping.onchain_stocks import apply_onchain_stock_product_lines
from .logutil import echo, log_event, setup_from_config
from .models import is_table_market_type, jsonable
from .scan.alerts import print_report, scan_quotes
from .scan.stablecoin import (
    drop_monitored_stable_quotes,
    exclude_monitored_stables_for_general_scan,
    merge_stablecoin_report,
    run_stablecoin_monitor,
    stablecoin_enabled,
)
from .strategy.fetch_plan import FetchStrategy, FetchResult


def ensure_table_files(cfg: AppConfig) -> None:
    """Copy fixture seeds into data/ on first run (does not overwrite)."""
    import shutil

    root = Path(__file__).resolve().parents[1]
    mapping = {
        cfg.tokens_csv: root / "fixtures" / "tokens.seed.csv",
        cfg.mappings_csv: root / "fixtures" / "mappings.seed.csv",
        cfg.contracts_csv: root / "fixtures" / "contracts.seed.csv",
    }
    for dest, src in mapping.items():
        dest = Path(dest)
        if not dest.exists() and src.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dest)


def load_app(config_path: str | Path) -> tuple[AppConfig, TokenTable]:
    cfg = load_config(config_path)
    setup_from_config(cfg)
    ensure_table_files(cfg)
    table = load_table(cfg.tokens_csv, cfg.mappings_csv, cfg.contracts_csv)
    return cfg, table


def make_strategy(cfg: AppConfig) -> FetchStrategy:
    return FetchStrategy(
        concurrency=cfg.fetch_concurrency,
        universe_ttl_seconds=cfg.universe_ttl_seconds,
        retry_count=cfg.retry_count,
    )


def _log_venue_price_errors(result: FetchResult) -> None:
    """Print official venue fetch failures; never substitute another price source."""
    errors = result.errors()
    if not errors:
        return
    echo(
        "无法从官方接口获取部分场所的价格，不会用 CoinGecko 或其他来源填补；"
        "将仅使用已拿到的可成交报价继续比较（不足两个对照则不预警）。"
    )
    for e in errors:
        venue = e.get("venue") or "?"
        err = (e.get("error") or "unknown error").strip()
        status = e.get("status")
        if len(err) > 240:
            err = err[:240] + "..."
        extra = f" HTTP {status}" if status else ""
        echo(f"  拉价失败 {venue}:{extra} {err}")


def fetch_once(cfg: AppConfig, table: TokenTable, strategy: FetchStrategy | None = None) -> FetchResult:
    adapters = build_adapters(cfg)
    strategy = strategy or make_strategy(cfg)
    result = strategy.fetch(adapters, table)
    _log_venue_price_errors(result)
    return result


def run_scan(cfg: AppConfig, table: TokenTable, strategy: FetchStrategy | None = None):
    # Filter monitored stables out of the in-memory general-scan view only.
    # The on-disk token table is unchanged; fetch still collects CEX all-market
    # spot tickers for the dedicated stablecoin monitor.
    scan_table, dropped_ids = exclude_monitored_stables_for_general_scan(table, cfg)
    result = fetch_once(cfg, scan_table, strategy)
    quotes = drop_monitored_stable_quotes(
        result.quotes, cfg, table=table, dropped_ids=dropped_ids
    )
    family_of = {
        cid: c.family_id
        for cid, c in getattr(scan_table, "canonical", {}).items()
        if getattr(c, "family_id", None)
    }
    report = scan_quotes(quotes, cfg, family_of=family_of, fetch_errors=result.errors())
    # Dedicated stablecoin monitor: reuse the scan's already-fetched all-market
    # CEX spot tickers (no second ticker request). Findings merge into this
    # same report so print_report emits one unified alert, including 5%-only.
    if stablecoin_enabled(cfg):
        stable = run_stablecoin_monitor(
            cfg,
            cex_spot_quotes=list(getattr(result, "all_spot_quotes", None) or []),
            fetch_cex_tickers=False,
        )
        report = merge_stablecoin_report(report, stable)
    return result, report


def save_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(jsonable(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def refresh_fixture_seeds(cfg: AppConfig) -> dict[str, str]:
    """Copy the live CSVs back to fixtures seeds so a fresh checkout does not fall back to 31 rows."""
    import shutil

    root = Path(__file__).resolve().parents[1]
    mapping = {
        Path(cfg.tokens_csv): root / "fixtures" / "tokens.seed.csv",
        Path(cfg.mappings_csv): root / "fixtures" / "mappings.seed.csv",
        Path(cfg.contracts_csv): root / "fixtures" / "contracts.seed.csv",
    }
    written = {}
    for src, dest in mapping.items():
        if src.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dest)
            written[str(dest)] = str(src)
    return written


def _prune_new_failures(table: TokenTable, new_canonical_ids: set[str]) -> list[str]:
    """New tokens enter the table only if they ended ACTIVE (passed the floor, not meme)."""
    from .models import TokenStatus

    dropped = []
    for cid in list(new_canonical_ids):
        tok = table.canonical.get(cid)
        if tok is None:
            continue
        if tok.status == TokenStatus.ACTIVE and not tok.is_meme:
            continue
        dropped.append(cid)
        table.canonical.pop(cid, None)
        for key, rec in list(table.mappings.items()):
            if rec.canonical_id == cid:
                del table.mappings[key]
    return dropped


def _status_counts(table: TokenTable) -> dict[str, int]:
    from .models import TokenStatus

    counts = {"active": 0, "below_volume_floor": 0, "inactive": 0, "review": 0, "meme": 0, "canonical": len(table.canonical)}
    for tok in table.canonical.values():
        if tok.is_meme:
            counts["meme"] += 1
        if tok.status == TokenStatus.ACTIVE:
            counts["active"] += 1
        elif tok.status == TokenStatus.BELOW_VOLUME_FLOOR:
            counts["below_volume_floor"] += 1
        elif tok.status == TokenStatus.INACTIVE:
            counts["inactive"] += 1
        elif tok.status == TokenStatus.REVIEW:
            counts["review"] += 1
    counts["mappings"] = len(table.mappings)
    counts["contracts"] = sum(len(t.contracts) for t in table.canonical.values())
    return counts


def _coingecko_for_update(cfg: AppConfig):
    from .adapters.coingecko import CoinGeckoAdapter, coingecko_base_url
    from .config import VenueConfig, env_proxy

    vcfg = VenueConfig(
        name="coingecko",
        enabled=True,
        base_urls=[coingecko_base_url(cfg.coingecko_base)],
        https_proxy=env_proxy(),
        relay_url=cfg.relay_url,
        relay_token=cfg.relay_token,
        relay_mode=cfg.relay_mode,
        timeout_seconds=25,
    )
    return CoinGeckoAdapter(vcfg, base_url=vcfg.base_urls[0], min_interval=1.3)


def attach_official_venue_listing_prices(
    listings,
    adapters,
    cfg: AppConfig,
    fetch_cache=None,
) -> int:
    """Fetch official venue last/mark and attach as USD for the name+price fallback.

    Only uses each listing venue's official ticker endpoint (already used by
    that venue's adapter). On-chain venues are skipped because they do not
    create new canonicals on this path. Failures are logged and left unpriced;
    CoinGecko / CoinPaprika prices are never substituted. USDT/USDC/USD quotes
    are treated as USD.
    """
    from .mapping.onchain_subset import ONCHAIN_VENUES
    from .retryutil import retry_call, should_retry_error

    by_venue: dict[str, list] = {}
    for inst in listings or []:
        by_venue.setdefault((inst.venue or "").lower(), []).append(inst)

    attached = 0
    if fetch_cache is not None and getattr(fetch_cache, "is_replay", False):
        for name, items in by_venue.items():
            name = (name or "").lower()
            if not name or name in ONCHAIN_VENUES or not items:
                continue
            quotes = fetch_cache.require_quotes(name)
            n = attach_venue_listing_prices(items, quotes or [])
            attached += n
            echo(f"  official venue USD prices {name:12} attached={n} of {len(items)} (from cache)", flush=True)
        return attached

    for adapter in adapters or []:
        name = (getattr(adapter, "name", None) or "").lower()
        if not name or name in ONCHAIN_VENUES:
            continue
        items = by_venue.get(name) or []
        if not items:
            continue

        def _fetch(_adapter=adapter, _items=items):
            return _adapter.fetch_quotes(_items)

        try:
            quotes = retry_call(
                _fetch,
                attempts=max(3, int(getattr(cfg, "retry_count", 8) or 8)),
                initial_sleep=1.5,
                backoff=1.8,
                max_sleep=25.0,
                label=f"fetch_quotes {name}",
                retry_if=lambda exc: should_retry_error(exc, retry_geo=False),
            )
            n = attach_venue_listing_prices(items, quotes or [])
            attached += n
            if fetch_cache is not None and getattr(fetch_cache, "is_record", False):
                fetch_cache.save_quotes(name, quotes or [])
            errors = list(getattr(adapter, "last_errors", None) or [])
            if errors:
                echo(f"  {name} official ticker errors={len(errors)}; will not fill from CoinGecko", flush=True)
            echo(f"  official venue USD prices {name:12} attached={n} of {len(items)}", flush=True)
        except Exception as exc:
            if fetch_cache is not None and getattr(fetch_cache, "is_record", False):
                fetch_cache.save_quotes(name, [], error={"error": type(exc).__name__, "status": getattr(exc, "status", None)})
            echo(
                f"  official venue tickers {name:12} ERR {type(exc).__name__}: {exc}; "
                "will not fill from CoinGecko or CoinPaprika",
                flush=True,
            )
    return attached


def run_update_mappings(
    cfg: AppConfig,
    table: TokenTable,
    *,
    dry_run: bool = True,
    apply_volume: bool = True,
    strategy: FetchStrategy | None = None,
    refresh_seeds: bool = True,
    fetch_cache=None,
    adapters=None,
) -> dict[str, Any]:
    import copy
    from decimal import Decimal

    from .adapters.coingecko import CG_EXCHANGE_IDS
    from .mapping.onchain_subset import ONCHAIN_VENUES
    from .models import ContractId, TokenStatus, utcnow

    replay = fetch_cache is not None and getattr(fetch_cache, "is_replay", False)
    record = fetch_cache is not None and getattr(fetch_cache, "is_record", False)
    if replay:
        adapters = []
    elif adapters is None:
        adapters = build_adapters(cfg)
    strategy = strategy or make_strategy(cfg)
    listings = []
    list_errors = []
    from .retryutil import retry_call, should_retry_error

    if replay:
        venues = fetch_cache.listing_venues()
        if not venues:
            from .mapping.build_cache import MappingCacheMiss
            raise MappingCacheMiss("listings", "(any venue)", fetch_cache.snapshot_dir / "listings", fetch_cache.snapshot_dir)
        seen = set()
        for name in venues:
            items = fetch_cache.require_listings(name)
            listings.extend(items)
            seen.add(name)
            n_spot = sum(1 for i in items if str(getattr(i.market_type, "value", i.market_type)) == "spot")
            n_swap = sum(1 for i in items if str(getattr(i.market_type, "value", i.market_type)) == "swap")
            n_fut = sum(1 for i in items if str(getattr(i.market_type, "value", i.market_type)) in {"future", "futures"})
            echo(
                f"  listed {name:12} {len(items):5} instruments spot={n_spot} swap={n_swap} future={n_fut} (from cache)",
                flush=True,
            )
        for vcfg in cfg.enabled_venues():
            name = (vcfg.name or "").lower()
            if not name or name in seen or name in ONCHAIN_VENUES:
                continue
            fetch_cache.require_listings(name)
    else:
        for adapter in adapters:
            name = getattr(adapter, "name", "?")

            def _list(_adapter=adapter):
                return _adapter.list_instruments()

            try:
                items = retry_call(
                    _list,
                    attempts=max(3, int(getattr(cfg, "retry_count", 8) or 8)),
                    initial_sleep=1.5,
                    backoff=1.8,
                    max_sleep=25.0,
                    label=f"list_instruments {name}",
                    retry_if=lambda exc: should_retry_error(exc, retry_geo=False),
                )
                listings.extend(items)
                if record:
                    fetch_cache.save_listings(name, items)
                n_spot = sum(1 for i in items if str(getattr(i.market_type, "value", i.market_type)) == "spot")
                n_swap = sum(1 for i in items if str(getattr(i.market_type, "value", i.market_type)) == "swap")
                n_fut = sum(1 for i in items if str(getattr(i.market_type, "value", i.market_type)) in {"future", "futures"})
                echo(
                    f"  listed {name:12} {len(items):5} instruments spot={n_spot} swap={n_swap} future={n_fut}",
                    flush=True,
                )
                errors = list(getattr(adapter, "last_errors", None) or [])
                if errors:
                    list_errors.extend({"venue": name, **(e if isinstance(e, dict) else {"error": str(e)})} for e in errors)
                    echo(f"  {name} list_errors={errors}", flush=True)
                if not items and not errors:
                    echo(f"  {name} listed 0 instruments with no exception (empty official list or parse miss)", flush=True)
            except Exception as exc:
                if record:
                    fetch_cache.save_listings(name, [], error={"error": type(exc).__name__, "status": getattr(exc, "status", None)})
                list_errors.append({"venue": name, "error": str(exc), "status": getattr(exc, "status", None)})
                echo(f"  listed {name:12} ERR {type(exc).__name__}: {exc}", flush=True)
    dropped_fut = sum(1 for i in listings if not is_table_market_type(i.market_type))
    if dropped_fut:
        listings = [i for i in listings if is_table_market_type(i.market_type)]
        echo(f"listings dropped_dated_futures={dropped_fut} kept={len(listings)}", flush=True)
    echo(f"listings total={len(listings)}", flush=True)

    enrich_stats = {}
    gecko_errors = []
    markets_meta: dict[str, dict[str, Any]] = {}
    contract_index: dict[str, str] = {}
    tickers_by_ex: dict[str, list] = {}
    gecko = None
    ticker_source_stats: dict[str, Any] = {}
    # CoinGecko is used here only for mapping identity (tickers / coin ids),
    # never to fill missing scan/fetch prices. This runs regardless of the
    # retired coingecko.fallback / coingecko.enabled price-fill flags.
    if replay:
        markets_meta, contract_index, tickers_by_ex, ticker_source_stats, gecko_errors = fetch_cache.require_identity()
        enrich_stats = enrich_listings(
            listings,
            ticker_index=build_ticker_index(tickers_by_ex),
            contract_index=contract_index,
        )
        enrich_stats["ticker_sources"] = ticker_source_stats
        echo(
            f"identity from cache markets={len(markets_meta)} contracts={len(contract_index)} "
            f"exchanges={len(tickers_by_ex)}",
            flush=True,
        )
    else:
        try:
            gecko = _coingecko_for_update(cfg)
            echo("CoinGecko: fetching /coins/markets pages...", flush=True)
            markets_meta = gecko.fetch_markets_pages(pages=8, per_page=250)
            echo(f"CoinGecko markets={len(markets_meta)}", flush=True)
            echo("CoinGecko: fetching /coins/list?include_platform=true ...", flush=True)
            contract_index = gecko.fetch_contract_index()
            echo(f"CoinGecko contract_index={len(contract_index)}", flush=True)
            wanted = wanted_cg_exchange_ids(cfg.enabled_venues())
            known_gecko_ids = set(markets_meta) | set(contract_index.values())
            cmc_adapter = None
            paprika_adapter = None
            from .adapters.coinmarketcap import CoinMarketCapAdapter, CMC_PRO_BASE
            from .adapters.coinpaprika import CoinPaprikaAdapter, COINPAPRIKA_BASE
            from .config import VenueConfig, env_proxy

            if getattr(cfg, "cmc_enabled", True):
                cmc_adapter = CoinMarketCapAdapter(
                    VenueConfig(
                        name="coinmarketcap",
                        enabled=True,
                        base_urls=[getattr(cfg, "cmc_base", None) or CMC_PRO_BASE],
                        https_proxy=env_proxy(),
                        relay_url=cfg.relay_url,
                        relay_token=cfg.relay_token,
                        relay_mode=cfg.relay_mode,
                        timeout_seconds=30,
                    ),
                    attempts=max(8, int(getattr(cfg, "retry_count", 8) or 8)),
                )
            if getattr(cfg, "paprika_enabled", True):
                paprika_adapter = CoinPaprikaAdapter(
                    VenueConfig(
                        name="coinpaprika",
                        enabled=True,
                        base_urls=[getattr(cfg, "paprika_base", None) or COINPAPRIKA_BASE],
                        https_proxy=env_proxy(),
                        relay_url=cfg.relay_url,
                        relay_token=cfg.relay_token,
                        relay_mode=cfg.relay_mode,
                        timeout_seconds=30,
                    ),
                    attempts=max(8, int(getattr(cfg, "retry_count", 8) or 8)),
                )
            tickers_by_ex, ticker_source_stats = collect_identity_tickers(
                wanted,
                gecko=gecko,
                cmc=cmc_adapter,
                paprika=paprika_adapter,
                known_gecko_ids=known_gecko_ids,
                fetch_cache=fetch_cache,
            )
            enrich_stats = enrich_listings(
                listings,
                ticker_index=build_ticker_index(tickers_by_ex),
                contract_index=contract_index,
            )
            enrich_stats["ticker_sources"] = ticker_source_stats
            gecko_errors = [{"exchange": e.get("exchange"), "status": e.get("status"), "market": e.get("market")} for e in (gecko.last_errors or [])]
            if cmc_adapter is not None:
                gecko_errors.extend(
                    {"source": "coinmarketcap", "exchange": e.get("exchange"), "status": e.get("status"), "market": e.get("market"), "error": e.get("error")}
                    for e in (cmc_adapter.last_errors or [])
                )
            if paprika_adapter is not None:
                gecko_errors.extend(
                    {"source": "coinpaprika", "exchange": e.get("exchange"), "status": e.get("status"), "market": e.get("market"), "error": e.get("error")}
                    for e in (paprika_adapter.last_errors or [])
                )
        except Exception as exc:
            list_errors.append({"venue": "coingecko", "error": type(exc).__name__, "status": getattr(exc, "status", None)})
        if record:
            fetch_cache.save_identity(
                markets_meta=markets_meta,
                contract_index=contract_index,
                tickers_by_ex=tickers_by_ex,
                ticker_source_stats=ticker_source_stats,
                gecko_errors=gecko_errors,
            )


    contracts_by_gecko: dict[str, list] = {}
    for key, gid in contract_index.items():
        if ":" not in key:
            continue
        chain, addr = key.split(":", 1)
        contracts_by_gecko.setdefault(gid, []).append(ContractId(chain=chain, address=addr))

    allow = load_ticker_allowlist(cfg.ticker_allowlist_path)
    existing_ids = set(table.canonical)
    priced = attach_official_venue_listing_prices(listings, adapters, cfg, fetch_cache=fetch_cache)
    echo(
        f"attached official venue USD last/mark to {priced} listings for name+price identity fallback",
        flush=True,
    )
    proposal = propose_updates(
        table,
        listings,
        ticker_allowlist=allow,
        gecko_contract_index=contract_index,
        markets_meta=markets_meta,
        contracts_by_gecko=contracts_by_gecko,
        price_threshold_bps=float(getattr(cfg, "name_price_threshold_bps", 500) or 500),
    )
    summary = proposal_summary(proposal)
    echo(
        f"identity proposal new_canonical={summary.get('new_canonical')} "
        f"new_mappings={summary.get('new_mappings')} "
        f"name_and_price_proximity={summary.get('name_and_price_proximity')} "
        f"canonical_merges={len(summary.get('canonical_merges') or [])} "
        f"review_candidates={summary.get('review')} ignored_unmapped={summary.get('ignored_unmapped')}",
        flush=True,
    )

    floor = Decimal(str(cfg.volume_floor_usd))
    window = int(cfg.volume_window_days or 30)
    history_today = fetch_cache.asof_date if replay else None
    history_fetcher = None if replay else HistoryFetcher(cfg, adapters)
    echo(
        f"fetching official 1d history for {len(proposal.review_items)} review candidates "
        f"(floor={floor} window_days={window})...",
        flush=True,
    )
    review_series = fetch_review_candidate_history(
        cfg,
        proposal.review_items,
        adapters=adapters,
        fetcher=history_fetcher,
        fetch_cache=fetch_cache,
    )
    apply_review_volume_filter(
        proposal,
        review_series,
        floor_usd=floor,
        window_days=window,
        today=history_today,
    )
    summary = proposal_summary(proposal)
    echo(
        f"review volume filter kept={summary.get('review')} "
        f"dropped={summary.get('review_dropped_volume')} "
        f"(below floor, no history, or blocked do not enter review_queue.json)",
        flush=True,
    )
    if (not apply_volume) and fetch_cache is not None and getattr(fetch_cache, "is_record", False):
        extra = review_history_for_cache(review_series)
        if extra:
            fetch_cache.save_history(extra, merge=True)

    work = copy.deepcopy(table)
    work = proposal.apply(work)

    prefilter_dropped: list[str] = []
    prefilter = Decimal(str(cfg.volume_history_prefilter_24h_usd or 0))
    if prefilter > 0:
        new_ids = {c.canonical_id for c in proposal.new_canonicals}
        for cid in list(new_ids):
            tok = work.canonical.get(cid)
            if tok is None:
                continue
            meta = markets_meta.get(tok.coingecko_id or "") or {}
            if "total_volume" not in meta or meta.get("total_volume") is None:
                continue
            try:
                tv = Decimal(str(meta["total_volume"]))
            except Exception:
                continue
            if tv < prefilter:
                prefilter_dropped.append(cid)
                work.canonical.pop(cid, None)
                for key, rec in list(work.mappings.items()):
                    if rec.canonical_id == cid:
                        del work.mappings[key]

    volume_summary = None
    dropped_new: list[str] = []
    history_stats: dict[str, Any] = {}
    if apply_volume:
        meme_raw = load_json_list_or_dict(cfg.meme_denylist_path) or {}
        meme_ids, meme_tickers = load_meme_denylist(meme_raw if isinstance(meme_raw, dict) else {})
        n_mapped = sum(1 for rec in work.mappings.values() if rec.canonical_id in work.canonical)
        echo(f"fetching official 1d history for mapped instruments (canonicals={len(work.canonical)} mappings~={n_mapped})...", flush=True)
        venue_series = fetch_all_venue_history(
            cfg,
            work,
            adapters=adapters,
            fetcher=history_fetcher,
            fetch_cache=fetch_cache,
            extra_series=review_history_for_cache(review_series),
        )
        echo(f"venue history series={sum(len(v) for v in venue_series.values())} blocked={sorted({s.venue+'/'+s.market_type for v in venue_series.values() for s in v if s.blocked})}", flush=True)
        # Admission is per trading pair from official venue 1d klines.
        # CoinGecko coin-level market_chart / total_volume is never used to
        # qualify a pair (or the token).
        echo("admitting mappings per trading pair (30d avg daily USD volume)...", flush=True)
        vol24 = {}
        for cid, tok in work.canonical.items():
            meta = markets_meta.get(tok.coingecko_id or "") or {}
            if meta.get("total_volume") is not None:
                try:
                    vol24[cid] = Decimal(str(meta["total_volume"]))
                except Exception:
                    pass
        history = build_history_breakdowns(
            work,
            venue_series,
            window_days=window,
            cg_by_canonical=None,
            volume_24h_by_canonical=vol24,
            today=history_today,
        )
        breakdowns = {cid: hb.as_volume_breakdown() for cid, hb in history.items()}
        decisions = apply_volume_filter(
            work,
            breakdowns,
            floor_usd=floor,
            meme_ids=meme_ids,
            meme_tickers=meme_tickers,
            history=history,
            window_days=window,
            venue_series=venue_series,
        )
        new_ids = {c.canonical_id for c in proposal.new_canonicals}
        dropped_new = _prune_new_failures(work, new_ids)
        echo("attaching official on-chain stock product-line pools (Ondo, xStocks, bStocks, Robinhood)...", flush=True)
        stock_floor = Decimal(str(getattr(cfg, "onchain_stocks_volume_floor_usd", None) or 10_000))
        stock_window = int(getattr(cfg, "onchain_stocks_window_days", None) or 10)
        onchain_stocks_summary = apply_onchain_stock_product_lines(
            work,
            listings=listings,
            floor_usd=stock_floor,
            window_days=stock_window,
            cfg=cfg,
            fetch_cache=fetch_cache,
            today=history_today,
            threshold_bps=float(getattr(cfg, "name_price_threshold_bps", None) or 500),
        )
        echo(
            f"  onchain stocks: catalog={onchain_stocks_summary.catalog_rows} "
            f"inserted={onchain_stocks_summary.inserted} skipped_dedup={onchain_stocks_summary.skipped_dedup} "
            f"no_unique_match={onchain_stocks_summary.skipped_no_unique_match} "
            f"below_floor={onchain_stocks_summary.skipped_below_floor} "
            f"no_history={onchain_stocks_summary.skipped_no_history}",
            flush=True,
        )
        echo("attaching Uniswap/Raydium/Curve/PancakeSwap mappings only for CEX/perp-admitted tokens...", flush=True)
        onchain_floor = Decimal(str(getattr(cfg, "onchain_volume_floor_usd", None) or 50_000))
        onchain_window = int(getattr(cfg, "onchain_volume_window_days", None) or 10)
        onchain_summary = apply_onchain_subset(
            work,
            floor_usd=onchain_floor,
            window_days=onchain_window,
            cfg=cfg,
            fetch_cache=fetch_cache,
            today=history_today,
        )
        echo(
            f"  onchain subset: cex_perp_admitted={onchain_summary.admitted_cex_perp} "
            f"uniswap_active={onchain_summary.uniswap_active} raydium_active={onchain_summary.raydium_active} "
            f"curve_active={onchain_summary.curve_active} pancakeswap_active={onchain_summary.pancakeswap_active} "
            f"inactivated={onchain_summary.inactivated} below_floor={onchain_summary.skipped_below_floor} "
            f"no_history={onchain_summary.skipped_no_history}",
            flush=True,
        )
        n_map_after = sum(
            1
            for rec in work.mappings.values()
            if rec.canonical_id in work.canonical and rec.venue not in {"uniswap", "raydium", "curve", "pancakeswap"}
        )
        history_stats = {
            "prefilter_24h_usd": float(prefilter),
            "prefilter_dropped_new": len(prefilter_dropped),
            "window_days": window,
            "floor_usd": float(floor),
            "admission": "per_pair_30d_avg",
            "venue_series": sum(len(v) for v in venue_series.values()),
            "coingecko_charts_fetched": 0,
            "coingecko_charts_with_data": 0,
            "cex_perp_mappings_after_pair_filter": n_map_after,
            "venues_contributed": sorted({v for hb in history.values() for v in hb.venues_contributed}),
            "blocked_venues": sorted({v for hb in history.values() for v in hb.blocked_venues}),
        }
        volume_summary = {
            "floor_usd": float(floor),
            "window_days": window,
            "metric": "per_pair_average_daily_volume_usd_30d",
            "dropped_new_below_floor_or_meme": dropped_new,
            "dropped_new_count": len(dropped_new),
            "decisions": [
                {
                    "canonical_id": d.canonical_id,
                    "previous_status": d.previous_status,
                    "new_status": d.new_status,
                    "total_usd": format(d.total_usd, "f"),
                    "reason": d.reason,
                }
                for d in decisions
                if d.canonical_id in work.canonical
            ],
            "fetch_errors": [],
            "history": history_stats,
            "onchain_stocks": onchain_stocks_summary.as_dict(),
            "onchain_subset": onchain_summary.as_dict(),
        }
    elif not dry_run:
        # Volume skipped: still do not persist provisional REVIEW new rows as active.
        new_ids = {c.canonical_id for c in proposal.new_canonicals}
        dropped_new = _prune_new_failures(work, new_ids)

    counts = _status_counts(work)
    counts["added_vs_seed_existing"] = max(0, counts["canonical"] - len(existing_ids))
    counts["seed_existing"] = len(existing_ids)
    counts["dropped_new"] = len(dropped_new)

    seeds_written = {}
    queue = {"items": []}
    if not dry_run:
        from .mapping.updater import save_review_queue, load_review_queue

        table.canonical = work.canonical
        table.mappings = work.mappings
        table.tokens_path = cfg.tokens_csv
        table.mappings_path = cfg.mappings_csv
        table.contracts_path = cfg.contracts_csv
        work.tokens_path = cfg.tokens_csv
        work.mappings_path = cfg.mappings_csv
        work.contracts_path = cfg.contracts_csv
        queue = load_review_queue(cfg.review_path)
        existing_q = {(i.get("venue"), i.get("venue_symbol"), i.get("market_type")) for i in queue.get("items") or []}
        items = list(queue.get("items") or [])
        for item in proposal.review_items:
            key = (item["venue"], item["venue_symbol"], item["market_type"])
            if key not in existing_q:
                items.append(item)
                existing_q.add(key)
        queue["items"] = items
        from .mapping.table import save_review_queue as _save_q
        # already imported
        save_review_queue(cfg.review_path, queue)
        work.save()
        if refresh_seeds:
            seeds_written = refresh_fixture_seeds(cfg)
        table = work

    cache_info = None
    if fetch_cache is not None:
        if record:
            cache_info = fetch_cache.finish_record(source="live-record")
        else:
            cache_info = {
                "mode": fetch_cache.mode,
                "snapshot_id": fetch_cache.snapshot_id,
                "snapshot_dir": str(fetch_cache.snapshot_dir),
                "asof_utc_date": fetch_cache.asof_date.isoformat() if fetch_cache.asof_date else None,
            }

    return {
        "dry_run": dry_run,
        "list_errors": list_errors,
        "enrich_stats": enrich_stats,
        "gecko_errors": gecko_errors,
        "proposal": summary,
        "volume": volume_summary,
        "counts": counts,
        "review_queue_size": len((queue or {}).get("items") or []),
        "seeds_written": seeds_written,
        "asof": utcnow().isoformat(),
        "fetch_cache": cache_info,
    }

