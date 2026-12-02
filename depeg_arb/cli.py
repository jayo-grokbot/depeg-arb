"""CLI: probe | update-mappings | scan | fetch."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ALL_VENUES, DEFAULT_TZ, load_config
from .models import jsonable
from .pipeline import fetch_once, load_app, make_strategy, run_scan, run_update_mappings, save_json
from .probe import run_probe
from .logutil import echo, log_event, quiet_scan_logs, setup_from_config, setup_logging
from .scan.alerted import emit_scan_alerts


def _now_label(tz_name: str = DEFAULT_TZ) -> str:
    now = datetime.now(ZoneInfo(tz_name))
    return now.strftime("%Y%m%d_%H%M%S") + "_" + tz_name.replace("/", "-")


def cmd_probe(args) -> int:
    payload = run_probe(timeout=float(args.timeout or 20), https_proxy=args.https_proxy)
    dest = Path(args.output) if args.output else Path(__file__).resolve().parents[1] / "data" / "live_probe.json"
    save_json(dest, payload)
    echo(f"probe written -> {dest}")
    rows = payload.get("results") or []
    for r in rows:
        sample = r.get("sample") or {}
        price = sample.get("price")
        extra = f"  sample={sample.get('symbol')} {price}" if sample else ""
        echo(f"  {r.get('venue'):12} {r.get('ok')} HTTP {r.get('status')} {r.get('endpoint')}{extra}")
        if r.get("error"):
            echo(f"               {r.get('error')[:200]}")
    ok = any(r.get("ok") for r in rows)
    return 0 if ok else 2


def cmd_fetch(args) -> int:
    cfg, table = load_app(args.config)
    result = fetch_once(cfg, table)
    dest = Path(args.output) if args.output else cfg.output_dir / "last_quotes.json"
    payload = {
        "fetched_at": result.fetched_at,
        "n": len(result.quotes),
        "per_venue": [
            {
                "venue": v.venue,
                "quotes": len(v.quotes),
                "requested": v.requested,
                "skipped_not_listed": v.skipped_not_listed,
                "listed": v.listed,
                "error": v.error,
                "elapsed_ms": v.elapsed_ms,
            }
            for v in result.per_venue
        ],
        "quotes": [jsonable(q) for q in result.quotes],
    }
    save_json(dest, payload)
    echo(f"fetched {len(result.quotes)} quotes -> {dest}")
    for v in result.per_venue:
        flag = "OK" if not v.error or v.quotes else "ERR"
        echo(f"  {v.venue:12} {flag} quotes={len(v.quotes):4} requested={v.requested} skipped={v.skipped_not_listed} {v.elapsed_ms}ms {v.error or ''}")
    return 0


def cmd_update(args) -> int:
    from .mapping.build_cache import MappingCacheMiss, bind_table_output, open_mapping_cache
    from .logutil import redact

    cfg, table = load_app(args.config)
    from_cache = bool(getattr(args, "from_cache", False))
    write_cache = not bool(getattr(args, "no_cache_write", False))
    fetch_cache = open_mapping_cache(
        cfg,
        from_cache=from_cache,
        cache_dir=getattr(args, "cache_dir", None),
        snapshot=getattr(args, "cache_snapshot", None),
        write_cache=write_cache,
    )
    if fetch_cache is not None:
        echo(f"update-mappings cache mode={fetch_cache.mode} snapshot={fetch_cache.snapshot_dir}", flush=True)

    staging = getattr(args, "staging_dir", None)
    staging_path = Path(staging) if staging else None
    refresh_seeds = True
    if staging_path is None and from_cache and not bool(args.dry_run):
        staging_path = fetch_cache.snapshot_dir / "tables"
    if staging_path is not None and not bool(args.dry_run):
        cfg = bind_table_output(cfg, staging_path)
        refresh_seeds = False
        echo(f"writing tables to staging {staging_path} (live data/ and fixtures seeds not overwritten)", flush=True)

    try:
        summary = run_update_mappings(
            cfg,
            table,
            dry_run=bool(args.dry_run),
            apply_volume=not args.skip_volume,
            refresh_seeds=refresh_seeds,
            fetch_cache=fetch_cache,
        )
    except MappingCacheMiss as exc:
        echo(redact(str(exc)), flush=True)
        return 2
    dest = Path(args.output) if args.output else cfg.output_dir / "last_update_mappings.json"
    save_json(dest, summary)
    prop = summary.get("proposal") or {}
    echo(
        f"update-mappings dry_run={summary.get('dry_run')}  "
        f"new_canonical={prop.get('new_canonical')} new_mappings={prop.get('new_mappings')} "
        f"delisted={prop.get('delisted')} renames={prop.get('renames')} "
        f"review={prop.get('review')} unchanged={prop.get('unchanged')} "
        f"ignored_unmapped={prop.get('ignored_unmapped')} "
        f"review_dropped_volume={prop.get('review_dropped_volume')} "
        f"name_and_price_proximity={prop.get('name_and_price_proximity')}"
    )
    counts = summary.get("counts") or {}
    if counts:
        echo(
            f"  table active={counts.get('active')} below_floor={counts.get('below_volume_floor')} "
            f"meme={counts.get('meme')} canonical={counts.get('canonical')} "
            f"mappings={counts.get('mappings')} contracts={counts.get('contracts')} "
            f"added_vs_existing={counts.get('added_vs_seed_existing')} "
            f"dropped_new={counts.get('dropped_new')} review_queue={summary.get('review_queue_size')}"
        )
    vol = summary.get("volume") or {}
    if vol:
        decs = vol.get("decisions") or []
        changed = [d for d in decs if d.get("previous_status") != d.get("new_status")]
        echo(
            f"  admission floor={vol.get('floor_usd')} window_days={vol.get('window_days')} "
            f"metric={vol.get('metric')} status_changes={len(changed)}/{len(decs)}"
        )
        hist = vol.get("history") or {}
        if hist:
            echo(
                f"  venues_contributed={hist.get('venues_contributed')} "
                f"blocked={hist.get('blocked_venues')} "
                f"coingecko_charts={hist.get('coingecko_charts_with_data')}/{hist.get('coingecko_charts_fetched')}"
            )
        # Print a short sample of changes, not thousands of lines.
        for d in changed[:30]:
            echo(f"    {d['canonical_id']}: {d['previous_status']} -> {d['new_status']}  ${d['total_usd']}  {d['reason']}")
        if len(changed) > 30:
            echo(f"    ... and {len(changed) - 30} more status changes")
    echo(f"  written -> {dest}")
    return 0


def cmd_scan(args) -> int:
    cfg, table = load_app(args.config)
    strategy = make_strategy(cfg)
    interval = int(args.interval or cfg.scan_interval_seconds)
    loop = bool(args.loop)

    def once() -> int:
        started = time.perf_counter()
        started_at = datetime.now(ZoneInfo(cfg.timezone))
        echo(f"扫描开始 {started_at.strftime('%Y-%m-%d %H:%M:%S')} {cfg.timezone}")
        with quiet_scan_logs():
            result, report = run_scan(cfg, table, strategy)
        emitted = emit_scan_alerts(cfg, report)
        elapsed = time.perf_counter() - started
        n_errors = len(report.fetch_errors or [])
        status = "有预警" if emitted else "没有预警"
        echo(
            f"扫描结束 耗时 {elapsed:.1f} 秒 报价 {report.quotes_used} 条 "
            f"{status} 拉价错误 {n_errors}"
        )
        dest = cfg.output_dir / f"scan_{_now_label(cfg.timezone)}.json"
        save_json(dest, report.to_dict())
        save_json(cfg.output_dir / "last_scan.json", report.to_dict())
        return 0

    if not loop:
        return once()
    while True:
        try:
            once()
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            echo(f"scan error: {exc}")
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="depeg_arb", description="depeg-arb：映射表、批量拉价与 15 分钟 10% 偏离预警")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_config(sp):
        sp.add_argument("--config", required=True, help="Path to YAML config")

    pr = sub.add_parser("probe", help="探测每个场所的官方公共接口并记录真实状态码")
    pr.add_argument("--output", default=None)
    pr.add_argument("--timeout", type=float, default=20)
    pr.add_argument("--https-proxy", default=None)
    pr.set_defaults(func=cmd_probe)

    f = sub.add_parser("fetch", help="按本地映射表批量拉一次价格")
    add_config(f)
    f.add_argument("--output", default=None)
    f.set_defaults(func=cmd_fetch)

    u = sub.add_parser(
        "update-mappings",
        help="对照各所上架清单更新本地映射表 / 审核队列，并按成交额筛选",
        description=(
            "对照各所官方上架清单更新本地映射表。默认仍从网络拉取，并同时把建表所需的全部远程数据"
            "写入 cache_dir/<时间戳>/（listings、identity、quotes、30d history、on-chain pools/OHLCV）。"
            "使用 --from-cache 可完全离线重建；缺缓存对象会直接失败，不会半路再去拉网。"
            "--from-cache 且非 dry-run 时，表写入 --staging-dir（默认 snapshot/tables），"
            "不会覆盖 data/tokens.csv、mappings.csv、contracts.csv、table.json、review_queue.json。"
        ),
    )
    add_config(u)
    u.add_argument("--dry-run", action="store_true")
    u.add_argument("--skip-volume", action="store_true", help="只做上架/下架，不刷新成交额与准入状态")
    u.add_argument("--output", default=None)
    u.add_argument(
        "--from-cache",
        action="store_true",
        help="只从本地 fetch 缓存建表，不访问网络；缺对象则失败（无半拉混合模式）",
    )
    u.add_argument(
        "--cache-dir",
        default=None,
        help="缓存根目录（默认 mapping.cache_dir 或 cache/update-mappings）",
    )
    u.add_argument(
        "--cache-snapshot",
        default=None,
        help="快照名。--from-cache 时默认 latest；在线拉取写入时默认当前 Asia/Hong_Kong 时间戳",
    )
    u.add_argument(
        "--no-cache-write",
        action="store_true",
        help="在线拉取时不要写入/更新缓存快照",
    )
    u.add_argument(
        "--staging-dir",
        default=None,
        help="将 tokens/mappings/contracts/review 写到此目录。--from-cache 非 dry-run 时默认 <snapshot>/tables",
    )
    u.set_defaults(func=cmd_update)

    s = sub.add_parser("scan", help="拉价并比较偏离（默认一次；--loop 每 15 分钟）")
    add_config(s)
    s.add_argument("--loop", action="store_true", help="Repeat until interrupted")
    s.add_argument("--interval", type=int, default=None, help="Override interval in seconds (default 900)")
    s.set_defaults(func=cmd_scan)

    r = sub.add_parser("relay", help="在可访问地区的 VPS 上运行官方主机白名单中继")
    r.add_argument("--bind", default=None)
    r.add_argument("--port", type=int, default=None)
    r.set_defaults(func=cmd_relay)
    return p


def cmd_relay(args) -> int:
    from .relay import main as relay_main

    argv = []
    if args.bind:
        argv += ["--bind", args.bind]
    if args.port is not None:
        argv += ["--port", str(args.port)]
    return relay_main(argv)


def main(argv: list[str] | None = None) -> int:
    from .logutil import get_logger

    setup_logging()
    args = build_parser().parse_args(argv)
    cmd = getattr(args, "cmd", None) or "?"
    if cmd != "scan":
        log_event(f"start command={cmd}")
    try:
        rc = int(args.func(args) or 0)
    except Exception:
        get_logger().exception("command failed")
        if cmd != "scan":
            log_event(f"stop command={cmd} failed")
        raise
    if cmd != "scan":
        log_event(f"stop command={cmd} rc={rc}")
    return rc
