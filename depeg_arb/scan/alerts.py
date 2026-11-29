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
- Non-tradable aggregate/index quotes (tradable=false), including
  temporary CoinGecko fills, never enter the tradable median and never
  raise a tradable DEPEG; they may appear as REFERENCE if enabled or
  if a CoinGecko fill is present.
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


def _is_venue_cg_fill(quote) -> bool:
    notes = getattr(quote, "notes", None) or []
    if "source=coingecko_exchange_ticker" in notes or "cg_fill=venue_ticker" in notes:
        return True
    venue = (getattr(quote, "venue", "") or "").lower()
    if venue == "coingecko" or venue.startswith("coingecko:"):
        return False
    return is_coingecko_quote(quote)


def _is_coin_level_cg(quote) -> bool:
    if not is_coingecko_quote(quote):
        return False
    notes = getattr(quote, "notes", None) or []
    if "source=coingecko_exchange_ticker" in notes or "cg_fill=venue_ticker" in notes:
        return False
    venue = (getattr(quote, "venue", "") or "").lower()
    return venue == "coingecko" or venue.startswith("coingecko:")


def _is_comparable_member(m: NormalizedQuote) -> bool:
    if m.price_usd is None:
        return False
    if m.quote.market_type not in COMPARABLE_MARKET_TYPES:
        return False
    if _is_comparable_tradable(m):
        return True
    return is_coingecko_quote(m.quote)


def _select_comparable(members: list[NormalizedQuote]) -> list[NormalizedQuote]:
    """Live books plus CoinGecko fills, in one leave-one-out DEPEG group.

    Venue-specific fills (attributed to the missing venue) take priority.
    A coin-level CoinGecko price is included only when no venue ticker fill
    exists. A live official quote for the same venue + market + symbol wins
    over a fill.
    """
    raw = [m for m in members if _is_comparable_member(m)]
    if any(_is_venue_cg_fill(m.quote) for m in raw):
        raw = [m for m in raw if not _is_coin_level_cg(m.quote)]
    live_keys: set[tuple[str, str, str]] = set()
    for m in raw:
        q = m.quote
        if _is_comparable_tradable(m):
            live_keys.add((q.venue.lower(), q.market_type.value, (q.venue_symbol or "").upper()))
    out: list[NormalizedQuote] = []
    for m in raw:
        q = m.quote
        if is_coingecko_quote(q) and _is_venue_cg_fill(q):
            key = (q.venue.lower(), q.market_type.value, (q.venue_symbol or "").upper())
            if key in live_keys:
                continue
        out.append(m)
    return out


def _median(values: Iterable[Decimal]) -> Decimal:
    seq = list(values)
    if not seq:
        raise ValueError("median of empty sequence")
    return Decimal(str(median(seq)))


def _quote_source_tag(q) -> str:
    if not is_coingecko_quote(q):
        return ""
    return ", 非可交易填补, tradable=false"


def _display_reason(reason: str) -> str:
    """Keep JSON reasons intact; do not print CoinGecko as a venue name."""
    return (reason or "").replace("coingecko_fill_", "fill_").replace("coingecko", "fill")


def _fill_display_venue(q, group_venues: set[str] | None = None) -> str:
    """Show Binance/Bybit for CoinGecko fills; never print coingecko as a venue."""
    raw = getattr(q, "venue", "") or ""
    low = raw.lower()
    present = {
        (v or "").lower()
        for v in (group_venues or set())
        if (v or "").lower() not in {"coingecko"} and not (v or "").lower().startswith("coingecko:")
    }
    if _is_venue_cg_fill(q):
        if low == "binance" or low.startswith("binance"):
            return "binance"
        if low == "bybit" or low.startswith("bybit"):
            return "bybit"
        return raw
    if _is_coin_level_cg(q) or low == "coingecko" or low.startswith("coingecko:"):
        filling: list[str] = []
        for n in getattr(q, "notes", None) or []:
            s = str(n)
            if s.startswith("filling_for="):
                filling = [x.strip().lower() for x in s.split("=", 1)[1].split(",") if x.strip()]
        preferred = [v for v in ("binance", "bybit") if v in filling] or ["binance", "bybit"]
        for v in preferred:
            if v not in present:
                return v
        return preferred[0]
    return raw


