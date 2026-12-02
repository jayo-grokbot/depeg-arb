"""Deviation alerts: one venue vs the median of other fresh comparable quotes.

Default comparison (documented):
- Group comparable tradable quotes by canonical_id only. Spot, swap
  (perpetual), and tokenized_equity of the same token are compared
  together; they are not split by market_class. tokenized_equity is
  treated as spot (same group, same rules).
- Dated futures (MarketType.FUTURE) are excluded from the comparison
  and from 10% alerts: they do not enter the median and cannot be
  outliers. They may still be fetched and stored.
- For each comparable tradable quote in a group of size >= 2, compare
  its USD price to the *median of the other members* of that same group
  (leave-one-out).
- Alert when abs(price - median_others) / median_others >= threshold
  (default 10% = 1000 bps, overridable per asset).
- A group with only one comparable tradable quote produces no alert.
- Stale / thin / unmapped / no-USD quotes are already excluded by
  normalize_quotes before this module runs.
- There is no separate BASIS grouping for spot vs perp; a 10% gap
  between those books is the same DEPEG alert as any other tradable
  deviation. The compare_spot_vs_perp config key is ignored.
- Non-tradable aggregate/index quotes (tradable=false), including any
  leftover CoinGecko quotes, never enter the comparison group and
  never raise a tradable DEPEG. CoinGecko is not used to fill missing
  venue prices. If `include_aggregate_as_reference` is enabled, only
  non-CoinGecko aggregates may appear as REFERENCE.
- If official venue prices cannot be obtained, the scan prints the
  fetch error and continues with whatever live tradable quotes exist.
- Wrapped/family comparisons (compare_family) are off by default.

Prints use Asia/Hong_Kong time (configured timezone).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from statistics import median
from typing import Iterable
from zoneinfo import ZoneInfo

from ..config import AppConfig
from ..models import (
    AlertClass,
    DepegFinding,
    MarketType,
    NormalizedQuote,
    PriceQuote,
    ScanReport,
)
from ..adapters.coingecko import is_coingecko_quote
from ..config import resolve_alert_skip_ids
from ..logutil import echo
from ..normalize import normalize_quotes

BPS = Decimal(10_000)

# Spot, perpetual swaps, and tokenized equity (treated as spot). Dated futures are out.
COMPARABLE_MARKET_TYPES = frozenset(
    {
        MarketType.SPOT,
        MarketType.SWAP,
        MarketType.TOKENIZED_EQUITY,
    }
)


def _is_comparable_tradable(m: NormalizedQuote) -> bool:
    return (
        m.quote.tradable
        and not is_coingecko_quote(m.quote)
        and m.price_usd is not None
        and m.quote.market_type in COMPARABLE_MARKET_TYPES
    )


def _select_comparable(members: list[NormalizedQuote]) -> list[NormalizedQuote]:
    """Official tradable quotes only. CoinGecko fills are never comparable."""
    return [m for m in members if _is_comparable_tradable(m)]


def _median(values: Iterable[Decimal]) -> Decimal:
    seq = list(values)
    if not seq:
        raise ValueError("median of empty sequence")
    return Decimal(str(median(seq)))


def _display_reason(reason: str) -> str:
    return reason or ""


def _member_key(m: NormalizedQuote) -> tuple[str, str, str, str, str]:
    q = m.quote
    return (
        q.venue,
        q.venue_symbol,
        q.market_type.value,
        getattr(q, "chain", None) or "",
        getattr(q, "pair_address", None) or "",
    )


def _member_display_parts(m: NormalizedQuote) -> tuple[str, str, str, str]:
    q = m.quote
    venue = getattr(q, "venue", "") or ""
    chain = getattr(q, "chain", None) or ""
    symbol = q.venue_symbol or ""
    if chain and f"@{chain}" not in symbol:
        symbol = f"{symbol} @{chain}"
    price = "" if m.price_usd is None else str(m.price_usd)
    return venue, symbol, q.market_type.value, price


def _price_column_widths(members: list[NormalizedQuote]) -> tuple[int, int, int, int]:
    parts = [_member_display_parts(m) for m in members]
    if not parts:
        return (0, 0, 0, 0)
    return (
        max(len(p[0]) for p in parts),
        max(len(p[1]) for p in parts),
        max(len(p[2]) for p in parts),
        max(len(p[3]) + 1 for p in parts),  # include leading $
    )


def _format_member_price(
    m: NormalizedQuote, *, indent: str = "    ", widths: tuple[int, int, int, int] | None = None
) -> str:
    venue, symbol, market, price = _member_display_parts(m)
    money = f"${price}"
    if widths is None:
        return f"{indent}{venue} {symbol} {market}  {money}"
    wv, ws, wm, wp = widths
    return f"{indent}{venue:<{wv}}  {symbol:<{ws}}  {market:<{wm}}  {money:>{wp}}"


def _format_price_block(members: list[NormalizedQuote], *, indent: str = "    ") -> str:
    widths = _price_column_widths(members)
    return "\n".join(_format_member_price(m, indent=indent, widths=widths) for m in members)


def _group_members_from_findings(findings: list[DepegFinding]) -> list[NormalizedQuote]:
    """Unique comparison-group quotes (outlier + peers) from DEPEG findings first."""
    chosen = [f for f in findings if f.alert_class in {AlertClass.DEPEG, AlertClass.PEG}] or list(findings)
    by_key: dict[tuple[str, str, str, str, str], NormalizedQuote] = {}
    for f in chosen:
        for m in (f.outlier, *f.peers):
            by_key.setdefault(_member_key(m), m)
    return sorted(
        by_key.values(),
        key=lambda m: (m.quote.venue, m.quote.venue_symbol, m.quote.market_type.value, getattr(m.quote, "chain", None) or ""),
    )


def _ordered_group_members(findings: list[DepegFinding]) -> list[NormalizedQuote]:
    """List comparison prices. Depegged quotes first when there are more than two."""
    members = _group_members_from_findings(findings)
    if len(members) <= 2:
        return members
    by_key = {_member_key(m): m for m in members}
    depeg_best: dict[tuple[str, str, str, str, str], Decimal] = {}
    for f in findings:
        if f.alert_class != AlertClass.DEPEG:
            continue
        key = _member_key(f.outlier)
        if key not in by_key:
            continue
        prev = depeg_best.get(key)
        if prev is None or f.deviation_bps > prev:
            depeg_best[key] = f.deviation_bps
    if not depeg_best:
        best = max(findings, key=lambda f: f.deviation_bps)
        key = _member_key(best.outlier)
        if key in by_key:
            depeg_best[key] = best.deviation_bps
    head = [by_key[key] for key, _ in sorted(depeg_best.items(), key=lambda item: -item[1])]
    head_keys = {_member_key(m) for m in head}
    tail = [m for m in members if _member_key(m) not in head_keys]
    return head + tail


def format_alert(finding: DepegFinding, scanned_at: datetime, timezone_name: str) -> str:
    pct = finding.deviation_ratio * Decimal(100)
    thresh_pct = finding.threshold_bps / Decimal(100)
    when = scanned_at.strftime("%Y-%m-%d %H:%M:%S")
    group = _ordered_group_members([finding])
    price_block = _format_price_block(group, indent="    ")
    return (
        f"[预警] {when} {timezone_name}  {finding.alert_class.value.upper()}  {finding.canonical_id}\n"
        f"{price_block}\n"
        f"  偏离: {pct:.2f}%  (阈值 {thresh_pct:.2f}%)  "
        f"对照 {finding.reference_label} ${finding.reference_usd}\n"
        f"  原因: {_display_reason(finding.reason)}"
    )


def _finding(
    *,
    klass: AlertClass,
    canonical_id: str,
    outlier: NormalizedQuote,
    reference_usd: Decimal,
    reference_label: str,
    peers: list[NormalizedQuote],
    threshold_bps: Decimal,
    reason: str,
) -> DepegFinding | None:
    price = outlier.price_usd
    if price is None or reference_usd <= 0:
        return None
    ratio = abs(price - reference_usd) / reference_usd
    bps = ratio * BPS
    if bps < threshold_bps:
        return None
    return DepegFinding(
        alert_class=klass,
        canonical_id=canonical_id,
        outlier=outlier,
        reference_usd=reference_usd,
        reference_label=reference_label,
        peers=peers,
        deviation_ratio=ratio,
        deviation_bps=bps,
        threshold_bps=threshold_bps,
        reason=reason,
    )


def compare_group(
    canonical_id: str,
    members: list[NormalizedQuote],
    cfg: AppConfig,
    *,
    family: bool = False,
) -> tuple[list[DepegFinding], dict]:
    threshold = Decimal(str(cfg.threshold_for(canonical_id)))
    findings: list[DepegFinding] = []

    # Unified group: official tradable spot, swap, and tokenized equity only.
    # CoinGecko fills and other non-tradable quotes are excluded. Dated
    # futures excluded. compare_spot_vs_perp is ignored; no separate BASIS path.
    # A group with fewer than two tradable quotes produces no alert.
    comparable = _select_comparable(members)
    tradable = list(comparable)

    if len(comparable) >= 2:
        for i, outlier in enumerate(comparable):
            peers = [g for j, g in enumerate(comparable) if j != i]
            try:
                ref = _median([p.price_usd for p in peers if p.price_usd is not None])
            except ValueError:
                continue
            label = f"其他 {len(peers)} 个对照报价的中位数"
            if family:
                alert = AlertClass.FAMILY_BASIS
                reason = "wrapped_or_family_basis"
            else:
                alert = AlertClass.DEPEG
                reason = "tradable_vs_median_of_other_venues"
            found = _finding(
                klass=alert,
                canonical_id=canonical_id,
                outlier=outlier,
                reference_usd=ref,
                reference_label=label,
                peers=peers,
                threshold_bps=threshold,
                reason=reason,
            )
            if found:
                findings.append(found)

    # Only emit REFERENCE for non-CoinGecko aggregates when explicitly opted in.
    # CoinGecko quotes are never used as a price substitute or reference.
    if cfg.include_aggregate_as_reference:
        refs = [
            m
            for m in members
            if (not m.quote.tradable)
            and m.price_usd is not None
            and not is_coingecko_quote(m.quote)
        ]
        if refs and tradable:
            ref_med = _median(r.price_usd for r in refs if r.price_usd is not None)
            for outlier in tradable:
                found = _finding(
                    klass=AlertClass.REFERENCE,
                    canonical_id=canonical_id,
                    outlier=outlier,
                    reference_usd=ref_med,
                    reference_label="非可交易聚合/指数中位数",
                    peers=refs,
                    threshold_bps=threshold,
                    reason="includes_non_tradable_aggregate",
                )
                if found:
                    findings.append(found)

    def _row(m: NormalizedQuote) -> dict:
        q = m.quote
        return {
            "venue": q.venue,
            "symbol": q.venue_symbol,
            "market_type": q.market_type.value,
            "price_usd": format(m.price_usd, "f") if m.price_usd is not None else None,
            "price_kind": q.price_kind.value,
            "tradable": q.tradable,
            "quoted_at": q.quoted_at.isoformat() if q.quoted_at else None,
            "funding_rate": format(q.funding_rate, "f") if q.funding_rate is not None else None,
            "liquidity_usd": format(q.liquidity_usd, "f") if q.liquidity_usd is not None else None,
            "volume_24h_quote": format(q.volume_24h_quote, "f") if q.volume_24h_quote is not None else None,
            "endpoint_used": q.endpoint_used,
        }

    prices = [m.price_usd for m in tradable if m.price_usd is not None]
    group_spread = None
    if len(prices) >= 2:
        lo, hi = min(prices), max(prices)
        mid = (lo + hi) / Decimal(2)
        group_spread = format(((hi - lo) / mid) * BPS, "f") if mid > 0 else "0"
    summary = {
        "canonical_id": canonical_id,
        "family": family,
        "n": len(members),
        "n_tradable": len(tradable),
        "n_comparable": len(comparable),
        "group_spread_bps": group_spread,
        "threshold_bps": format(threshold, "f"),
        "members": [_row(m) for m in members],
    }
    return findings, summary


def scan_quotes(
    quotes: list[PriceQuote],
    cfg: AppConfig,
    now: datetime | None = None,
    *,
    family_of: dict[str, str] | None = None,
    fetch_errors: list[dict] | None = None,
) -> ScanReport:
    tz = ZoneInfo(cfg.timezone)
    scanned_at = (now or datetime.now(tz)).astimezone(tz)
    used, skipped = normalize_quotes(quotes, cfg, scanned_at)

    by_canonical: dict[str, list[NormalizedQuote]] = defaultdict(list)
    by_family: dict[str, list[NormalizedQuote]] = defaultdict(list)
    for nq in used:
        cid = nq.quote.canonical_id
        if not cid:
            skipped.append(
                {
                    "venue": nq.quote.venue,
                    "symbol": nq.quote.venue_symbol,
                    "market_type": nq.quote.market_type.value,
                    "canonical_id": None,
                    "reason": "unmapped",
                    "age_seconds": None,
                }
            )
            continue
        by_canonical[cid].append(nq)
        fam = nq.quote.family_id or (family_of or {}).get(cid)
        if fam:
            by_family[fam].append(nq)

    findings: list[DepegFinding] = []
    groups: list[dict] = []
    for cid, members in sorted(by_canonical.items()):
        found, summary = compare_group(cid, members, cfg, family=False)
        findings.extend(found)
        groups.append(summary)

    if cfg.compare_family:
        for fam, members in sorted(by_family.items()):
            cids = {m.quote.canonical_id for m in members}
            if len(cids) < 2:
                continue
            found, summary = compare_group(fam, members, cfg, family=True)
            findings.extend(found)
            groups.append(summary)

    findings.sort(key=lambda f: f.deviation_bps, reverse=True)
    return ScanReport(
        scanned_at=scanned_at,
        timezone=cfg.timezone,
        quotes_in=len(quotes),
        quotes_used=sum(len(v) for v in by_canonical.values()),
        skipped=skipped,
        findings=findings,
        groups=groups,
        fetch_errors=list(fetch_errors or []),
        alert_skip_canonical_ids=sorted(resolve_alert_skip_ids(cfg)),
    )


def tradable_depegs(report: ScanReport) -> list[DepegFinding]:
    return [f for f in report.findings if f.alert_class == AlertClass.DEPEG]


_CLASS_ORDER = {
    AlertClass.PEG: 0,
    AlertClass.DEPEG: 1,
    AlertClass.BASIS: 2,
    AlertClass.FAMILY_BASIS: 3,
    AlertClass.REFERENCE: 4,
}


def _wanted_classes(also_basis: bool) -> set[AlertClass]:
    wanted = {AlertClass.DEPEG, AlertClass.PEG}
    if also_basis:
        wanted |= {AlertClass.BASIS, AlertClass.FAMILY_BASIS, AlertClass.REFERENCE}
    return wanted


def _format_fetch_errors(errors) -> str | None:
    if not errors:
        return None
    bits: list[str] = []
    for e in errors:
        venue = e.get("venue") or "?"
        err = (e.get("error") or "").strip()
        status = e.get("status")
        if len(err) > 180:
            err = err[:180] + "..."
        detail = err or (f"HTTP {status}" if status else "unknown error")
        if status and str(status) not in detail:
            detail = f"HTTP {status} {detail}"
        bits.append(f"{venue}: {detail}")
    return (
        "无法从官方接口获取价格，不会用 CoinGecko 填补，"
        f"将仅使用已拿到的可成交报价继续比较。失败 {len(errors)} 个场所: "
        + "; ".join(bits)
    )


def printable_alert_findings(report: ScanReport, *, also_basis: bool = True) -> list[DepegFinding]:
    """Findings that would appear in the user-visible report (skip-list omitted)."""
    skip_ids = {str(x) for x in (getattr(report, "alert_skip_canonical_ids", None) or [])}
    eligible = [f for f in report.findings if f.alert_class in _wanted_classes(also_basis)]
    return [f for f in eligible if f.canonical_id not in skip_ids]


def has_printable_alerts(report: ScanReport, *, also_basis: bool = True) -> bool:
    return bool(printable_alert_findings(report, also_basis=also_basis))


def format_scan_report(
    report: ScanReport,
    *,
    also_basis: bool = True,
    findings: list[DepegFinding] | None = None,
) -> str:
    """Final warning text for a scan (stdout + a single log record).

    Findings stay grouped by canonical_id. DEPEG and REFERENCE for the same
    venue/symbol appear together under that token, not as two top-level alarms.
    Skip-list tokens are omitted from this text; the structured findings in
    the JSON report are unchanged. If there is nothing to warn about, this
    returns a short 本轮没有预警 line (and any fetch-error reminder), so the
    log is never completely silent after a finished round.

    Pass ``findings`` to format a pre-filtered subset (e.g. after 12-hour
    dedup) without mutating the report. ``None`` uses printable findings.
    """
    shown = (
        list(findings)
        if findings is not None
        else printable_alert_findings(report, also_basis=also_basis)
    )
    when = report.scanned_at.strftime("%Y-%m-%d %H:%M:%S")
    tz = report.timezone
    err_line = _format_fetch_errors(report.fetch_errors)

    if not shown:
        if err_line:
            return "本轮没有预警\n" + err_line
        return "本轮没有预警"

    lines: list[str] = [f"======== 扫描预警 {when} {tz} ========"]
    if err_line:
        lines.append(err_line)
    lines.append("")

    by_cid: dict[str, list[DepegFinding]] = defaultdict(list)
    for f in shown:
        by_cid[f.canonical_id].append(f)
    cids = sorted(by_cid, key=lambda c: max(x.deviation_bps for x in by_cid[c]), reverse=True)

    for cid in cids:
        lines.append(f"【{cid}】")
        group = _ordered_group_members(by_cid[cid])
        if group:
            widths = _price_column_widths(group)
            for m in group:
                lines.append(_format_member_price(m, indent="  ", widths=widths))
        by_quote: dict[tuple[str, str, str, str], list[DepegFinding]] = defaultdict(list)
        for f in by_cid[cid]:
            q = f.outlier.quote
            by_quote[(q.venue, q.venue_symbol, q.market_type.value, getattr(q, "chain", None) or "")].append(f)
        quote_keys = sorted(
            by_quote,
            key=lambda k: max(x.deviation_bps for x in by_quote[k]),
            reverse=True,
        )
        for key in quote_keys:
            items_sorted = sorted(
                by_quote[key],
                key=lambda f: (_CLASS_ORDER.get(f.alert_class, 9), -f.deviation_bps),
            )
            for f in items_sorted:
                pct = f.deviation_ratio * Decimal(100)
                thresh_pct = f.threshold_bps / Decimal(100)
                lines.append(
                    f"    {f.alert_class.value.upper()}  偏离 {pct:.2f}%（阈值 {thresh_pct:.2f}%）  "
                    f"对照 {f.reference_label} ${f.reference_usd}"
                )
        lines.append("")

    lines.append("======== 本轮预警结束 ========")
    return "\n".join(lines)


def print_report(report: ScanReport, *, also_basis: bool = True) -> list[str]:
    """Write the final warning, or a no-alert line, to stdout and the log.

    A finished round always prints something: either the alert block, or
    本轮没有预警 plus any fetch-error reminder.
    """
    text = format_scan_report(report, also_basis=also_basis)
    if text:
        echo(text)
    return [text] if text else []
