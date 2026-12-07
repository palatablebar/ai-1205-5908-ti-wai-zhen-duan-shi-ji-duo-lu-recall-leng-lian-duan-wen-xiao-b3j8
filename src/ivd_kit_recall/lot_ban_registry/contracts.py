"""Contracts for SQLite WAL lot ban registry and policy version snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class BannedLotEntry:
    """Active or historical lot quarantine entry persisted in SQLite WAL."""

    lot_id: str
    reason_code: str
    excursion_temp_c: float | None
    operator: str
    revision_added: int
    active: bool
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize banned lot entry to dictionary."""
        return {
            "lot_id": self.lot_id,
            "reason_code": self.reason_code,
            "excursion_temp_c": self.excursion_temp_c,
            "operator": self.operator,
            "revision_added": self.revision_added,
            "active": self.active,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class BanPolicySnapshot:
    """Immutable versioned policy state broadcast across downstream modules."""

    revision: int
    config_hash: str
    banned_lots: dict[str, str]
    circuit_open: bool
    updated_at: float

    def is_lot_banned(self, lot_id: str) -> bool:
        """Check whether lot_id is in the active banned lot map."""
        return lot_id in self.banned_lots

    def ban_reason(self, lot_id: str) -> str | None:
        """Return active ban reason code for lot_id if present."""
        return self.banned_lots.get(lot_id)

    def to_dict(self) -> dict[str, Any]:
        """Serialize policy snapshot to dictionary."""
        return {
            "revision": self.revision,
            "config_hash": self.config_hash,
            "banned_lots": dict(sorted(self.banned_lots.items())),
            "banned_count": len(self.banned_lots),
            "circuit_open": self.circuit_open,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class BanMutationRequest:
    """Optimistic-locked mutation payload to ban or restore a reagent lot."""

    lot_id: str
    reason_code: str = "COLDCHAIN_BREAK"
    excursion_temp_c: float | None = None
    expected_revision: int = 1
    operator: str = "qc-supervisor"

    @classmethod
    def from_dict(cls, payload: dict[str, Any], default_revision: int = 1) -> "BanMutationRequest":
        """Parse mutation payload from HTTP/CLI input dictionary."""
        lot_id = str(payload.get("lot_id") or "").strip()
        if not lot_id:
            raise ValueError("lot_id must be a non-empty string")
        reason = str(payload.get("reason_code") or "COLDCHAIN_BREAK").strip().upper()
        raw_temp = payload.get("excursion_temp_c")
        temp_c = float(raw_temp) if raw_temp is not None else None
        raw_rev = payload.get("expected_revision", default_revision)
        expected_rev = int(raw_rev)
        operator = str(payload.get("operator") or "qc-supervisor").strip()
        return cls(
            lot_id=lot_id,
            reason_code=reason,
            excursion_temp_c=temp_c,
            expected_revision=expected_rev,
            operator=operator,
        )


@dataclass(frozen=True)
class BanAuditEntry:
    """Audit trail entry recording a ban, restore, or circuit-breaker transition."""

    audit_id: int
    revision: int
    action: str
    lot_id: str
    reason_code: str
    config_hash: str
    operator: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize audit record to dictionary."""
        return {
            "audit_id": self.audit_id,
            "revision": self.revision,
            "action": self.action,
            "lot_id": self.lot_id,
            "reason_code": self.reason_code,
            "config_hash": self.config_hash,
            "operator": self.operator,
            "created_at": self.created_at,
        }


class PolicySnapshotSubscriber(Protocol):
    """Observer protocol implemented by modules receiving BanPolicySnapshot updates."""

    def apply_policy_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Apply updated policy revision and config_hash synchronously."""