def _format_member_price(
    m: NormalizedQuote, *, indent: str = "    ", group_venues: set[str] | None = None
) -> str:
    q = m.quote
    tag = _quote_source_tag(q)
    venue = _fill_display_venue(q, group_venues)
    return (
        f"{indent}{venue} {q.venue_symbol} {q.market_type.value}  "
        f"${m.price_usd}  ({q.price_kind.value}{tag})"
    )


def _group_members_from_findings(findings: list[DepegFinding]) -> list[NormalizedQuote]:
    """Unique comparison-group quotes (outlier + peers) from DEPEG findings first."""
    chosen = [f for f in findings if f.alert_class == AlertClass.DEPEG] or list(findings)
    by_key: dict[tuple[str, str, str], NormalizedQuote] = {}
    for f in chosen:
        for m in (f.outlier, *f.peers):
            q = m.quote
            by_key.setdefault((q.venue, q.venue_symbol, q.market_type.value), m)
    return sorted(
        by_key.values(),
        key=lambda m: (m.quote.venue, m.quote.venue_symbol, m.quote.market_type.value),
    )


def format_alert(finding: DepegFinding, scanned_at: datetime, timezone_name: str) -> str:
    q = finding.outlier.quote
    price = finding.outlier.price_usd
    pct = finding.deviation_ratio * Decimal(100)
    thresh_pct = finding.threshold_bps / Decimal(100)
    when = scanned_at.strftime("%Y-%m-%d %H:%M:%S")
    uses_cg = is_coingecko_quote(q) or any(is_coingecko_quote(p.quote) for p in finding.peers)
    cg_note = ""
    if finding.alert_class == AlertClass.REFERENCE and uses_cg:
        cg_note = (
            "\n  说明: 对照含非可交易填补价（tradable=false）"
        )
    elif uses_cg and is_coingecko_quote(q):
        cg_note = (
            "\n  说明: 此报价为非可交易填补（tradable=false），"
            "已纳入同一组 10% DEPEG 对照"
        )
    elif uses_cg:
        cg_note = (
            "\n  说明: 对照含非可交易填补价，"
            "已纳入同一组 10% DEPEG 对照"
        )
    group = _group_members_from_findings([finding])
    group_venues = {m.quote.venue for m in group}
    price_block = "\n".join(
        _format_member_price(m, indent="    ", group_venues=group_venues) for m in group
    )
    src_tag = _quote_source_tag(q)
    venue = _fill_display_venue(q, group_venues)
    return (
        f"[预警] {when} {timezone_name}  {finding.alert_class.value.upper()}  {finding.canonical_id}\n"
        f"  偏离平台: {venue} {q.venue_symbol} {q.market_type.value}  "
        f"${price}  ({q.price_kind.value}{src_tag})\n"
        f"  对照: {finding.reference_label}  ${finding.reference_usd}\n"
        f"  偏离: {pct:.2f}%  (阈值 {thresh_pct:.2f}%)\n"
        f"  本组对比价格:\n{price_block}\n"
        f"  原因: {_display_reason(finding.reason)}"
        f"{cg_note}"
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

    # Unified group: spot, swap, and tokenized equity, including CoinGecko
    # fills that stand in for a missing venue (or a coin-level price when no
    # venue ticker exists). Dated futures excluded. compare_spot_vs_perp is
    # ignored; no separate BASIS path. Fills raise DEPEG, not REFERENCE.
    comparable = _select_comparable(members)
    tradable = [m for m in comparable if _is_comparable_tradable(m)]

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
            elif is_coingecko_quote(outlier.quote):
                alert = AlertClass.DEPEG
                reason = "coingecko_fill_vs_median_of_other_venues"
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

    # CoinGecko fills are already in the DEPEG group. Only emit REFERENCE for
    # non-CoinGecko aggregates when the caller explicitly opted in.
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
    AlertClass.DEPEG: 0,
    AlertClass.BASIS: 1,
    AlertClass.FAMILY_BASIS: 2,
    AlertClass.REFERENCE: 3,
}


def _wanted_classes(also_basis: bool) -> set[AlertClass]:
    wanted = {AlertClass.DEPEG}
    if also_basis:
        wanted |= {AlertClass.BASIS, AlertClass.FAMILY_BASIS, AlertClass.REFERENCE}
    return wanted


