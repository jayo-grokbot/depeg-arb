"""Local 1:1 token mapping table (CSV source of truth + JSON snapshot).

Three CSVs, always written together:
- tokens.csv     one row per canonical asset
- contracts.csv  chain+contract identities for on-chain matching
- mappings.csv   one row per (venue, symbol, market_type) -> canonical

Auto-update of listings / delistings / volume status reads and writes these
same files. A JSON snapshot (table.json) is also written for convenience.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Optional

from ..models import (
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    TokenStatus,
    VenueInstrument,
    jsonable,
    mapping_key,
    normalize_address,
    normalize_chain,
    parse_dt,
)

TOKEN_FIELDS = [
    "canonical_id",
    "display_name",
    "kind",
    "family_id",
    "wraps",
    "coingecko_id",
    "aliases",
    "isin",
    "equity_ticker",
    "issuer",
    "status",
    "is_meme",
    "volume_24h_usd",
    "volume_30d_avg_usd",
    "volume_30d_days",
    "volume_asof",
    "volume_note",
    "updated_at",
]
CONTRACT_FIELDS = ["canonical_id", "chain", "address"]
MAPPING_FIELDS = [
    "canonical_id",
    "venue",
    "market_type",
    "venue_symbol",
    "venue_instrument_id",
    "base_native",
    "quote_native",
    "chain",
    "contract",
    "pair_address",
    "dex_id",
    "confidence",
    "status",
    "evidence",
    "source",
    "updated_at",
]


def _iso(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_local(dt: Optional[datetime], tz_name: str = "Asia/Hong_Kong") -> str:
    """Write volume_asof in UTC+8 so the CSV is readable in Asia/Hong_Kong / Asia/Shanghai."""
    if dt is None:
        return ""
    from zoneinfo import ZoneInfo

    return dt.astimezone(ZoneInfo(tz_name)).isoformat()


def _bool(v: Any) -> str:
    return "true" if v else "false"


def _join(items: list[str], sep: str = "|") -> str:
    return sep.join(str(x) for x in items if x)


def _csv_rows(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(StringIO(text))
    return [{k: (v if v is not None else "") for k, v in row.items()} for row in reader]


def _write_csv(path: Path, fields: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: "" if row.get(k) is None else str(row.get(k, "")) for k in fields})
    tmp.replace(path)


@dataclass
class TokenTable:
    """In-memory mapping table. Source of truth on disk is the three CSVs."""

    canonical: dict[str, CanonicalInstrument] = field(default_factory=dict)
    mappings: dict[str, MappingRecord] = field(default_factory=dict)
    tokens_path: Optional[Path] = None
    mappings_path: Optional[Path] = None
    contracts_path: Optional[Path] = None

    def get_canonical(self, canonical_id: str) -> Optional[CanonicalInstrument]:
        return self.canonical.get(canonical_id)

    def mapping_for(self, inst: VenueInstrument) -> Optional[MappingRecord]:
        rec = self.mappings.get(inst.mapping_key())
        if rec and rec.confidence in {MappingConfidence.CANONICAL, MappingConfidence.CANDIDATE}:
            if rec.status in {MappingStatus.DELISTED, MappingStatus.INACTIVE}:
                return None
            return rec
        return None

    def assign(self, quote_or_inst: Any) -> Optional[MappingRecord]:
        if hasattr(quote_or_inst, "mapping_key"):
            key = quote_or_inst.mapping_key()
        else:
            key = mapping_key(quote_or_inst.venue, quote_or_inst.venue_symbol, quote_or_inst.market_type)
        rec = self.mappings.get(key)
        if rec is None or rec.confidence in {MappingConfidence.REJECTED, MappingConfidence.DELISTED}:
            return None
        if rec.status in {MappingStatus.DELISTED, MappingStatus.INACTIVE}:
            return None
        if hasattr(quote_or_inst, "canonical_id") and not quote_or_inst.canonical_id:
            quote_or_inst.canonical_id = rec.canonical_id
            inst = self.canonical.get(rec.canonical_id)
            if inst and hasattr(quote_or_inst, "family_id") and not quote_or_inst.family_id:
                quote_or_inst.family_id = inst.family_id
        return rec

    def by_contract(self, chain: str, address: str) -> Optional[CanonicalInstrument]:
        key = f"{normalize_chain(chain)}:{normalize_address(chain, address)}"
        for inst in self.canonical.values():
            for c in inst.contracts:
                if c.key() == key:
                    return inst
        return None

    def by_coingecko_id(self, gecko_id: str) -> Optional[CanonicalInstrument]:
        for inst in self.canonical.values():
            if inst.coingecko_id == gecko_id:
                return inst
        return None

    def by_venue_instrument_id(self, venue: str, venue_instrument_id: str) -> Optional[MappingRecord]:
        for rec in self.mappings.values():
            if (
                rec.venue == venue
                and rec.venue_instrument_id
                and rec.venue_instrument_id == venue_instrument_id
                and rec.confidence == MappingConfidence.CANONICAL
                and rec.status not in {MappingStatus.DELISTED, MappingStatus.INACTIVE}
            ):
                return rec
        return None

    def active_canonical_ids(self) -> list[str]:
        return [cid for cid, c in self.canonical.items() if c.status == TokenStatus.ACTIVE and not c.is_meme]

    def active_mappings_for_venue(self, venue: str, only_active_tokens: bool = True) -> list[MappingRecord]:
        out = []
        for rec in self.mappings.values():
            if rec.venue != venue:
                continue
            if rec.confidence != MappingConfidence.CANONICAL:
                continue
            if rec.status != MappingStatus.ACTIVE:
                continue
            if only_active_tokens:
                tok = self.canonical.get(rec.canonical_id)
                if tok is None or tok.status != TokenStatus.ACTIVE or tok.is_meme:
                    continue
            out.append(rec)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical": [jsonable(c) for c in self.canonical.values()],
            "mappings": [jsonable(m) for m in self.mappings.values()],
        }

    def save(self, tokens_path: Path | None = None, mappings_path: Path | None = None, contracts_path: Path | None = None) -> None:
        tokens_path = Path(tokens_path or self.tokens_path or "data/tokens.csv")
        mappings_path = Path(mappings_path or self.mappings_path or "data/mappings.csv")
        contracts_path = Path(contracts_path or self.contracts_path or "data/contracts.csv")
        token_rows = []
        contract_rows = []
        for c in self.canonical.values():
            token_rows.append(
                {
                    "canonical_id": c.canonical_id,
                    "display_name": c.display_name,
                    "kind": c.kind,
                    "family_id": c.family_id or "",
                    "wraps": c.wraps or "",
                    "coingecko_id": c.coingecko_id or "",
                    "aliases": _join(c.aliases, ","),
                    "isin": c.isin or "",
                    "equity_ticker": c.equity_ticker or "",
                    "issuer": c.issuer or "",
                    "status": c.status.value,
                    "is_meme": _bool(c.is_meme),
                    "volume_24h_usd": format(c.volume_24h_usd, "f") if c.volume_24h_usd is not None else "",
                    "volume_30d_avg_usd": format(c.volume_30d_avg_usd, "f") if c.volume_30d_avg_usd is not None else "",
                    "volume_30d_days": "" if c.volume_30d_days is None else str(c.volume_30d_days),
                    "volume_asof": _iso_local(c.volume_asof),
                    "volume_note": c.volume_note or "",
                    "updated_at": _iso(c.updated_at),
                }
            )
            for ct in c.contracts:
                contract_rows.append({"canonical_id": c.canonical_id, "chain": ct.chain, "address": ct.address})
        mapping_rows = []
        for m in self.mappings.values():
            mapping_rows.append(
                {
                    "canonical_id": m.canonical_id,
                    "venue": m.venue,
                    "market_type": m.market_type.value,
                    "venue_symbol": m.venue_symbol,
                    "venue_instrument_id": m.venue_instrument_id or "",
                    "base_native": m.base_native or "",
                    "quote_native": m.quote or "",
                    "chain": m.chain or "",
                    "contract": m.contract or "",
                    "pair_address": m.pair_address or "",
                    "dex_id": m.dex_id or "",
                    "confidence": m.confidence.value,
                    "status": m.status.value,
                    "evidence": _join(m.evidence, "|"),
                    "source": m.source,
                    "updated_at": _iso(m.updated_at),
                }
            )
        token_rows.sort(key=lambda r: r["canonical_id"])
        contract_rows.sort(key=lambda r: (r["canonical_id"], r["chain"], r["address"]))
        mapping_rows.sort(key=lambda r: (r["canonical_id"], r["venue"], r["market_type"], r["venue_symbol"]))
        _write_csv(tokens_path, TOKEN_FIELDS, token_rows)
        _write_csv(contracts_path, CONTRACT_FIELDS, contract_rows)
        _write_csv(mappings_path, MAPPING_FIELDS, mapping_rows)
        snap = tokens_path.with_name("table.json")
        snap.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.tokens_path = tokens_path
        self.mappings_path = mappings_path
        self.contracts_path = contracts_path


def load_table(tokens_csv: str | Path, mappings_csv: str | Path, contracts_csv: str | Path | None = None) -> TokenTable:
    tokens_path = Path(tokens_csv)
    mappings_path = Path(mappings_csv)
    contracts_path = Path(contracts_csv) if contracts_csv else tokens_path.with_name("contracts.csv")
    contracts_by: dict[str, list[ContractId]] = {}
    if contracts_path.exists():
        for row in _csv_rows(contracts_path):
            cid = row.get("canonical_id") or ""
            if not cid or not row.get("address"):
                continue
            contracts_by.setdefault(cid, []).append(
                ContractId(chain=normalize_chain(row["chain"]), address=normalize_address(row["chain"], row["address"]))
            )
    canonical: dict[str, CanonicalInstrument] = {}
    for row in _csv_rows(tokens_path):
        data = dict(row)
        inst = CanonicalInstrument.from_dict(data)
        inst.contracts = contracts_by.get(inst.canonical_id, [])
        canonical[inst.canonical_id] = inst
    mappings: dict[str, MappingRecord] = {}
    if mappings_path.exists():
        for row in _csv_rows(mappings_path):
            rec = MappingRecord.from_dict(row)
            mappings[rec.key()] = rec
    return TokenTable(
        canonical=canonical,
        mappings=mappings,
        tokens_path=tokens_path,
        mappings_path=mappings_path,
        contracts_path=contracts_path,
    )


def empty_review_queue() -> dict[str, Any]:
    return {
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "items": [],
    }


def load_review_queue(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return empty_review_queue()
    return json.loads(p.read_text(encoding="utf-8"))


def save_review_queue(path: str | Path, queue: dict[str, Any]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    queue = dict(queue)
    queue["updated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    p.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def load_json_list_or_dict(path: str | Path) -> Any:
    p = Path(path)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))
