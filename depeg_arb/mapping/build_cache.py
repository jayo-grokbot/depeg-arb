"""Local snapshot cache for every remote fetch used by update-mappings.

Live runs (default) still hit official APIs and, unless --no-cache-write is set,
also write a timestamped snapshot under cache_dir. A later run with --from-cache
rebuilds identity, the volume filter, the on-chain stock product-line attach,
and the general on-chain subset from that snapshot only. Missing required
objects raise MappingCacheMiss; there is no silent half-fetch / hybrid mode.

Cache files must not contain API keys, proxy userinfo, relay tokens, or other
config secrets. Venue host:port is allowed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Literal
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from ..config import DEFAULT_TZ, AppConfig
from ..models import MarketType, PriceKind, PriceQuote, VenueInstrument, jsonable, parse_dt

CACHE_FORMAT = 1
DEFAULT_CACHE_DIR = Path("cache/update-mappings")
LATEST_NAME = "latest"

# Categories a full --from-cache update-mappings (with volume) must have.
REQUIRED_FOR_FULL_REBUILD = (
    "listings",
    "quotes",
    "identity",
    "history",
    "onchain_pools",
    "onchain_ohlcv",
    "onchain_stocks",
)

CacheMode = Literal["off", "record", "replay"]


class MappingCacheMiss(FileNotFoundError):
    """A required fetch object is absent from the snapshot; do not hit the network."""

    def __init__(self, category: str, key: str, path: Path, snapshot_dir: Path):
        self.category = category
        self.key = key
        self.path = path
        self.snapshot_dir = snapshot_dir
        super().__init__(
            f"Required {category} cache object {key!r} is missing at {path}. "
            "A --from-cache update-mappings run will not half-fetch from the network. "
            f"Record a complete snapshot by running without --from-cache "
            f"(writes under {snapshot_dir.parent})."
        )


def snapshot_id_now(tz_name: str = DEFAULT_TZ) -> str:
    now = datetime.now(ZoneInfo(tz_name))
    return now.strftime("%Y%m%d-%H%M-") + tz_name.replace("/", "-")


def _safe_name(value: str, *, limit: int = 180) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "")).strip("_")
    return (text or "unknown")[:limit]


def strip_url_userinfo(value: str | None) -> str | None:
    """Keep scheme/host/port/path; drop user:password@ from any URL-like string."""
    if value is None:
        return None
    text = str(value)
    if "://" not in text or "@" not in text:
        return text
    try:
        parts = urlsplit(text)
    except Exception:
        return re.sub(r"(://)[^/@]+@", r"\1", text)
    if not parts.netloc or "@" not in parts.netloc:
        return text
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


# Public market-metadata keys that happen to contain "token" (DexScreener etc.).
# These must survive sanitize so --from-cache can re-run quote selection and the
# stock-module 5% price match. Credential-like keys stay excluded.
_MARKET_TOKEN_KEYS = frozenset({
    "basetoken",
    "quotetoken",
    "tokens",
    "tokenaddress",
    "token_address",
    "token0",
    "token1",
})
_SECRET_KEY_EXACT = frozenset({
    "api_key",
    "apikey",
    "api_secret",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "bearer_token",
    "auth_token",
    "secret",
    "password",
    "passphrase",
    "userinfo",
    "private_key",
})
_SECRET_KEY_SUBSTR = ("api_key", "apikey", "password", "passphrase", "userinfo")


def _is_secret_cache_key(key: str) -> bool:
    lk = str(key).lower()
    if lk in _MARKET_TOKEN_KEYS:
        return False
    if lk in _SECRET_KEY_EXACT:
        return True
    if any(s in lk for s in _SECRET_KEY_SUBSTR):
        return True
    if "secret" in lk:
        return True
    # Credential-style *token fields (relay_token, api_token); not baseToken.
    if lk.endswith("_token"):
        return True
    return False


def sanitize_cache_value(value: Any) -> Any:
    """Recursively strip URL userinfo. Never used to persist secrets on purpose."""
    if isinstance(value, str):
        return strip_url_userinfo(value)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if _is_secret_cache_key(key):
                continue
            out[str(key)] = sanitize_cache_value(item)
        return out
    if isinstance(value, list):
        return [sanitize_cache_value(v) for v in value]
    return value


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = sanitize_cache_value(payload)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def instrument_to_dict(inst: VenueInstrument) -> dict[str, Any]:
    return jsonable(inst)


def instrument_from_dict(data: dict[str, Any]) -> VenueInstrument:
    mt = data.get("market_type") or "spot"
    if isinstance(mt, MarketType):
        market_type = mt
    else:
        market_type = MarketType(str(mt))
    volume = data.get("volume_24h_quote")
    price = data.get("price_usd")
    return VenueInstrument(
        venue=str(data.get("venue") or ""),
        venue_symbol=str(data.get("venue_symbol") or ""),
        market_type=market_type,
        base_native=str(data.get("base_native") or ""),
        quote_native=str(data.get("quote_native") or ""),
        active=bool(data.get("active", True)),
        venue_instrument_id=data.get("venue_instrument_id"),
        chain=data.get("chain"),
        contract=data.get("contract"),
        quote_contract=data.get("quote_contract"),
        dex_id=data.get("dex_id"),
        pair_address=data.get("pair_address"),
        issuer=data.get("issuer"),
        isin=data.get("isin"),
        equity_ticker=data.get("equity_ticker"),
        coingecko_id=data.get("coingecko_id"),
        identity_source=data.get("identity_source"),
        settle=data.get("settle"),
        expiry=data.get("expiry"),
        volume_24h_quote=Decimal(str(volume)) if volume not in (None, "") else None,
        price_usd=Decimal(str(price)) if price not in (None, "") else None,
    )


def quote_to_dict(quote: PriceQuote) -> dict[str, Any]:
    payload = jsonable(quote)
    # Official ticker raw payloads are unused by mapping; drop to keep the cache small
    # and to avoid accidentally persisting request metadata.
    payload.pop("raw", None)
    if "endpoint_used" in payload:
        payload["endpoint_used"] = strip_url_userinfo(payload.get("endpoint_used"))
    return payload


def quote_from_dict(data: dict[str, Any]) -> PriceQuote:
    def dec(value: Any) -> Decimal | None:
        if value in (None, ""):
            return None
        return Decimal(str(value))

    mt = data.get("market_type") or "spot"
    market_type = mt if isinstance(mt, MarketType) else MarketType(str(mt))
    kind = data.get("price_kind") or "last"
    price_kind = kind if isinstance(kind, PriceKind) else PriceKind(str(kind))
    fetched = data.get("fetched_at")
    quoted = data.get("quoted_at")
    return PriceQuote(
        venue=str(data.get("venue") or ""),
        venue_symbol=str(data.get("venue_symbol") or ""),
        market_type=market_type,
        base_native=str(data.get("base_native") or ""),
        quote_native=str(data.get("quote_native") or ""),
        price=dec(data.get("price")),
        price_kind=price_kind,
        fetched_at=parse_dt(fetched) if fetched else datetime.now(timezone.utc),
        quoted_at=parse_dt(quoted) if quoted else None,
        bid=dec(data.get("bid")),
        ask=dec(data.get("ask")),
        last=dec(data.get("last")),
        mark=dec(data.get("mark")),
        volume_24h_quote=dec(data.get("volume_24h_quote")),
        liquidity_usd=dec(data.get("liquidity_usd")),
        funding_rate=dec(data.get("funding_rate")),
        canonical_id=data.get("canonical_id"),
        family_id=data.get("family_id"),
        tradable=bool(data.get("tradable", True)),
        chain=data.get("chain"),
        contract=data.get("contract"),
        pair_address=data.get("pair_address"),
        dex_id=data.get("dex_id"),
        endpoint_used=strip_url_userinfo(data.get("endpoint_used")),
        notes=list(data.get("notes") or []),
        raw={},
    )


def series_to_dict(series: Any) -> dict[str, Any]:
    days = getattr(series, "days", None) or {}
    return {
        "venue": series.venue,
        "market_type": series.market_type,
        "symbol": series.symbol,
        "days": {d.isoformat() if isinstance(d, date) else str(d): format(v, "f") for d, v in days.items()},
        "source": getattr(series, "source", "venue"),
        "error": strip_url_userinfo(getattr(series, "error", None)),
        "error_status": getattr(series, "error_status", None),
        "blocked": bool(getattr(series, "blocked", False)),
        "endpoint": strip_url_userinfo(getattr(series, "endpoint", None)),
    }


def series_from_dict(data: dict[str, Any]):
    from .history import VenueDaySeries

    days: dict[date, Decimal] = {}
    for key, value in (data.get("days") or {}).items():
        if value in (None, ""):
            continue
        days[date.fromisoformat(str(key))] = Decimal(str(value))
    return VenueDaySeries(
        venue=str(data.get("venue") or ""),
        market_type=str(data.get("market_type") or ""),
        symbol=str(data.get("symbol") or ""),
        days=days,
        source=str(data.get("source") or "venue"),
        error=data.get("error"),
        error_status=data.get("error_status"),
        blocked=bool(data.get("blocked", False)),
        endpoint=data.get("endpoint"),
    )


def history_key(venue: str, market_type: str, symbol: str) -> str:
    mt = market_type.value if hasattr(market_type, "value") else str(market_type)
    return f"{venue}|{mt}|{symbol}"


def onchain_pool_key(chain: str, address: str, venue: str) -> str:
    return f"{chain}|{address}|{venue}"


def onchain_ohlcv_key(chain: str, pool_address: str) -> str:
    return f"{chain}|{pool_address}"


def onchain_stocks_index_key() -> str:
    return "onchain/stocks_index.json"


def days_to_dict(days: dict[date, Decimal] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for d, v in (days or {}).items():
        key = d.isoformat() if isinstance(d, date) else str(d)
        out[key] = format(v, "f")
    return out


def days_from_dict(payload: dict[str, Any] | None) -> dict[date, Decimal]:
    out: dict[date, Decimal] = {}
    for key, value in (payload or {}).items():
        if value in (None, ""):
            continue
        out[date.fromisoformat(str(key))] = Decimal(str(value))
    return out


def bind_table_output(cfg: AppConfig, staging_dir: Path) -> AppConfig:
    """Point table writes at a staging directory without changing the in-memory input table."""
    staging_dir = Path(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    return replace(
        cfg,
        tokens_csv=staging_dir / "tokens.csv",
        mappings_csv=staging_dir / "mappings.csv",
        contracts_csv=staging_dir / "contracts.csv",
        review_path=staging_dir / "review_queue.json",
        output_dir=staging_dir,
    )


def _link_latest(root: Path, snapshot_dir: Path) -> None:
    latest = root / LATEST_NAME
    if latest.is_symlink() or latest.exists():
        if latest.is_dir() and not latest.is_symlink():
            return
        latest.unlink()
    target = snapshot_dir.name
    latest.symlink_to(target)


@dataclass
class MappingBuildCache:
    mode: CacheMode
    root: Path
    snapshot_dir: Path
    snapshot_id: str
    asof_utc: datetime | None = None
    manifest: dict[str, Any] | None = None
    _history_index_cache: dict[str, Any] | None = field(default=None, init=False, repr=False)

    @property
    def is_replay(self) -> bool:
        return self.mode == "replay"

    @property
    def is_record(self) -> bool:
        return self.mode == "record"

    @property
    def asof_date(self) -> date | None:
        if self.asof_utc is None:
            return None
        return self.asof_utc.astimezone(timezone.utc).date()

    # ----- listings -----
    def listings_path(self, venue: str) -> Path:
        return self.snapshot_dir / "listings" / f"{_safe_name(venue)}.json"

    def save_listings(self, venue: str, instruments: Iterable[VenueInstrument], *, error: Any = None) -> None:
        payload = {
            "venue": venue,
            "instruments": [instrument_to_dict(i) for i in instruments],
            "error": sanitize_cache_value(error),
        }
        _write_json(self.listings_path(venue), payload)

    def listing_venues(self) -> list[str]:
        folder = self.snapshot_dir / "listings"
        if not folder.is_dir():
            return []
        names = []
        for path in sorted(folder.glob("*.json")):
            try:
                data = _read_json(path)
                names.append(str(data.get("venue") or path.stem))
            except Exception:
                names.append(path.stem)
        return names

    def require_listings(self, venue: str) -> list[VenueInstrument]:
        path = self.listings_path(venue)
        if not path.is_file():
            raise MappingCacheMiss("listings", venue, path, self.snapshot_dir)
        data = _read_json(path)
        return [instrument_from_dict(row) for row in (data.get("instruments") or []) if isinstance(row, dict)]

    # ----- quotes -----
    def quotes_path(self, venue: str) -> Path:
        return self.snapshot_dir / "quotes" / f"{_safe_name(venue)}.json"

    def save_quotes(self, venue: str, quotes: Iterable[PriceQuote], *, error: Any = None) -> None:
        payload = {
            "venue": venue,
            "quotes": [quote_to_dict(q) for q in quotes],
            "error": sanitize_cache_value(error),
        }
        _write_json(self.quotes_path(venue), payload)

    def require_quotes(self, venue: str) -> list[PriceQuote]:
        path = self.quotes_path(venue)
        if not path.is_file():
            raise MappingCacheMiss("quotes", venue, path, self.snapshot_dir)
        data = _read_json(path)
        return [quote_from_dict(row) for row in (data.get("quotes") or []) if isinstance(row, dict)]

    # ----- identity -----
    def _identity_dir(self) -> Path:
        return self.snapshot_dir / "identity"

    def save_identity(
        self,
        *,
        markets_meta: dict[str, Any],
        contract_index: dict[str, str],
        tickers_by_ex: dict[str, list],
        ticker_source_stats: dict[str, Any] | None = None,
        gecko_errors: list | None = None,
    ) -> None:
        folder = self._identity_dir()
        _write_json(folder / "markets_meta.json", markets_meta or {})
        _write_json(folder / "contract_index.json", contract_index or {})
        _write_json(folder / "tickers_by_ex.json", tickers_by_ex or {})
        _write_json(folder / "ticker_source_stats.json", ticker_source_stats or {})
        _write_json(folder / "gecko_errors.json", gecko_errors or [])

    def save_source_tickers(self, source: str, exchange_id: str, rows: list[dict[str, Any]]) -> None:
        path = self._identity_dir() / "tickers" / _safe_name(source) / f"{_safe_name(exchange_id)}.json"
        _write_json(path, {"source": source, "exchange_id": exchange_id, "tickers": rows or []})

    def identity_present(self) -> bool:
        folder = self._identity_dir()
        return all((folder / name).is_file() for name in ("markets_meta.json", "contract_index.json", "tickers_by_ex.json"))

    def require_identity(self) -> tuple[dict[str, Any], dict[str, str], dict[str, list], dict[str, Any], list]:
        folder = self._identity_dir()
        required = {
            "markets_meta": folder / "markets_meta.json",
            "contract_index": folder / "contract_index.json",
            "tickers_by_ex": folder / "tickers_by_ex.json",
        }
        for key, path in required.items():
            if not path.is_file():
                raise MappingCacheMiss("identity", key, path, self.snapshot_dir)
        markets = _read_json(required["markets_meta"]) or {}
        contracts = _read_json(required["contract_index"]) or {}
        tickers = _read_json(required["tickers_by_ex"]) or {}
        stats_path = folder / "ticker_source_stats.json"
        errors_path = folder / "gecko_errors.json"
        stats = _read_json(stats_path) if stats_path.is_file() else {}
        errors = _read_json(errors_path) if errors_path.is_file() else []
        return markets, contracts, tickers, stats, errors

    # ----- history -----
    def history_index_path(self) -> Path:
        return self.snapshot_dir / "history" / "series.json"

    def save_history(self, venue_series: dict[str, list], *, merge: bool = False) -> None:
        payload: dict[str, Any] = {}
        if merge and self.history_index_path().is_file():
            payload = dict(self.require_history_index())
        for cid, series_list in (venue_series or {}).items():
            for series in series_list:
                key = history_key(series.venue, series.market_type, series.symbol)
                row = series_to_dict(series)
                row["canonical_id"] = cid
                payload[key] = row
        _write_json(self.history_index_path(), payload)
        self._history_index_cache = payload

    def history_present(self) -> bool:
        return self.history_index_path().is_file()

    def require_history_index(self) -> dict[str, Any]:
        if self._history_index_cache is not None:
            return self._history_index_cache
        path = self.history_index_path()
        if not path.is_file():
            raise MappingCacheMiss("history", "series.json", path, self.snapshot_dir)
        self._history_index_cache = _read_json(path) or {}
        return self._history_index_cache

    def require_history_series(self, venue: str, market_type: str, symbol: str):
        index = self.require_history_index()
        key = history_key(venue, market_type, symbol)
        row = index.get(key)
        if row is None:
            raise MappingCacheMiss("history", key, self.history_index_path(), self.snapshot_dir)
        return series_from_dict(row)

    # ----- on-chain -----
    def pools_path(self, chain: str, address: str, venue: str) -> Path:
        name = f"{_safe_name(venue)}__{_safe_name(chain)}__{_safe_name(address)}.json"
        return self.snapshot_dir / "onchain" / "pools" / name

    def ohlcv_path(self, chain: str, pool_address: str) -> Path:
        name = f"{_safe_name(chain)}__{_safe_name(pool_address)}.json"
        return self.snapshot_dir / "onchain" / "ohlcv" / name

    def save_onchain_pools(self, chain: str, address: str, venue: str, pools: list[dict[str, Any]] | None) -> None:
        _write_json(
            self.pools_path(chain, address, venue),
            {"chain": chain, "address": address, "venue": venue, "pools": pools or []},
        )

    def save_onchain_ohlcv(self, chain: str, pool_address: str, days: dict[date, Decimal] | None, *, window_days: int | None = None) -> None:
        _write_json(
            self.ohlcv_path(chain, pool_address),
            {
                "chain": chain,
                "pool_address": pool_address,
                "window_days": window_days,
                "days": days_to_dict(days),
            },
        )

    def require_onchain_pools(self, chain: str, address: str, venue: str) -> list[dict[str, Any]]:
        path = self.pools_path(chain, address, venue)
        if not path.is_file():
            # also try the raw address if a normalized one was requested
            raise MappingCacheMiss("onchain_pools", onchain_pool_key(chain, address, venue), path, self.snapshot_dir)
        data = _read_json(path)
        return list(data.get("pools") or [])

    def require_onchain_ohlcv(self, chain: str, pool_address: str) -> dict[date, Decimal]:
        path = self.ohlcv_path(chain, pool_address)
        if not path.is_file():
            raise MappingCacheMiss("onchain_ohlcv", onchain_ohlcv_key(chain, pool_address), path, self.snapshot_dir)
        data = _read_json(path)
        return days_from_dict(data.get("days") or {})

    def has_onchain_pools_dir(self) -> bool:
        return (self.snapshot_dir / "onchain" / "pools").is_dir()

    def has_onchain_ohlcv_dir(self) -> bool:
        return (self.snapshot_dir / "onchain" / "ohlcv").is_dir()

    def stocks_index_path(self) -> Path:
        return self.snapshot_dir / "onchain" / "stocks_index.json"

    def has_onchain_stocks_index(self) -> bool:
        return self.stocks_index_path().is_file()

    def save_onchain_stocks_index(
        self,
        *,
        pools: list[dict[str, str]] | None = None,
        ohlcv: list[dict[str, str]] | None = None,
        catalog_rows: int | None = None,
        **extra: Any,
    ) -> None:
        """Record that the stock product-line module completed its snapshot fetches.

        Pool lists (including DexScreener ``priceUsd`` used for the 5% match) and
        GeckoTerminal OHLCV remain in the shared ``onchain/pools`` and
        ``onchain/ohlcv`` files. This index is the completeness marker so an
        older snapshot that only has the general on-chain subset can fail
        clearly instead of half-running the stock module.
        """
        payload: dict[str, Any] = {
            "pools": list(pools or []),
            "ohlcv": list(ohlcv or []),
            "catalog_rows": catalog_rows,
            **extra,
        }
        _write_json(self.stocks_index_path(), payload)

    def require_onchain_stocks_index(self) -> dict[str, Any]:
        path = self.stocks_index_path()
        if not path.is_file():
            raise MappingCacheMiss(
                "onchain_stocks",
                onchain_stocks_index_key(),
                path,
                self.snapshot_dir,
            )
        data = _read_json(path)
        return data if isinstance(data, dict) else {"raw": data}

    # ----- manifest -----
    def manifest_path(self) -> Path:
        return self.snapshot_dir / "manifest.json"

    def write_manifest(self, **extra: Any) -> dict[str, Any]:
        asof = self.asof_utc or datetime.now(timezone.utc)
        self.asof_utc = asof
        categories = extra.pop("categories", None) or self._scan_categories()
        missing = extra.pop("missing_for_offline_rebuild", None)
        if missing is None:
            missing = self.missing_categories(require_volume=True)
        payload = {
            "cache_format": CACHE_FORMAT,
            "snapshot_id": self.snapshot_id,
            "asof": asof.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "asof_utc_date": asof.astimezone(timezone.utc).date().isoformat(),
            "timezone": DEFAULT_TZ,
            "complete": not missing,
            "categories": categories,
            "missing_for_offline_rebuild": missing,
            **extra,
        }
        self.manifest = payload
        _write_json(self.manifest_path(), payload)
        return payload

    def _scan_categories(self) -> dict[str, Any]:
        listings = {}
        folder = self.snapshot_dir / "listings"
        if folder.is_dir():
            for path in folder.glob("*.json"):
                data = _read_json(path)
                listings[str(data.get("venue") or path.stem)] = len(data.get("instruments") or [])
        quotes = {}
        qfolder = self.snapshot_dir / "quotes"
        if qfolder.is_dir():
            for path in qfolder.glob("*.json"):
                data = _read_json(path)
                quotes[str(data.get("venue") or path.stem)] = len(data.get("quotes") or [])
        identity: dict[str, Any] = {"present": self.identity_present()}
        if identity["present"]:
            markets, contracts, tickers, _stats, _err = self.require_identity()
            identity["markets"] = len(markets)
            identity["contracts"] = len(contracts)
            identity["tickers"] = {ex: len(rows or []) for ex, rows in (tickers or {}).items()}
        history_n = 0
        if self.history_present():
            history_n = len(self.require_history_index())
        pools_n = len(list((self.snapshot_dir / "onchain" / "pools").glob("*.json"))) if self.has_onchain_pools_dir() else 0
        ohlcv_n = len(list((self.snapshot_dir / "onchain" / "ohlcv").glob("*.json"))) if self.has_onchain_ohlcv_dir() else 0
        return {
            "listings": {"venues": sorted(listings), "counts": listings},
            "quotes": {"venues": sorted(quotes), "counts": quotes},
            "identity": identity,
            "history": {"series": history_n, "present": self.history_present()},
            "onchain_pools": {"n": pools_n, "present": self.has_onchain_pools_dir()},
            "onchain_ohlcv": {"n": ohlcv_n, "present": self.has_onchain_ohlcv_dir()},
            "onchain_stocks": self._scan_onchain_stocks(),
        }


    def _scan_onchain_stocks(self) -> dict[str, Any]:
        if not self.has_onchain_stocks_index():
            return {"present": False, "pools": 0, "ohlcv": 0, "catalog_rows": None}
        data = _read_json(self.stocks_index_path()) or {}
        pools = data.get("pools") or []
        ohlcv = data.get("ohlcv") or []
        return {
            "present": True,
            "pools": len(pools) if isinstance(pools, list) else 0,
            "ohlcv": len(ohlcv) if isinstance(ohlcv, list) else 0,
            "catalog_rows": data.get("catalog_rows"),
        }

    def missing_categories(self, *, require_volume: bool = True) -> list[str]:
        missing: list[str] = []
        if not (self.snapshot_dir / "listings").is_dir() or not any((self.snapshot_dir / "listings").glob("*.json")):
            missing.append("listings")
        if require_volume or True:
            # quotes and identity are required even with --skip-volume (name+price + enrich)
            pass
        if not (self.snapshot_dir / "quotes").is_dir() or not any((self.snapshot_dir / "quotes").glob("*.json")):
            missing.append("quotes")
        if not self.identity_present():
            missing.append("identity")
        if require_volume:
            if not self.history_present():
                missing.append("history")
            if not self.has_onchain_pools_dir():
                missing.append("onchain_pools")
            if not self.has_onchain_ohlcv_dir():
                missing.append("onchain_ohlcv")
            if not self.has_onchain_stocks_index():
                missing.append("onchain_stocks")
        return missing

    def finish_record(self, **extra: Any) -> dict[str, Any]:
        manifest = self.write_manifest(**extra)
        _link_latest(self.root, self.snapshot_dir)
        return manifest


def open_record_cache(
    root: Path,
    *,
    snapshot_id: str | None = None,
    tz_name: str = DEFAULT_TZ,
    source: str = "live-record",
) -> MappingBuildCache:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    sid = snapshot_id or snapshot_id_now(tz_name)
    snap = root / sid
    snap.mkdir(parents=True, exist_ok=True)
    cache = MappingBuildCache(
        mode="record",
        root=root,
        snapshot_dir=snap,
        snapshot_id=sid,
        asof_utc=datetime.now(timezone.utc),
    )
    cache.write_manifest(source=source, complete=False, notes="record in progress")
    return cache


def open_replay_cache(root: Path, *, snapshot_id: str | None = None) -> MappingBuildCache:
    root = Path(root)
    if snapshot_id:
        snap = root / snapshot_id
    else:
        latest = root / LATEST_NAME
        if latest.is_symlink() or latest.is_dir():
            snap = latest.resolve()
        else:
            raise MappingCacheMiss(
                "snapshot",
                snapshot_id or LATEST_NAME,
                latest,
                root,
            )
    if not snap.is_dir():
        raise MappingCacheMiss("snapshot", snapshot_id or snap.name, snap, root)
    manifest: dict[str, Any] = {}
    asof = None
    man_path = snap / "manifest.json"
    if man_path.is_file():
        manifest = _read_json(man_path) or {}
        raw = manifest.get("asof") or manifest.get("asof_utc_date")
        if raw:
            try:
                if len(str(raw)) <= 10:
                    asof = datetime.fromisoformat(str(raw)).replace(tzinfo=timezone.utc)
                else:
                    asof = parse_dt(raw)
            except Exception:
                asof = None
    return MappingBuildCache(
        mode="replay",
        root=root,
        snapshot_dir=snap,
        snapshot_id=str(manifest.get("snapshot_id") or snap.name),
        asof_utc=asof or datetime.now(timezone.utc),
        manifest=manifest,
    )


def resolve_cache_root(cfg: AppConfig | None, cache_dir: str | Path | None = None) -> Path:
    if cache_dir:
        return Path(cache_dir)
    if cfg is not None and getattr(cfg, "cache_dir", None):
        return Path(cfg.cache_dir)
    return Path(DEFAULT_CACHE_DIR)


def open_mapping_cache(
    cfg: AppConfig | None,
    *,
    from_cache: bool = False,
    cache_dir: str | Path | None = None,
    snapshot: str | None = None,
    write_cache: bool = True,
) -> MappingBuildCache | None:
    root = resolve_cache_root(cfg, cache_dir)
    if from_cache:
        return open_replay_cache(root, snapshot_id=snapshot)
    if not write_cache:
        return None
    tz = getattr(cfg, "timezone", None) or DEFAULT_TZ
    return open_record_cache(root, snapshot_id=snapshot, tz_name=tz)


def import_listings_artifact(
    src: Path,
    dest_root: Path,
    *,
    snapshot_id: str = "imported-listings-20261130",
    note: str = "",
) -> MappingBuildCache:
    """Copy an existing official-listings dump into the cache layout. Does not invent other fetches."""
    data = _read_json(Path(src))
    rows = data.get("listings") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError(f"{src} does not contain a listings array")
    cache = open_record_cache(Path(dest_root), snapshot_id=snapshot_id, source="imported-existing-artifacts")
    by_venue: dict[str, list[VenueInstrument]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        inst = instrument_from_dict(row)
        by_venue.setdefault(inst.venue, []).append(inst)
    for venue, items in by_venue.items():
        cache.save_listings(venue, items)
    missing = cache.missing_categories(require_volume=True)
    cache.write_manifest(
        source="imported-existing-artifacts",
        imported_from=str(src),
        asof_note=data.get("asof_note") if isinstance(data, dict) else None,
        notes=note
        or (
            "Imported official CEX/perp listings only. Identity tickers, official venue quotes, "
            "30d volume history, on-chain pools/OHLCV, and on-chain stock product-line "
            "fetches are not in this snapshot. "
            "A --from-cache full update-mappings run will fail until a live record fills the gaps."
        ),
        missing_for_offline_rebuild=missing,
        complete=False,
        imported_per_venue={v: len(items) for v, items in by_venue.items()},
    )
    cache.mode = "record"
    _link_latest(cache.root, cache.snapshot_dir)
    return cache
