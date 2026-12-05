"""Public data contracts for historical/current dual-version recall replay."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class ReplayVersionPin:
    """One policy version selected for replay, either archived ('historical') or live ('current')."""

    label: str
    policy_version: int
    config_digest: str
    audit_id: str
    degraded_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "policy_version": self.policy_version,
            "config_digest": self.config_digest,
            "audit_id": self.audit_id,
            "degraded_mode": self.degraded_mode,
        }


@dataclass(frozen=True)
class TicketDelta:
    """Structured difference in one blocked-mod ticket between replay versions."""

    sku: str
    block_category: str
    rule_id: str
    reason: str
    from_version: int | None
    to_version: int | None
    change: str  # added | removed | changed

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "block_category": self.block_category,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "change": self.change,
        }


@dataclass(frozen=True)
class RankingDelta:
    """Movement of a single SKU between the two replay rankings."""

    sku: str
    from_rank: int | None
    to_rank: int | None
    rank_shift: int | None
    change: str  # added | removed | up | down | unchanged

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "from_rank": self.from_rank,
            "to_rank": self.to_rank,
            "rank_shift": self.rank_shift,
            "change": self.change,
        }


@dataclass(frozen=True)
class ReplayDiff:
    """Ranking and blocked-ticket differences between the two replayed versions."""

    ranking_delta: tuple[RankingDelta, ...] = field(default_factory=tuple)
    ticket_delta: tuple[TicketDelta, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ranking_delta": [r.to_dict() for r in self.ranking_delta],
            "ticket_delta": [t.to_dict() for t in self.ticket_delta],
        }


@dataclass(frozen=True)
class DualVersionReplayResult:
    """Full dual-version replay report: two pinned versions, their audits, and the diff."""

    policy_key: str
    query_id: str
    query_text: str
    query_time: str
    historical_version: int
    current_version: int
    historical: ReplayVersionPin
    current: ReplayVersionPin
    diff: ReplayDiff
    historical_fingerprint_match: bool | None = None
    output_path: str | None = None
    report_checksum_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_key": self.policy_key,
            "query_id": self.query_id,
            "query_text": self.query_text,
            "query_time": self.query_time,
            "historical_version": self.historical_version,
            "current_version": self.current_version,
            "historical": self.historical.to_dict(),
            "current": self.current.to_dict(),
            "diff": self.diff.to_dict(),
            "historical_fingerprint_match": self.historical_fingerprint_match,
            "output_path": self.output_path,
            "report_checksum_sha256": self.report_checksum_sha256,
        }


def replay_query_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Build a replay-stable pipeline payload from a request.

    Strips the exporter flag so a replay re-executes the recall only; the live request's
    original query text and query time are carried through unchanged.
    """
    cloned = dict(payload)
    cloned.pop("export_report", None)
    return cloned
