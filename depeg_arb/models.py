"""Unified data models for venues, mappings, quotes, and depeg alerts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Optional


class MarketType(str, Enum):
    SPOT = "spot"
    SWAP = "swap"  # perpetual
    FUTURE = "future"  # dated delivery (not used in the table or 10% comparison)
    TOKENIZED_EQUITY = "tokenized_equity"
    OTHER = "other"


# Markets admitted to the local mapping table and to volume admission.
# Dated futures are excluded even if a venue config lists "future".
TABLE_MARKET_TYPES = frozenset(
    {
        MarketType.SPOT,
        MarketType.SWAP,
        MarketType.TOKENIZED_EQUITY,
    }
)


def is_table_market_type(market_type: MarketType | str) -> bool:
    mt = market_type.value if isinstance(market_type, MarketType) else str(market_type or "")
    return mt in {m.value for m in TABLE_MARKET_TYPES}


class PriceKind(str, Enum):
    LAST = "last"
    BID_ASK_MID = "bid_ask_mid"
    MARK = "mark"
    INDEX = "index"
    AGGREGATE = "aggregate"


class MappingConfidence(str, Enum):
    CANONICAL = "canonical"
    CANDIDATE = "candidate"
    REJECTED = "rejected"
    DELISTED = "delisted"


class TokenStatus(str, Enum):
    ACTIVE = "active"
    BELOW_VOLUME_FLOOR = "below_volume_floor"
    INACTIVE = "inactive"
    REVIEW = "review"


class MappingStatus(str, Enum):
    ACTIVE = "active"
    DELISTED = "delisted"
    INACTIVE = "inactive"
    REVIEW = "review"


class AlertClass(str, Enum):
    DEPEG = "depeg"  # tradable same-instrument; all market types in one group
    PEG = "peg"  # stablecoin price vs $1 (dedicated monitor, 5% default)
    BASIS = "basis"  # retained for compatibility; no longer emitted by default comparison
    FAMILY_BASIS = "family_basis"  # wrapped/bridged family, not the same token
    REFERENCE = "reference"  # includes non-tradable aggregate quotes


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, datetime):
        return obj.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj


@dataclass
class ContractId:
    """On-chain identity. EVM addresses should already be lowercased."""

    chain: str
    address: str

    def key(self) -> str:
        return f"{normalize_chain(self.chain)}:{normalize_address(self.chain, self.address)}"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ContractId":
        chain = str(data["chain"])
        return cls(chain=normalize_chain(chain), address=normalize_address(chain, data["address"]))


def normalize_chain(chain: str) -> str:
    aliases = {
        "eth": "ethereum",
        "ether": "ethereum",
        "bnb": "bsc",
        "binance-smart-chain": "bsc",
        "avax": "avalanche",
        "matic": "polygon",
        "sol": "solana",
    }
    n = str(chain).strip().lower().replace(" ", "-")
    return aliases.get(n, n)


def normalize_address(chain: str, address: str) -> str:
    addr = str(address).strip()
    chain_n = normalize_chain(chain)
    evm_like = {
        "ethereum",
        "eth",
        "arbitrum",
        "optimism",
        "base",
        "polygon",
        "bsc",
        "bnb",
        "avalanche",
        "avax",
        "fantom",
        "linea",
        "scroll",
        "zksync",
        "blast",
        "mantle",
        "gnosis",
        "unichain",
        "robinhood",
    }
    if chain_n in evm_like or addr.startswith("0x") or addr.startswith("0X"):
        return addr.lower()
    return addr


def market_class(market_type: MarketType | str) -> str:
    """Comparable book class: spot-like vs derivatives."""
    mt = market_type.value if isinstance(market_type, MarketType) else str(market_type)
    if mt in {MarketType.SWAP.value, MarketType.FUTURE.value}:
        return "perp"
    if mt in {MarketType.SPOT.value, MarketType.TOKENIZED_EQUITY.value}:
        return "spot"
    return mt


@dataclass
class CanonicalInstrument:
    canonical_id: str
    display_name: str
    kind: str  # crypto_asset | tokenized_equity | stablecoin | other
    family_id: Optional[str] = None
    wraps: Optional[str] = None
    coingecko_id: Optional[str] = None
    isin: Optional[str] = None
    equity_ticker: Optional[str] = None
    issuer: Optional[str] = None
    contracts: list[ContractId] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    status: TokenStatus = TokenStatus.ACTIVE
    is_meme: bool = False
    volume_24h_usd: Optional[Decimal] = None
    volume_30d_avg_usd: Optional[Decimal] = None
    volume_30d_days: Optional[int] = None
    volume_asof: Optional[datetime] = None
    volume_note: Optional[str] = None
    updated_at: Optional[datetime] = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CanonicalInstrument":
        contracts = [ContractId.from_dict(c) for c in data.get("contracts") or []]
        aliases = data.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [a.strip() for a in aliases.replace(";", ",").split(",") if a.strip()]
        status_raw = data.get("status") or "active"
        is_meme = data.get("is_meme")
        if isinstance(is_meme, str):
            is_meme = is_meme.strip().lower() in {"1", "true", "yes", "y"}
        return cls(
            canonical_id=str(data["canonical_id"]),
            display_name=str(data.get("display_name") or data["canonical_id"]),
            kind=str(data.get("kind") or "crypto_asset"),
            family_id=data.get("family_id") or None,
            wraps=data.get("wraps") or None,
            coingecko_id=data.get("coingecko_id") or None,
            isin=data.get("isin") or None,
            equity_ticker=data.get("equity_ticker") or None,
            issuer=data.get("issuer") or None,
            contracts=contracts,
            aliases=[str(a) for a in aliases],
            status=TokenStatus(status_raw),
            is_meme=bool(is_meme),
            volume_24h_usd=_dec(data.get("volume_24h_usd")),
            volume_30d_avg_usd=_dec(data.get("volume_30d_avg_usd")),
            volume_30d_days=int(data["volume_30d_days"]) if str(data.get("volume_30d_days") or "").strip() else None,
            volume_asof=parse_dt(data.get("volume_asof")),
            volume_note=data.get("volume_note") or None,
            updated_at=parse_dt(data.get("updated_at")),
        )


@dataclass
class MappingRecord:
    venue: str
    venue_symbol: str
    market_type: MarketType
    canonical_id: str
    confidence: MappingConfidence
    evidence: list[str] = field(default_factory=list)
    source: str = "seed"
    updated_at: Optional[datetime] = None
    venue_instrument_id: Optional[str] = None
    quote: Optional[str] = None
    base_native: Optional[str] = None
    status: MappingStatus = MappingStatus.ACTIVE
    chain: Optional[str] = None
    contract: Optional[str] = None
    pair_address: Optional[str] = None
    dex_id: Optional[str] = None

    def key(self) -> str:
        return mapping_key(self.venue, self.venue_symbol, self.market_type)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MappingRecord":
        evidence = data.get("evidence") or []
        if isinstance(evidence, str):
            evidence = [e.strip() for e in evidence.replace(";", "|").split("|") if e.strip()]
        status_raw = data.get("status") or (
            "delisted" if data.get("confidence") == "delisted" else "active"
        )
        return cls(
            venue=str(data["venue"]).lower(),
            venue_symbol=str(data["venue_symbol"]),
            market_type=MarketType(data.get("market_type") or "spot"),
            canonical_id=str(data["canonical_id"]),
            confidence=MappingConfidence(data.get("confidence") or "canonical"),
            evidence=[str(e) for e in evidence],
            source=str(data.get("source") or "seed"),
            updated_at=parse_dt(data.get("updated_at")),
            venue_instrument_id=data.get("venue_instrument_id") or None,
            quote=data.get("quote") or data.get("quote_native") or None,
            base_native=data.get("base_native") or None,
            status=MappingStatus(status_raw),
            chain=data.get("chain") or None,
            contract=data.get("contract") or None,
            pair_address=data.get("pair_address") or None,
            dex_id=data.get("dex_id") or None,
        )


def mapping_key(venue: str, venue_symbol: str, market_type: MarketType | str) -> str:
    mt = market_type.value if isinstance(market_type, MarketType) else str(market_type)
    return f"{venue.lower()}|{venue_symbol}|{mt}"


@dataclass
class VenueInstrument:
    """A listed market on one venue, before canonical mapping is applied."""

    venue: str
    venue_symbol: str
    market_type: MarketType
    base_native: str
    quote_native: str
    active: bool = True
    venue_instrument_id: Optional[str] = None
    chain: Optional[str] = None
    contract: Optional[str] = None
    quote_contract: Optional[str] = None
    dex_id: Optional[str] = None
    pair_address: Optional[str] = None
    issuer: Optional[str] = None
    isin: Optional[str] = None
    equity_ticker: Optional[str] = None
    coingecko_id: Optional[str] = None
    identity_source: Optional[str] = None  # coingecko | coinmarketcap | coinpaprika
    settle: Optional[str] = None
    expiry: Optional[str] = None
    volume_24h_quote: Optional[Decimal] = None
    price_usd: Optional[Decimal] = None  # official venue last/mark USD (USDT/USDC/USD) for name+price fallback only

    def mapping_key(self) -> str:
        return mapping_key(self.venue, self.venue_symbol, self.market_type)


@dataclass
class PriceQuote:
    venue: str
    venue_symbol: str
    market_type: MarketType
    base_native: str
    quote_native: str
    price: Optional[Decimal]
    price_kind: PriceKind
    fetched_at: datetime
    quoted_at: Optional[datetime] = None
    bid: Optional[Decimal] = None
    ask: Optional[Decimal] = None
    last: Optional[Decimal] = None
    mark: Optional[Decimal] = None
    volume_24h_quote: Optional[Decimal] = None
    liquidity_usd: Optional[Decimal] = None
    funding_rate: Optional[Decimal] = None
    canonical_id: Optional[str] = None
    family_id: Optional[str] = None
    tradable: bool = True
    chain: Optional[str] = None
    contract: Optional[str] = None
    pair_address: Optional[str] = None
    dex_id: Optional[str] = None
    endpoint_used: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @staticmethod
    def mid_or_last(
        last: Optional[Decimal],
        bid: Optional[Decimal],
        ask: Optional[Decimal],
        mark: Optional[Decimal] = None,
    ) -> tuple[Optional[Decimal], PriceKind]:
        if bid is not None and ask is not None and bid > 0 and ask > 0 and ask >= bid:
            return (bid + ask) / Decimal(2), PriceKind.BID_ASK_MID
        if last is not None and last > 0:
            return last, PriceKind.LAST
        if mark is not None and mark > 0:
            return mark, PriceKind.MARK
        return None, PriceKind.LAST


@dataclass
class NormalizedQuote:
    quote: PriceQuote
    price_usd: Optional[Decimal]
    stale: bool
    thin: bool
    skip_reason: Optional[str] = None
    conversion_note: Optional[str] = None


@dataclass
class DepegFinding:
    alert_class: AlertClass
    canonical_id: str
    outlier: NormalizedQuote
    reference_usd: Decimal
    reference_label: str
    peers: list[NormalizedQuote]
    deviation_ratio: Decimal  # abs(price-ref)/ref
    deviation_bps: Decimal
    threshold_bps: Decimal
    reason: str

    def brief(self) -> dict[str, Any]:
        q = self.outlier.quote
        return {
            "alert_class": self.alert_class.value,
            "canonical_id": self.canonical_id,
            "deviation_bps": format(self.deviation_bps, "f"),
            "deviation_ratio": format(self.deviation_ratio, "f"),
            "threshold_bps": format(self.threshold_bps, "f"),
            "reference_usd": format(self.reference_usd, "f"),
            "reference_label": self.reference_label,
            "reason": self.reason,
            "outlier": {
                "venue": q.venue,
                "symbol": q.venue_symbol,
                "market_type": q.market_type.value,
                "price_usd": format(self.outlier.price_usd, "f") if self.outlier.price_usd is not None else None,
                "price_kind": q.price_kind.value,
                "tradable": q.tradable,
                "endpoint_used": q.endpoint_used,
            },
            "peer_venues": [p.quote.venue for p in self.peers],
        }


@dataclass
class ScanReport:
    scanned_at: datetime
    timezone: str
    quotes_in: int
    quotes_used: int
    skipped: list[dict[str, Any]]
    findings: list[DepegFinding]
    groups: list[dict[str, Any]]
    fetch_errors: list[dict[str, Any]] = field(default_factory=list)
    # Used only when formatting the user-visible report; not serialized.
    alert_skip_canonical_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "scanned_at": self.scanned_at,
                "timezone": self.timezone,
                "quotes_in": self.quotes_in,
                "quotes_used": self.quotes_used,
                "skipped": self.skipped,
                "findings": [f.brief() for f in self.findings],
                "groups": self.groups,
                "fetch_errors": self.fetch_errors,
            }
        )
