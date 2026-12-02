"""Load YAML config. Paths are resolved relative to the config file."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

DEFAULT_TZ = "Asia/Hong_Kong"

# Official public hosts only. Never invent unofficial mirrors.
# Citations live in README and each adapter's module docstring.
BINANCE_SPOT_OFFICIAL_BASES = (
    "https://api.binance.com",
    "https://data-api.binance.vision",  # official market-data-only host
)
BINANCE_USD_M_FUTURES_OFFICIAL_BASES = (
    "https://fapi.binance.com",
)
GATE_OFFICIAL_BASES = (
    "https://api.gateio.ws",
)
BITGET_OFFICIAL_BASES = (
    "https://api.bitget.com",
)
BYBIT_OFFICIAL_BASES = (
    "https://api.bybit.com",
    "https://api.bytick.com",  # official second mainnet host, Bybit V5 guide
)
KRAKEN_SPOT_OFFICIAL_BASES = (
    "https://api.kraken.com",
)
KRAKEN_FUTURES_OFFICIAL_BASES = (
    "https://futures.kraken.com",
)
OKX_OFFICIAL_BASES = (
    "https://www.okx.com",
)
HYPERLIQUID_OFFICIAL_BASES = (
    "https://api.hyperliquid.xyz",
)
ASTER_OFFICIAL_BASES = (
    "https://fapi.asterdex.com",
)
LIGHTER_OFFICIAL_BASES = (
    "https://mainnet.zklighter.elliot.ai",
)
RAYDIUM_OFFICIAL_BASES = (
    "https://api-v3.raydium.io",
)
DEXSCREENER_OFFICIAL_BASES = (
    "https://api.dexscreener.com",
)
CURVE_OFFICIAL_BASES = (
    "https://prices.curve.finance",
)
COINGECKO_DEMO_BASE = "https://api.coingecko.com/api/v3"
COINGECKO_PRO_BASE = "https://pro-api.coingecko.com/api/v3"
CMC_PRO_BASE = "https://pro-api.coinmarketcap.com"
COINPAPRIKA_BASE = "https://api.coinpaprika.com/v1"

CEX_VENUES = ("binance", "gate", "bitget", "bybit", "kraken", "okx")
PERP_DEX_VENUES = ("hyperliquid", "aster", "lighter")
ONCHAIN_VENUES = ("uniswap", "raydium", "curve", "pancakeswap")
ALL_VENUES = CEX_VENUES + PERP_DEX_VENUES + ONCHAIN_VENUES
DEFAULT_STABLECOIN_TICKERS = (
    "USDE", "DAI", "USDS", "RLUSD", "USDG", "USD1", "PYUSD",
    "U", "USDF", "USDD", "USDGO", "USD0", "FDUSD",
)


def _table_market_types(value) -> list[str]:
    """Drop dated futures from venue market_types; table build is spot/swap/equity only."""
    out = []
    for x in _as_list(value):
        name = str(x).strip().lower()
        if name in {"future", "futures"}:
            continue
        if name:
            out.append(str(x))
    return out


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def load_dotenv(path: str | Path | None = None) -> None:
    """Load a local .env into os.environ without overwriting existing vars. No extra dep."""
    candidates = []
    if path:
        candidates.append(Path(path))
    # project root (parent of this package)
    candidates.append(Path(__file__).resolve().parents[1] / ".env")
    candidates.append(Path.cwd() / ".env")
    seen = set()
    for p in candidates:
        p = p.resolve()
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, _, v = s.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def env_proxy(venue: str | None = None) -> Optional[str]:
    """Per-venue proxy first, then HTTPS/SOCKS/ALL/HTTP proxy env vars.

    Accepted schemes: http://, https://, socks5://, socks5h://, socks4://.
    socks5h lets the proxy resolve DNS (recommended).
    """
    if venue:
        key = venue.upper()
        for name in (f"{key}_HTTPS_PROXY", f"{key}_SOCKS_PROXY", f"{key}_HTTP_PROXY"):
            if os.environ.get(name):
                return os.environ[name]
    return (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("SOCKS_PROXY")
        or os.environ.get("socks_proxy")
        or os.environ.get("ALL_PROXY")
        or os.environ.get("all_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or None
    )


def env_relay() -> tuple[Optional[str], Optional[str], str]:
    url = os.environ.get("DEPEG_RELAY_URL") or os.environ.get("RELAY_URL") or None
    token = os.environ.get("DEPEG_RELAY_TOKEN") or os.environ.get("RELAY_TOKEN") or None
    mode = (os.environ.get("DEPEG_RELAY_MODE") or "fallback").lower()
    return url, token, mode


@dataclass
class VenueConfig:
    name: str
    enabled: bool = True
    market_types: list[str] = field(default_factory=lambda: ["spot"])
    symbols: list[str] = field(default_factory=list)  # empty = mapping-table universe
    base_urls: list[str] = field(default_factory=list)
    futures_base_urls: list[str] = field(default_factory=list)
    https_proxy: Optional[str] = None
    # USD-M / fapi only. Spot must stay direct (data-api.binance.vision / existing fallback).
    futures_https_proxy: Optional[str] = None
    timeout_seconds: float = 20.0
    relay_url: Optional[str] = None
    relay_token: Optional[str] = None
    relay_mode: str = "fallback"
    extra: dict[str, Any] = field(default_factory=dict)



def load_alert_skip_canonical_ids(path: str | Path | None) -> frozenset[str]:
    """Load alert-skip canonical ids from an editable YAML/JSON file.

    Only ``canonical_id`` and ``coingecko_id`` are used for matching.
    Bare tickers (INIT, ACE, …) and ``aliases`` are ignored so a colliding
    symbol cannot skip the wrong asset. A bare string entry is accepted only
    when it is already a canonical id (``asset:…``) or a CoinGecko-style id
    (lowercase, hyphenated); uppercase tickers are ignored.
    """
    if path is None or str(path).strip() in {"", "."}:
        return frozenset()
    pth = Path(path)
    if not pth.is_file():
        return frozenset()
    raw_text = pth.read_text(encoding="utf-8")
    if pth.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(raw_text) or {}
    else:
        data = json.loads(raw_text) if raw_text.strip() else {}
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data.get("items") or data.get("tokens") or []
    else:
        return frozenset()
    ids: set[str] = set()
    for item in items:
        if isinstance(item, str):
            s = item.strip()
            if s.startswith("asset:"):
                ids.add(s)
            elif s and s == s.lower() and " " not in s and any(c.isalpha() for c in s) and s.replace("-", "").replace("_", "").isalnum():
                ids.add(s if s.startswith("asset:") else f"asset:{s}")
            continue
        if not isinstance(item, dict):
            continue
        cid = str(item.get("canonical_id") or "").strip()
        cg = str(item.get("coingecko_id") or "").strip()
        if cid:
            ids.add(cid)
        if cg:
            ids.add(cg if cg.startswith("asset:") else f"asset:{cg}")
    return frozenset(ids)


def resolve_alert_skip_ids(cfg: "AppConfig") -> frozenset[str]:
    """Prefer a live reload of the skip-list file; fall back to the configured set."""
    from_file = load_alert_skip_canonical_ids(getattr(cfg, "alert_skip_list_path", None))
    if from_file:
        return from_file
    return frozenset(getattr(cfg, "alert_skip_canonical_ids", None) or ())


@dataclass
class AppConfig:
    timezone: str = DEFAULT_TZ
    scan_interval_seconds: int = 900
    stale_after_seconds: int = 180  # ignored: scan no longer drops quotes by quote time
    min_quote_volume_24h_usd: float = 0.0  # per-quote thin filter; 0 = off (admission uses total floor)
    min_liquidity_usd: float = 20_000.0
    default_threshold_bps: float = 1000.0  # 10%
    thresholds_bps: dict[str, float] = field(default_factory=dict)
    compare_spot_vs_perp: bool = False  # deprecated/ignored: comparison is always unified
    compare_family: bool = False
    include_aggregate_as_reference: bool = False
    volume_floor_usd: float = 500_000.0  # CEX/perp per-pair 30-day average daily USD volume floor
    volume_window_days: int = 30
    volume_history_prefilter_24h_usd: float = 50_000.0  # skip 30d fetch for new tokens with tiny 24h
    # On-chain subset (uniswap/raydium/curve/pancakeswap) — independent of CEX/perp 30d/$500k.
    onchain_volume_floor_usd: float = 50_000.0  # 10d average daily USD volume, strictly greater than
    onchain_volume_window_days: int = 10
    onchain_allowed_chains: list[str] = field(default_factory=lambda: ["ethereum", "solana", "bsc"])
    onchain_allowed_quotes: list[str] = field(default_factory=lambda: ["USDT", "USDC"])
    # Independent of the general on-chain 10d / $50k subset floor.
    onchain_stocks_volume_floor_usd: float = 10_000.0  # stock product-line 10d avg, strictly greater than
    onchain_stocks_window_days: int = 10
    stable_quotes: list[str] = field(default_factory=lambda: ["USDT", "USDC", "USD", "FDUSD", "USDE", "DAI"])
    tokens_csv: Path = Path("data/tokens.csv")
    mappings_csv: Path = Path("data/mappings.csv")
    contracts_csv: Path = Path("data/contracts.csv")
    review_path: Path = Path("data/review_queue.json")
    meme_denylist_path: Path = Path("fixtures/meme_denylist.json")
    ticker_allowlist_path: Path = Path("fixtures/ticker_allowlist.json")
    name_price_threshold_bps: float = 500.0  # mapping name+price fallback: 5% vs group median
    cache_dir: Path = Path("cache/update-mappings")  # update-mappings fetch snapshots
    alert_skip_list_path: Path = Path("fixtures/alert_skip_list.yaml")
    alert_skip_canonical_ids: frozenset[str] = field(default_factory=frozenset)
    output_dir: Path = Path("data")
    venues: dict[str, VenueConfig] = field(default_factory=dict)
    fetch_concurrency: int = 6
    universe_ttl_seconds: int = 600
    retry_count: int = 2
    relay_url: Optional[str] = None
    relay_token: Optional[str] = None
    relay_mode: str = "fallback"
    coingecko_enabled: bool = False
    coingecko_fallback: bool = False  # retired: no longer fills scan/fetch prices
    coingecko_base: str = COINGECKO_DEMO_BASE
    cmc_enabled: bool = True  # mapping identity; requires CMC_PRO_API_KEY (or aliases)
    cmc_base: str = CMC_PRO_BASE
    paprika_enabled: bool = True  # mapping identity; official keyless public API
    paprika_base: str = COINPAPRIKA_BASE
    stablecoin_monitor: "StablecoinMonitorConfig" = field(default_factory=lambda: StablecoinMonitorConfig())
    webhook_url: str = ""
    webhook_secret_file: Optional[Path] = None
    webhook_timeout_seconds: float = 15.0
    webhook_https_proxy: str = ""
    email_host: str = ""
    email_port: int = 465
    email_user: str = ""
    email_sender: str = ""
    email_password_file: Optional[Path] = None
    email_recipient: str = "liaozhijie3@outlook.com"
    email_retry_times: int = 3
    email_retry_sleep_seconds: float = 2.0
    alerted_ledger_path: Path = Path("data/alerted.yaml")
    raw: dict[str, Any] = field(default_factory=dict)

    def threshold_for(self, canonical_id: str) -> float:
        return float(self.thresholds_bps.get(canonical_id, self.default_threshold_bps))

    def enabled_venues(self) -> list[VenueConfig]:
        return [v for v in self.venues.values() if v.enabled]


@dataclass
class StablecoinMonitorConfig:
    """Dedicated stablecoin depeg monitor (independent of the token table)."""

    enabled: bool = True
    tickers: list[str] = field(default_factory=lambda: list(DEFAULT_STABLECOIN_TICKERS))
    cex_venues: list[str] = field(default_factory=lambda: list(CEX_VENUES))
    quotes: list[str] = field(default_factory=lambda: ["USDT", "USDC", "USD"])
    average_daily_volume_usd: float = 50_000.0
    window_days: int = 10
    peg_threshold_bps: float = 500.0  # 5% from $1; alert if price < 0.95 or > 1.05
    relative_threshold_bps: Optional[float] = None  # None = use depeg.default_threshold_bps (10%)
    onchain_venues: list[str] = field(default_factory=lambda: list(ONCHAIN_VENUES))
    onchain_chains: list[str] = field(default_factory=list)  # empty = use onchain.allowed_chains
    onchain_quotes: list[str] = field(default_factory=list)  # empty = use onchain.allowed_quotes
    assets: dict[str, Any] = field(default_factory=dict)


def _default_bases(name: str) -> tuple[list[str], list[str]]:
    mapping = {
        "binance": (list(BINANCE_SPOT_OFFICIAL_BASES), list(BINANCE_USD_M_FUTURES_OFFICIAL_BASES)),
        "gate": (list(GATE_OFFICIAL_BASES), list(GATE_OFFICIAL_BASES)),
        "bitget": (list(BITGET_OFFICIAL_BASES), list(BITGET_OFFICIAL_BASES)),
        "bybit": (list(BYBIT_OFFICIAL_BASES), list(BYBIT_OFFICIAL_BASES)),
        "kraken": (list(KRAKEN_SPOT_OFFICIAL_BASES), list(KRAKEN_FUTURES_OFFICIAL_BASES)),
        "okx": (list(OKX_OFFICIAL_BASES), list(OKX_OFFICIAL_BASES)),
        "hyperliquid": (list(HYPERLIQUID_OFFICIAL_BASES), []),
        "aster": (list(ASTER_OFFICIAL_BASES), list(ASTER_OFFICIAL_BASES)),
        "lighter": (list(LIGHTER_OFFICIAL_BASES), []),
        "uniswap": (list(DEXSCREENER_OFFICIAL_BASES), []),
        "raydium": (list(RAYDIUM_OFFICIAL_BASES), []),
        "curve": (list(CURVE_OFFICIAL_BASES), []),
        "pancakeswap": (list(DEXSCREENER_OFFICIAL_BASES), []),
    }
    return mapping.get(name, ([], []))



def _load_stablecoin_monitor(raw: dict[str, Any] | None) -> StablecoinMonitorConfig:
    raw = raw or {}
    tickers = [
        str(x).strip().upper()
        for x in (raw.get("tickers") or DEFAULT_STABLECOIN_TICKERS)
        if str(x).strip()
    ] or list(DEFAULT_STABLECOIN_TICKERS)
    cex = [
        str(x).strip().lower()
        for x in (raw.get("cex_venues") or raw.get("venues") or CEX_VENUES)
        if str(x).strip().lower() in CEX_VENUES
    ] or list(CEX_VENUES)
    quotes = [
        str(x).strip().upper()
        for x in (raw.get("quotes") or ["USDT", "USDC", "USD"])
        if str(x).strip()
    ] or ["USDT", "USDC", "USD"]
    onchain_venues = [
        str(x).strip().lower()
        for x in (raw.get("onchain_venues") or ONCHAIN_VENUES)
        if str(x).strip().lower() in ONCHAIN_VENUES
    ] or list(ONCHAIN_VENUES)
    onchain_chains = [
        str(x).strip().lower()
        for x in (raw.get("onchain_chains") or [])
        if str(x).strip().lower() in {"ethereum", "solana", "bsc"}
    ]
    onchain_quotes = [str(x).strip().upper() for x in (raw.get("onchain_quotes") or []) if str(x).strip()]
    rel = raw.get("relative_threshold_bps")
    return StablecoinMonitorConfig(
        enabled=bool(raw.get("enabled", True)),
        tickers=tickers,
        cex_venues=cex,
        quotes=quotes,
        average_daily_volume_usd=float(raw.get("average_daily_volume_usd") or raw.get("volume_floor_usd") or 50_000),
        window_days=int(raw.get("window_days") or 10),
        peg_threshold_bps=float(raw.get("peg_threshold_bps") or 500),
        relative_threshold_bps=float(rel) if rel is not None and str(rel) != "" else None,
        onchain_venues=onchain_venues,
        onchain_chains=onchain_chains,
        onchain_quotes=onchain_quotes,
        assets=dict(raw.get("assets") or {}),
    )


def load_config(path: str | Path) -> AppConfig:
    cfg_path = Path(path).expanduser().resolve()
    load_dotenv(cfg_path.parent / ".env")
    with cfg_path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Config must be a mapping: {cfg_path}")
    base_dir = cfg_path.parent
    quotes = raw.get("quotes") or {}
    depeg = raw.get("depeg") or {}
    mapping = raw.get("mapping") or {}
    filt = raw.get("volume_filter") or raw.get("admission") or {}
    fetch = raw.get("fetch") or {}
    relay_cfg = raw.get("relay") or {}
    env_url, env_token, env_mode = env_relay()
    relay_url = (relay_cfg.get("url") or env_url or None)
    if relay_url:
        relay_url = str(relay_url).rstrip("/")
    relay_token = relay_cfg.get("token") or env_token
    relay_mode = str(relay_cfg.get("mode") or env_mode or "fallback").lower()
    gecko = raw.get("coingecko") or {}
    cmc = raw.get("coinmarketcap") or {}
    paprika = raw.get("coinpaprika") or {}

    venues: dict[str, VenueConfig] = {}
    for name, item in (raw.get("venues") or {}).items():
        item = item or {}
        proxy = item.get("https_proxy") or item.get("socks_proxy") or env_proxy(name)
        fut_proxy = item.get("futures_https_proxy") or os.environ.get(f"{str(name).upper()}_FUTURES_HTTPS_PROXY")
        v_relay = item.get("relay_url") or relay_url
        v_token = item.get("relay_token") or relay_token
        v_mode = str(item.get("relay_mode") or relay_mode or "fallback").lower()
        venues[name] = VenueConfig(
            name=name,
            enabled=bool(item.get("enabled", True)),
            market_types=_table_market_types(item.get("market_types") or item.get("types") or ["spot"]),
            symbols=[str(x) for x in _as_list(item.get("symbols"))],
            base_urls=[str(x).rstrip("/") for x in _as_list(item.get("base_urls"))],
            futures_base_urls=[str(x).rstrip("/") for x in _as_list(item.get("futures_base_urls"))],
            https_proxy=proxy,
            futures_https_proxy=str(fut_proxy) if fut_proxy else None,
            timeout_seconds=float(item.get("timeout_seconds") or 20),
            relay_url=str(v_relay).rstrip("/") if v_relay else None,
            relay_token=str(v_token) if v_token else None,
            relay_mode=v_mode,
            extra={k: v for k, v in item.items() if k not in {
                "enabled", "market_types", "types", "symbols", "base_urls",
                "futures_base_urls", "https_proxy", "socks_proxy", "futures_https_proxy",
                "timeout_seconds",
                "relay_url", "relay_token", "relay_mode",
            }},
        )

    for name, venue in venues.items():
        defaults, fut_defaults = _default_bases(name)
        if not venue.base_urls:
            venue.base_urls = defaults
        if not venue.futures_base_urls:
            venue.futures_base_urls = fut_defaults

    def rel(p: Any, default: str) -> Path:
        path_obj = Path(str(p or default))
        if not path_obj.is_absolute():
            path_obj = (base_dir / path_obj).resolve()
        return path_obj

    return AppConfig(
        timezone=str(raw.get("timezone") or DEFAULT_TZ),
        scan_interval_seconds=int(raw.get("scan_interval_seconds") or 900),
        stale_after_seconds=int(quotes.get("stale_after_seconds") or 180),
        min_quote_volume_24h_usd=float(quotes.get("min_volume_24h_usd") or 0),
        min_liquidity_usd=float(quotes.get("min_liquidity_usd") or 20_000),
        default_threshold_bps=float(depeg.get("default_threshold_bps") or 1000),
        thresholds_bps={str(k): float(v) for k, v in (depeg.get("thresholds_bps") or {}).items()},
        compare_spot_vs_perp=bool(depeg.get("compare_spot_vs_perp", False)),
        compare_family=bool(depeg.get("compare_family", False)),
        include_aggregate_as_reference=bool(depeg.get("include_aggregate_as_reference", False)),
        volume_floor_usd=float(
            filt.get("average_daily_volume_usd")
            or filt.get("volume_floor_usd")
            or 500_000
        ),
        volume_window_days=int(filt.get("window_days") or filt.get("volume_window_days") or 30),
        volume_history_prefilter_24h_usd=float(filt.get("history_prefilter_24h_usd") or 50_000),
        stable_quotes=[str(x).upper() for x in (quotes.get("stable_quotes") or ["USDT", "USDC", "USD", "FDUSD", "USDE", "DAI"])],
        tokens_csv=rel(mapping.get("tokens_csv"), "data/tokens.csv"),
        mappings_csv=rel(mapping.get("mappings_csv"), "data/mappings.csv"),
        contracts_csv=rel(mapping.get("contracts_csv"), "data/contracts.csv"),
        review_path=rel(mapping.get("review_path"), "data/review_queue.json"),
        meme_denylist_path=rel(mapping.get("meme_denylist_path"), "fixtures/meme_denylist.json"),
        ticker_allowlist_path=rel(mapping.get("ticker_allowlist_path"), "fixtures/ticker_allowlist.json"),
        name_price_threshold_bps=float(
            mapping["name_price_threshold_bps"]
            if mapping.get("name_price_threshold_bps") is not None and str(mapping.get("name_price_threshold_bps")) != ""
            else 500
        ),
        cache_dir=rel(mapping.get("cache_dir"), "cache/update-mappings"),
        alert_skip_list_path=rel(
            depeg.get("alert_skip_list") or mapping.get("alert_skip_list_path"),
            "fixtures/alert_skip_list.yaml",
        ),
        output_dir=rel(raw.get("output_dir"), "data"),
        venues=venues,
        fetch_concurrency=int(fetch.get("concurrency") or 6),
        universe_ttl_seconds=int(fetch.get("universe_ttl_seconds") or 600),
        retry_count=int(fetch.get("retry_count") or 2),
        relay_url=relay_url,
        relay_token=str(relay_token) if relay_token else None,
        relay_mode=relay_mode,
        coingecko_enabled=bool(gecko.get("enabled", False)),
        coingecko_fallback=bool(gecko.get("fallback", False)),
        coingecko_base=str(gecko.get("base_url") or COINGECKO_DEMO_BASE).rstrip("/"),
        cmc_enabled=bool(cmc.get("enabled", True)),
        cmc_base=str(cmc.get("base_url") or CMC_PRO_BASE).rstrip("/"),
        paprika_enabled=bool(paprika.get("enabled", True)),
        paprika_base=str(paprika.get("base_url") or COINPAPRIKA_BASE).rstrip("/"),
        onchain_volume_floor_usd=float(
            (raw.get("onchain") or {}).get("average_daily_volume_usd")
            or (raw.get("onchain") or {}).get("volume_floor_usd")
            or 50_000
        ),
        onchain_volume_window_days=int(
            (raw.get("onchain") or {}).get("window_days")
            or (raw.get("onchain") or {}).get("volume_window_days")
            or 10
        ),
        onchain_allowed_chains=[
            str(x).strip().lower()
            for x in ((raw.get("onchain") or {}).get("allowed_chains") or ["ethereum", "solana", "bsc"])
            if str(x).strip().lower() in {"ethereum", "solana", "bsc"}
        ] or ["ethereum", "solana", "bsc"],
        onchain_allowed_quotes=[
            str(x).strip().upper()
            for x in ((raw.get("onchain") or {}).get("allowed_quotes") or ["USDT", "USDC"])
        ],
        onchain_stocks_volume_floor_usd=float(
            ((raw.get("onchain_stocks") or {}).get("average_daily_volume_usd"))
            or ((raw.get("onchain_stocks") or {}).get("volume_floor_usd"))
            or 10_000
        ),
        onchain_stocks_window_days=int(
            ((raw.get("onchain_stocks") or {}).get("window_days"))
            or ((raw.get("onchain_stocks") or {}).get("volume_window_days"))
            or 10
        ),
        stablecoin_monitor=_load_stablecoin_monitor(raw.get("stablecoin_monitor") or raw.get("stable_depeg") or {}),
        webhook_url=str((raw.get("webhook") or {}).get("url") or "").strip(),
        webhook_secret_file=(
            rel((raw.get("webhook") or {}).get("secret_file"), str((raw.get("webhook") or {}).get("secret_file") or ""))
            if str((raw.get("webhook") or {}).get("secret_file") or "").strip()
            else None
        ),
        webhook_timeout_seconds=float(
            (raw.get("webhook") or {}).get("timeout_seconds")
            if (raw.get("webhook") or {}).get("timeout_seconds") is not None
            and str((raw.get("webhook") or {}).get("timeout_seconds")) != ""
            else 15
        ),
        webhook_https_proxy=str((raw.get("webhook") or {}).get("https_proxy") or "").strip(),
        email_host=str((raw.get("email") or {}).get("host") or "").strip(),
        email_port=int(
            (raw.get("email") or {}).get("port")
            if (raw.get("email") or {}).get("port") is not None
            and str((raw.get("email") or {}).get("port")) != ""
            else 465
        ),
        email_user=str(
            (raw.get("email") or {}).get("user")
            or (raw.get("email") or {}).get("sender")
            or ""
        ).strip(),
        email_sender=str(
            (raw.get("email") or {}).get("sender")
            or (raw.get("email") or {}).get("user")
            or ""
        ).strip(),
        email_password_file=(
            rel((raw.get("email") or {}).get("password_file"), str((raw.get("email") or {}).get("password_file") or ""))
            if str((raw.get("email") or {}).get("password_file") or "").strip()
            else None
        ),
        email_recipient=(
            str((raw.get("email") or {}).get("recipient") or "liaozhijie3@outlook.com").strip()
            or "liaozhijie3@outlook.com"
        ),
        email_retry_times=int(
            (raw.get("email") or {}).get("retry_times")
            if (raw.get("email") or {}).get("retry_times") is not None
            and str((raw.get("email") or {}).get("retry_times")) != ""
            else 3
        ),
        email_retry_sleep_seconds=float(
            (raw.get("email") or {}).get("retry_sleep_seconds")
            if (raw.get("email") or {}).get("retry_sleep_seconds") is not None
            and str((raw.get("email") or {}).get("retry_sleep_seconds")) != ""
            else 2
        ),
        alerted_ledger_path=rel(raw.get("alerted_ledger"), "data/alerted.yaml"),
        raw=raw,
    )
