"""Product-line ticker restore for the name+price identity fallback.

Identify the product line first, then strip that line's prefix or suffix.
Do not globally strip r/X/B/G/R from every ticker. Wrapper strips apply
only to non-perpetual (non-swap) instruments; for swaps, the official
base after dropping the quote is the token name. Two swap exceptions are
kept: venue ``*STOCK`` suffixes (``AMDSTOCK`` → ``AMD``) and Kraken's
trailing lowercase ``x`` on equity perps (``AAPLx`` → ``AAPL``). Leverage,
inverse, and 1000x/k-prefix contracts are never reduced to an unlevered
underlying.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

from ..models import MarketType, VenueInstrument


def normalize_token_name(value: str | None) -> str:
    """Case-insensitive, trimmed name/ticker key. Internal whitespace collapsed."""
    return " ".join((value or "").strip().casefold().split())


# Real ETF tickers that would be wrongly cut if a trailing G were stripped.
GATE_TRAILING_G_DENYLIST = frozenset({"spyg", "voog", "gsg", "hdg"})

# Do not treat these levered / inverse products as their unlevered underlying.
LEVERED_ETF = frozenset({
    "tqqq", "sqqq", "qls", "qid", "qld",
    "soxl", "soxs", "tna", "tza", "upro", "spxu", "sso", "sds", "sh", "psq",
    "aapu", "aapd", "nvdx", "nvdt", "tsll", "tsls",
    "uvxy", "svxy", "vxx", "tvix",
})

# Metals, major cryptos, and other tickers that must stay intact (no r/X/B/G strip).
NO_STRIP_TICKERS = frozenset({
    "xau", "xag", "xpt", "xpd", "xaut", "xagusd",
    "xrp", "xlm", "xmr", "xtz", "xem", "xdc", "xec", "xyo", "xch", "xno",
    "xcn", "xpla", "xym", "xpr", "xvs", "xai", "xcad", "xprt", "xrd", "xvg",
    "xmx", "xyf", "xido", "xwc", "xep", "xht", "xdb", "xft", "xin",
    "ray", "rsr", "render", "rndr", "rune", "rose", "rvn", "rpl", "reef",
    "ren", "raca", "rad", "rare", "rsr", "req", "rbn", "rlc", "rmrk",
    "wbtc", "cbbtc", "tbtc", "sbtc", "hbtc", "ibtc",
    "doge", "link", "aave", "band", "comp", "dash", "gala", "gas", "gns",
    "usd", "usdt", "usdc", "dai", "fdusd", "usde",
})

_LEVERAGE_AFFIX = re.compile(
    r"(?:"
    r"^[1-5][ls]"           # 3LDOGE, 2LAAPL, CSOP-style prefix
    r"|[1-5][ls]$"          # DOGE3S, BTC5L, AAPL2L
    r"|^(?:1000|10000)[a-z]"
    r")",
    re.I,
)

_SHARE_CLASS = re.compile(r"^([a-z0-9]+)[-.]([a-z0-9])$")
_HEX_ADDR = re.compile(r"^0x[0-9a-f]{40,}$", re.I)


@dataclass(frozen=True)
class RestoredName:
    """Restored underlying ticker plus any optional product-line candidates."""

    primary: str
    candidates: frozenset[str]
    line: Optional[str] = None
    short_risky: bool = False
    # candidate -> line that produced it (raw / rstocks / ...)
    sources: frozenset[tuple[str, str]] = frozenset()

    def confident_for(self, name: str) -> bool:
        """True when `name` is the primary restored underlying (not only an optional strip)."""
        return bool(name) and name == self.primary


def looks_like_address(value: str | None) -> bool:
    raw = (value or "").strip()
    if not raw:
        return False
    if _HEX_ADDR.match(raw):
        return True
    compact = re.sub(r"[^a-z0-9]", "", raw.lower())
    # Pool / mint addresses are long; ordinary tickers are short.
    return len(compact) >= 32


def is_leverage_or_inverse(ticker: str | None) -> bool:
    n = normalize_token_name(ticker)
    n = n.replace("-", "").replace(".", "").replace(" ", "")
    if not n:
        return False
    return bool(_LEVERAGE_AFFIX.search(n))


def name_forms(ticker: str | None) -> set[str]:
    """Normalized forms, including hyphen/dot share-class compaction (BRK-B → brkb)."""
    n = normalize_token_name(ticker)
    if not n:
        return set()
    forms = {n}
    compact = n.replace("-", "").replace(".", "")
    if compact:
        forms.add(compact)
    m = _SHARE_CLASS.fullmatch(n)
    if m:
        forms.add(f"{m.group(1)}-{m.group(2)}")
        forms.add(f"{m.group(1)}.{m.group(2)}")
        forms.add(m.group(1) + m.group(2))
    return {f for f in forms if f}



def _is_swap(market_type: MarketType | str | None = None, inst: VenueInstrument | None = None) -> bool:
    """True when this listing is a perpetual/swap (not spot or other non-swap types)."""
    mt = market_type
    if mt is None and inst is not None:
        mt = getattr(inst, "market_type", None)
    if mt is None:
        return False
    if isinstance(mt, MarketType):
        return mt == MarketType.SWAP
    return str(mt).strip().lower() == "swap"


def _lettered_stem(stem: str | None) -> str:
    """Compact stem if it contains at least one letter; else empty (rejects ``4STOCK`` → ``4``)."""
    s = (stem or "").replace("-", "").replace(".", "")
    if not s or not any(ch.isalpha() for ch in s):
        return ""
    return s


def _issuer_text(inst: VenueInstrument | None) -> str:
    if inst is None:
        return ""
    parts = [
        getattr(inst, "issuer", None) or "",
        getattr(inst, "identity_source", None) or "",
        getattr(inst, "venue_symbol", None) or "",
    ]
    return " ".join(str(p) for p in parts).casefold()


def _hint(text: str, *needles: str) -> bool:
    return any(n in text for n in needles)


def restore_ticker(
    ticker: str | None,
    *,
    venue: str | None = None,
    inst: VenueInstrument | None = None,
    equity_ticker: str | None = None,
    issuer: str | None = None,
    market_type: MarketType | str | None = None,
) -> RestoredName:
    """Restore one venue ticker to an underlying U plus optional strip candidates.

    Product-line wrapper strips (rStocks, leading/trailing xStock, bStocks,
    Gate trailing G, Reality) apply only to non-swap instruments. For
    perpetuals, the official base after dropping the quote is the token
    name, except ``*STOCK`` suffixes and Kraken's trailing lowercase ``x``
    on equity perps (``AAPLx`` → ``aapl``; all-caps ``AVAX`` stays intact).
    """
    venue_l = (venue or (getattr(inst, "venue", None) if inst is not None else "") or "").lower()
    equity = normalize_token_name(equity_ticker if equity_ticker is not None else (getattr(inst, "equity_ticker", None) if inst is not None else None))
    issuer_txt = (issuer or "").casefold() or _issuer_text(inst)
    is_swap = _is_swap(market_type, inst)

    raw = normalize_token_name(ticker)
    if not raw or looks_like_address(ticker):
        return RestoredName(primary="", candidates=frozenset(), line=None)

    forms = name_forms(raw)
    # Prefer the compacted share-class form as the raw identity when punctuation was present.
    raw_primary = raw.replace("-", "").replace(".", "") if ("-" in raw or "." in raw) else raw
    sources: dict[str, str] = {f: "raw" for f in forms}
    sources[raw_primary] = "raw"

    if is_leverage_or_inverse(raw) or raw_primary in LEVERED_ETF or raw in LEVERED_ETF:
        cands = set(forms)
        if equity:
            cands |= name_forms(equity)
        return RestoredName(
            primary=raw_primary or raw,
            candidates=frozenset(c for c in cands if c),
            line="leverage",
            sources=frozenset(sources.items()),
        )

    if raw_primary in NO_STRIP_TICKERS or raw in NO_STRIP_TICKERS:
        cands = set(forms)
        if equity:
            cands |= name_forms(equity)
        return RestoredName(
            primary=raw_primary or raw,
            candidates=frozenset(c for c in cands if c),
            line="naked",
            sources=frozenset(sources.items()),
        )

    confident_u: Optional[str] = None
    line: Optional[str] = None
    short_risky = False
    optional: dict[str, str] = {}

    def add_optional(u: str, why: str) -> None:
        if not u or u == raw_primary:
            return
        for form in name_forms(u):
            optional.setdefault(form, why)

    # Venue *STOCK suffix is distinctive enough to apply on spots and swaps
    # (Bitget/Bybit AMDSTOCK→AMD, CSTOCK→C, DASHSTOCK→DASH). Leave 4STOCK
    # intact: the remainder would be a digit with no letters.
    if raw.endswith("stock") and len(raw) > 5:
        stem = raw[: -len("stock")]
        compact = _lettered_stem(stem)
        if compact:
            confident_u = compact
            line = "stock_suffix"
            for form in name_forms(stem):
                sources[form] = "stock_suffix"

    def remainder_ok(stem: str) -> bool:
        s = (stem or "").replace("-", "").replace(".", "")
        if not s or s in NO_STRIP_TICKERS:
            return False
        # A levered ETF as the *result* of a strip is desired (TQQQX→TQQQ).
        # Do not allow a remainder that is itself a 3L/1000x-style contract.
        if is_leverage_or_inverse(s):
            return False
        return True

    # Kraken equity perps use a trailing lowercase x (AAPLx, SPCXx, OPENAIx).
    # Do not strip all-caps trailing X on perps (AVAX, SNX, TRX, STX, ...).
    if is_swap and confident_u is None and venue_l == "kraken":
        original = (ticker or "").strip()
        if len(original) > 1 and original[-1] == "x":
            stem_n = normalize_token_name(original[:-1])
            compact = _lettered_stem(stem_n)
            if compact and not is_leverage_or_inverse(compact):
                confident_u = compact
                line = "kraken_x"
                for form in name_forms(stem_n):
                    sources[form] = "kraken_x"

    if is_swap:
        # Do not peel r / leading-X / trailing-X / trailing-B / trailing-G /
        # Reality wrappers off swap tickers, and do not add those as optional
        # candidates. Share-class forms, *STOCK, and Kraken trailing-x remain.
        if equity:
            for form in name_forms(equity):
                sources.setdefault(form, "equity_ticker")
        primary = confident_u or raw_primary or raw
        candidates = set(forms) | {primary}
        if equity:
            candidates |= name_forms(equity)
        sources.setdefault(primary, line or "raw")
        return RestoredName(
            primary=primary,
            candidates=frozenset(c for c in candidates if c),
            line=line or ("naked" if primary == raw_primary else line),
            short_risky=False,
            sources=frozenset(sources.items()),
        )

    # Bitget rStocks: drop one leading r (rAAPL→AAPL). Do not also drop trailing B
    # unless the listing is independently on the bStocks line.
    if raw.startswith("r") and len(raw) > 1 and remainder_ok(raw[1:]):
        stem = raw[1:]
        r_hint = venue_l == "bitget" or _hint(issuer_txt, "rstocks", "r-stock", "r stock") or (equity and equity in name_forms(stem))
        if r_hint:
            if confident_u is None:
                confident_u = stem.replace("-", "").replace(".", "") or stem
                line = "rstocks"
            for form in name_forms(stem):
                sources[form] = "rstocks"
        else:
            # Reality / leading-R, or an unclear leading r: optional unless metadata says so.
            reality = _hint(issuer_txt, "reality") or (equity and equity in name_forms(stem))
            if reality and confident_u is None:
                confident_u = stem.replace("-", "").replace(".", "") or stem
                line = "reality"
                for form in name_forms(stem):
                    sources[form] = "reality"
            else:
                add_optional(stem, "reality" if not r_hint else "rstocks")

    # OKX xStocks: drop a leading X (XAAPL→AAPL). XV→V is short_risky.
    if raw.startswith("x") and len(raw) > 1 and remainder_ok(raw[1:]):
        stem = raw[1:]
        x_hint = venue_l == "okx" or _hint(issuer_txt, "xstock", "x-stock", "x stocks") or (equity and equity in name_forms(stem))
        risky = len(stem.replace("-", "").replace(".", "")) <= 1
        if x_hint and not risky:
            if confident_u is None:
                confident_u = stem.replace("-", "").replace(".", "") or stem
                line = "xstocks_leading"
            for form in name_forms(stem):
                sources[form] = "xstocks_leading"
        else:
            add_optional(stem, "xstocks_leading")
            if risky:
                short_risky = True

    share_class = bool(_SHARE_CLASS.fullmatch(raw))

    # xStock suffix line: drop trailing X (TQQQX→TQQQ). Never then strip TQQQ to QQQ.
    if (not share_class) and raw.endswith("x") and len(raw) > 1 and remainder_ok(raw[:-1]):
        stem = raw[:-1]
        x_hint = _hint(issuer_txt, "xstock", "x-stock") or (equity and equity in name_forms(stem)) or venue_l in {"gate", "okx"}
        if stem.replace("-", "").replace(".", "") in LEVERED_ETF:
            # TQQQX → TQQQ is desired; mark confident.
            x_hint = True
        if x_hint:
            if confident_u is None:
                confident_u = stem.replace("-", "").replace(".", "") or stem
                line = "xstock_suffix"
            for form in name_forms(stem):
                sources[form] = "xstock_suffix"
        else:
            add_optional(stem, "xstock_suffix")

    # bStocks / trailing-B tokenized stocks: drop trailing B (AAPLB→AAPL) only on that line.
    if (not share_class) and raw.endswith("b") and len(raw) > 1 and remainder_ok(raw[:-1]) and raw_primary not in NO_STRIP_TICKERS:
        stem = raw[:-1]
        b_hint = _hint(issuer_txt, "bstock", "b-stock", "b stocks") or (equity and equity in name_forms(stem))
        if b_hint:
            if confident_u is None:
                confident_u = stem.replace("-", "").replace(".", "") or stem
                line = "bstocks"
            for form in name_forms(stem):
                sources[form] = "bstocks"
        else:
            add_optional(stem, "bstocks")

    # Gate tokenized trailing G, except the ETF denylist (SPYG, VOOG, GSG, HDG).
    if (not share_class) and raw.endswith("g") and len(raw) > 1 and raw_primary not in GATE_TRAILING_G_DENYLIST and raw not in GATE_TRAILING_G_DENYLIST:
        stem = raw[:-1]
        if remainder_ok(stem) and stem.replace("-", "").replace(".", "") not in GATE_TRAILING_G_DENYLIST:
            g_hint = venue_l == "gate" or _hint(issuer_txt, "gstock", "gate tokenized") or (equity and equity in name_forms(stem))
            if g_hint:
                if confident_u is None:
                    confident_u = stem.replace("-", "").replace(".", "") or stem
                    line = "gate_g"
                for form in name_forms(stem):
                    sources[form] = "gate_g"
            else:
                add_optional(stem, "gate_g")

    # If equity_ticker already names the underlying, prefer it when it agrees with a strip.
    if equity:
        for form in name_forms(equity):
            sources.setdefault(form, "equity_ticker")
        eq_primary = equity.replace("-", "").replace(".", "") or equity
        if confident_u is None and eq_primary != raw_primary:
            # Only lift equity to primary when a strip produced the same U (or equity looks like a ticker).
            if eq_primary in optional or eq_primary in sources:
                confident_u = eq_primary
                line = line or "equity_ticker"

    primary = confident_u or raw_primary or raw
    candidates = set(forms) | set(optional) | {primary}
    if equity:
        candidates |= name_forms(equity)
    for form, why in optional.items():
        sources.setdefault(form, why)
    sources.setdefault(primary, line or "raw")

    if short_risky and primary and len(primary) <= 1:
        # Primary itself is the short leftover of a leading-X strip — keep it risky.
        pass

    return RestoredName(
        primary=primary,
        candidates=frozenset(c for c in candidates if c),
        line=line or ("naked" if primary == raw_primary else line),
        short_risky=short_risky,
        sources=frozenset(sources.items()),
    )


def restore_instrument(inst: VenueInstrument) -> RestoredName:
    """Union of restores from base_native and equity_ticker. Empty if no usable name."""
    base = inst.base_native or ""
    equity = inst.equity_ticker or ""
    parts: list[RestoredName] = []
    if base and not looks_like_address(base):
        parts.append(restore_ticker(base, venue=inst.venue, inst=inst, equity_ticker=equity or None))
    if equity and not looks_like_address(equity) and normalize_token_name(equity) != normalize_token_name(base):
        parts.append(restore_ticker(equity, venue=inst.venue, inst=inst))
    usable = [p for p in parts if p.primary or p.candidates]
    if not usable:
        return RestoredName(primary="", candidates=frozenset())
    if len(usable) == 1:
        return usable[0]
    # Prefer a confident non-raw line from base; keep all candidates.
    primary = next((p.primary for p in usable if p.line and p.line not in {"naked", "raw", "leverage"}), None)
    primary = primary or usable[0].primary
    cands: set[str] = set()
    sources: set[tuple[str, str]] = set()
    line = usable[0].line
    short_risky = False
    for p in usable:
        cands |= set(p.candidates)
        sources |= set(p.sources)
        short_risky = short_risky or p.short_risky
        if p.line and p.line not in {"naked", "raw", "leverage"}:
            line = p.line
    return RestoredName(
        primary=primary,
        candidates=frozenset(c for c in cands if c),
        line=line,
        short_risky=short_risky,
        sources=frozenset(sources),
    )


def ticker_like_text(value: str | None) -> bool:
    n = normalize_token_name(value)
    if not n or looks_like_address(value) or " " in n:
        return False
    if len(n) > 24:
        return False
    return any(ch.isalpha() for ch in n)


def restore_canonical_keys(
    aliases: Iterable[str | None],
    *,
    equity_ticker: str | None = None,
    display_name: str | None = None,
    canonical_suffix: str | None = None,
    mapped_bases: Iterable[tuple] = (),
) -> set[str]:
    """Restored keys for an existing canonical: aliases, equity ticker, ticker-like names, mapped bases.

    ``mapped_bases`` items are ``(base, venue)`` or ``(base, venue, market_type)``.
    Market type is required for mapped swap bases so wrapper strips are not
    applied to perpetual tickers.
    """
    keys: set[str] = set()

    def add_ticker(raw: str | None, venue: str | None = None, market_type: MarketType | str | None = None) -> None:
        if not raw or looks_like_address(raw):
            return
        if not ticker_like_text(raw) and " " in (raw or ""):
            return
        # Skip hyphenated CoinGecko slugs like tqqq-xstock (not a venue ticker / share class).
        n = normalize_token_name(raw)
        if "-" in n and not _SHARE_CLASS.fullmatch(n) and not n.endswith("-b") and len(n.split("-")[-1]) > 1:
            keys.update(name_forms(n))
            # still try trailing-xstock / -x-stock style
            for suf in ("-xstock", "-x-stock", "-rstocks", "-bstock"):
                if n.endswith(suf):
                    stem = n[: -len(suf)]
                    keys.update(name_forms(stem))
            return
        restored = restore_ticker(raw, venue=venue, equity_ticker=equity_ticker, market_type=market_type)
        keys.update(restored.candidates)
        if restored.primary:
            keys.add(restored.primary)

    for a in aliases or []:
        add_ticker(a)
    add_ticker(equity_ticker)
    if ticker_like_text(display_name):
        add_ticker(display_name)
    if ticker_like_text(canonical_suffix):
        add_ticker(canonical_suffix)
    for item in mapped_bases or []:
        if not item:
            continue
        base = item[0]
        venue = item[1] if len(item) > 1 else None
        mt = item[2] if len(item) > 2 else None
        add_ticker(base, venue=venue, market_type=mt)
    return {k for k in keys if k}
