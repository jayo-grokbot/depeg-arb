"""Glue: load table, fetch via strategy, scan, optional mapping/volume update."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .adapters.factory import build_adapters
from .config import AppConfig, load_config
from .mapping.table import TokenTable, load_json_list_or_dict, load_table
from .mapping.updater import apply_and_write, load_ticker_allowlist, proposal_summary, propose_updates
from .mapping.volume_filter import aggregate_volumes, apply_volume_filter, load_meme_denylist
from .mapping.enrich import enrich_listings, build_ticker_index, attach_listing_prices
from .mapping.ticker_sources import collect_identity_tickers, wanted_cg_exchange_ids
from .mapping.history import build_history_breakdowns, fetch_all_venue_history
from .mapping.onchain_subset import apply_onchain_subset
from .logutil import echo, log_event, setup_from_config
from .models import is_table_market_type, jsonable
from .scan.alerts import print_report, scan_quotes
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


def fetch_once(cfg: AppConfig, table: TokenTable, strategy: FetchStrategy | None = None) -> FetchResult:
    adapters = build_adapters(cfg)
    strategy = strategy or make_strategy(cfg)
    result = strategy.fetch(adapters, table)
    result = _maybe_coingecko_fill(cfg, table, result)
    return result


def _maybe_coingecko_fill(cfg: AppConfig, table: TokenTable, result: FetchResult) -> FetchResult:
    from .fallback import apply_coingecko_fallback

    return apply_coingecko_fallback(cfg, table, result)


def _append_coingecko(cfg: AppConfig, table: TokenTable, result: FetchResult) -> FetchResult:
    from .adapters.coingecko import CoinGeckoAdapter
    from .config import VenueConfig
    from .models import VenueInstrument, MarketType

    vcfg = VenueConfig(
        name="coingecko",
        enabled=True,
        base_urls=[cfg.coingecko_base],
        https_proxy=None,
        relay_url=cfg.relay_url,
        relay_token=cfg.relay_token,
        relay_mode=cfg.relay_mode,
    )
    # Inherit a default proxy if set globally.
    from .config import env_proxy
    vcfg.https_proxy = env_proxy()
    adapter = CoinGeckoAdapter(vcfg, base_url=cfg.coingecko_base)
    packed = []
    ids = []
    for cid, tok in table.canonical.items():
        if not tok.coingecko_id:
            continue
        if tok.status.value != "active":
            continue
        ids.append(tok.coingecko_id)
        packed.append(
            VenueInstrument(
                venue="coingecko",
                venue_symbol=cid,
                market_type=MarketType.SPOT,
                base_native=tok.aliases[0] if tok.aliases else cid,
                quote_native="USD",
                venue_instrument_id=tok.coingecko_id,
                coingecko_id=tok.coingecko_id,
                dex_id=cid,
            )
        )
    quotes = adapter.fetch_ids(ids, {i.coingecko_id: i for i in packed})
    for q in quotes:
        if not q.canonical_id:
            # recover from packed
            for inst in packed:
                if inst.coingecko_id == q.venue_symbol:
                    q.canonical_id = inst.dex_id
                    break
        q.tradable = False
    from .strategy.fetch_plan import VenueFetchResult

    vr = VenueFetchResult(
        venue="coingecko",
        quotes=quotes,
        requested=len(ids),
        error="; ".join(e.get("error", "") for e in adapter.last_errors) or None,
        error_status=(adapter.last_errors or [{}])[0].get("status") if adapter.last_errors else None,
    )
    result.quotes.extend(quotes)
    result.per_venue.append(vr)
    return result


def run_scan(cfg: AppConfig, table: TokenTable, strategy: FetchStrategy | None = None):
    result = fetch_once(cfg, table, strategy)
    family_of = {cid: c.family_id for cid, c in table.canonical.items() if c.family_id}
    report = scan_quotes(result.quotes, cfg, family_of=family_of, fetch_errors=result.errors())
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


def run_update_mappings(
    cfg: AppConfig,
    table: TokenTable,
    *,
    dry_run: bool = True,
    apply_volume: bool = True,
    strategy: FetchStrategy | None = None,
    refresh_seeds: bool = True,
) -> dict[str, Any]:
    import copy
    from decimal import Decimal

    from .adapters.coingecko import CG_EXCHANGE_IDS
    from .models import ContractId, TokenStatus, utcnow

    adapters = build_adapters(cfg)
    strategy = strategy or make_strategy(cfg)
    listings = []
    list_errors = []
    from .retryutil import retry_call, should_retry_error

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
    if cfg.coingecko_fallback or cfg.coingecko_enabled:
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

    contracts_by_gecko: dict[str, list] = {}
    for key, gid in contract_index.items():
        if ":" not in key:
            continue
        chain, addr = key.split(":", 1)
        contracts_by_gecko.setdefault(gid, []).append(ContractId(chain=chain, address=addr))

    allow = load_ticker_allowlist(cfg.ticker_allowlist_path)
    existing_ids = set(table.canonical)
    priced = attach_listing_prices(listings, tickers_by_ex)
    echo(
        f"attached official ticker USD prices to {priced} listings for name+price identity fallback",
        flush=True,
    )
    proposal = propose_updates(
        table,
        listings,
        ticker_allowlist=allow,
        gecko_contract_index=contract_index,
        markets_meta=markets_meta,
        contracts_by_gecko=contracts_by_gecko,
        price_threshold_bps=float(cfg.default_threshold_bps or 1000),
    )
    summary = proposal_summary(proposal)
    echo(
        f"identity proposal new_canonical={summary.get('new_canonical')} "
        f"new_mappings={summary.get('new_mappings')} "
        f"name_and_price_proximity={summary.get('name_and_price_proximity')} "
        f"review={summary.get('review')} ignored_unmapped={summary.get('ignored_unmapped')}",
        flush=True,
    )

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
        venue_series = fetch_all_venue_history(cfg, work, adapters=adapters)
        echo(f"venue history series={sum(len(v) for v in venue_series.values())} blocked={sorted({s.venue+'/'+s.market_type for v in venue_series.values() for s in v if s.blocked})}", flush=True)
        floor = Decimal(str(cfg.volume_floor_usd))
        window = int(cfg.volume_window_days or 30)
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
        echo("attaching Uniswap/Raydium mappings only for CEX/perp-admitted tokens...", flush=True)
        onchain_summary = apply_onchain_subset(
            work, floor_usd=floor, window_days=window, cfg=cfg
        )
        echo(
            f"  onchain subset: cex_perp_admitted={onchain_summary.admitted_cex_perp} "
            f"uniswap_active={onchain_summary.uniswap_active} raydium_active={onchain_summary.raydium_active} "
            f"inactivated={onchain_summary.inactivated} below_floor={onchain_summary.skipped_below_floor} "
            f"no_history={onchain_summary.skipped_no_history}",
            flush=True,
        )
        n_map_after = sum(
            1
            for rec in work.mappings.values()
            if rec.canonical_id in work.canonical and rec.venue not in {"uniswap", "raydium"}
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
    }