def format_scan_report(report: ScanReport, *, also_basis: bool = True) -> str:
    """One consolidated alert block for a scan (stdout + a single log record).

    Findings stay grouped by canonical_id. DEPEG and REFERENCE for the same
    venue/symbol appear together under that token, not as two top-level alarms.
    The structured findings in the JSON report are unchanged.
    """
    skip_ids = {str(x) for x in (getattr(report, "alert_skip_canonical_ids", None) or [])}
    eligible = [f for f in report.findings if f.alert_class in _wanted_classes(also_basis)]
    omitted = sorted({f.canonical_id for f in eligible if f.canonical_id in skip_ids})
    shown = [f for f in eligible if f.canonical_id not in skip_ids]
    when = report.scanned_at.strftime("%Y-%m-%d %H:%M:%S")
    tz = report.timezone
    lines: list[str] = [f"======== 扫描预警 {when} {tz} ========"]
    err_line = None
    if report.fetch_errors:
        venues = ", ".join(e.get("venue", "?") for e in report.fetch_errors)
        err_line = f"拉取失败 {len(report.fetch_errors)} 个场所: {venues}"
    skip_line = None
    if omitted:
        skip_line = f"已省略跳过名单代币 {len(omitted)} 个: " + ", ".join(omitted)

    if not shown:
        lines.append(f"报价 {report.quotes_used}/{report.quotes_in} 条可用  本轮无预警")
        if err_line:
            lines.append(err_line)
        if skip_line:
            lines.append(skip_line)
        lines.append("======== 本轮预警结束 ========")
        return "\n".join(lines)

    by_cid: dict[str, list[DepegFinding]] = defaultdict(list)
    for f in shown:
        by_cid[f.canonical_id].append(f)
    cids = sorted(by_cid, key=lambda c: max(x.deviation_bps for x in by_cid[c]), reverse=True)
    head = (
        f"报价 {report.quotes_used}/{report.quotes_in} 条可用  "
        f"预警代币 {len(cids)} 个（明细 {len(shown)} 条）"
    )
    if err_line:
        head = f"{head}  {err_line}"
    lines.append(head)
    if skip_line:
        lines.append(skip_line)
    lines.append("")

    for cid in cids:
        lines.append(f"【{cid}】")
        group = _group_members_from_findings(by_cid[cid])
        group_venues = {m.quote.venue for m in group}
        if group:
            lines.append("  本组对比价格:")
            for m in group:
                lines.append(_format_member_price(m, indent="    ", group_venues=group_venues))
        by_quote: dict[tuple[str, str, str], list[DepegFinding]] = defaultdict(list)
        for f in by_cid[cid]:
            q = f.outlier.quote
            by_quote[(q.venue, q.venue_symbol, q.market_type.value)].append(f)
        quote_keys = sorted(
            by_quote,
            key=lambda k: max(x.deviation_bps for x in by_quote[k]),
            reverse=True,
        )
        saw_cg = any(
            is_coingecko_quote(m.quote)
            or is_coingecko_quote(f.outlier.quote)
            or any(is_coingecko_quote(p.quote) for p in f.peers)
            for f in by_cid[cid]
            for m in (f.outlier,)
        )
        for key in quote_keys:
            items = by_quote[key]
            f0 = items[0]
            q = f0.outlier.quote
            price = f0.outlier.price_usd
            src_tag = _quote_source_tag(q)
            venue = _fill_display_venue(q, group_venues)
            lines.append(
                f"  {venue} {q.venue_symbol} {q.market_type.value}  ${price}  ({q.price_kind.value}{src_tag})"
            )
            items_sorted = sorted(
                items,
                key=lambda f: (_CLASS_ORDER.get(f.alert_class, 9), -f.deviation_bps),
            )
            for f in items_sorted:
                pct = f.deviation_ratio * Decimal(100)
                thresh_pct = f.threshold_bps / Decimal(100)
                lines.append(
                    f"    {f.alert_class.value.upper()}  偏离 {pct:.2f}%（阈值 {thresh_pct:.2f}%）  "
                    f"对照 {f.reference_label} ${f.reference_usd}"
                )
                if (
                    f.alert_class == AlertClass.REFERENCE
                    or is_coingecko_quote(q)
                    or any(is_coingecko_quote(p.quote) for p in f.peers)
                ):
                    saw_cg = True
        if saw_cg:
            lines.append(
                "      说明: 含非可交易填补价，"
                "已纳入同一组 10% DEPEG 对照"
            )
        lines.append("")

    lines.append("======== 本轮预警结束 ========")
    return "\n".join(lines)


def print_report(report: ScanReport, *, also_basis: bool = True) -> list[str]:
    """Write one consolidated alert block to stdout and the rotating log."""
    text = format_scan_report(report, also_basis=also_basis)
    echo(text)
    return [text]
