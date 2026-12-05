"""Service facade for M7 repair recall audit ledger persistence and atomic export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from drone_part_recall.airspace_mod_blocker.contracts import AirspaceBlockResult
from drone_part_recall.core.drone_wal_db import (
    DroneWalDatabase,
    canonical_sha256,
    utc_now_iso,
)
from drone_part_recall.firmware_gate_cache.contracts import FirmwareGateSnapshot
from drone_part_recall.pilot_click_debias.contracts import DebiasedRecallResult
from drone_part_recall.repair_recall_ledger.audit_exporter import (
    RecallAuditRepository,
    verify_recall_conservation,
)
from drone_part_recall.repair_recall_ledger.contracts import (
    AuditExportManifest,
    RecallAuditRecord,
    ReplayAuditContext,
)


class RepairRecallLedgerService:
    """Records auditable recall outcomes, verifies conservation, and exports atomic JSON reports."""

    def __init__(
        self,
        database: DroneWalDatabase,
        default_export_dir: str | Path | None = None,
    ) -> None:
        self._db = database
        self._repo = RecallAuditRepository(database)
        self._default_export_dir = Path(default_export_dir) if default_export_dir else None

    def record_pipeline_audit(
        self,
        pilot_id: str,
        block_result: AirspaceBlockResult,
        debiased_result: DebiasedRecallResult,
        policy_snapshot: FirmwareGateSnapshot,
        strict_conservation: bool = True,
        replay: ReplayAuditContext | None = None,
    ) -> RecallAuditRecord:
        """Verify conservation and persist recall + blocked-mod ticket audit trail in WAL.

        When ``replay`` is supplied the entry is attributed as a replay: the original query
        text/time are carried over verbatim and a distinct audit_id is always minted, so
        repeated replays append new records instead of overwriting prior audit ownership.
        """
        conservation = verify_recall_conservation(
            block_result=block_result,
            debiased_result=debiased_result,
            policy_snapshot=policy_snapshot,
        )
        if strict_conservation and not conservation.conservation_ok:
            raise ValueError(
                "Recall conservation check failed: " + "; ".join(conservation.violations)
            )

        now = utc_now_iso()
        replay_mode = replay.replay_mode if replay is not None else "live"
        seed = {
            "query_id": block_result.query_id,
            "pilot_id": pilot_id,
            "policy_version": policy_snapshot.version,
            "recorded_at": now,
            "approved": [p.sku for p in block_result.approved_parts],
            "blocked": [t.sku for t in block_result.blocked_tickets],
            "replay_mode": replay_mode,
            "replay_of_policy_version": replay.replay_of_policy_version if replay else None,
            "replay_of_audit_id": replay.replay_of_audit_id if replay else None,
        }
        audit_id = f"AUD-{canonical_sha256(seed)[:14].upper()}"
        record = RecallAuditRecord(
            audit_id=audit_id,
            query_id=block_result.query_id,
            pilot_id=pilot_id,
            airframe_model=block_result.airframe_model,
            firmware_version=block_result.firmware_version,
            airspace_zone=block_result.airspace_zone,
            policy_key=policy_snapshot.policy_key,
            policy_version=policy_snapshot.version,
            config_digest=policy_snapshot.config_digest,
            conservation=conservation,
            debiased_parts=tuple(c.to_dict() for c in debiased_result.candidates),
            blocked_tickets=tuple(t.to_dict() for t in block_result.blocked_tickets),
            recorded_at=now,
            query_text=replay.query_text if replay is not None else "",
            query_time=replay.query_time if replay is not None else "",
            replay_mode=replay_mode,
            replay_of_policy_version=replay.replay_of_policy_version if replay else None,
            replay_of_audit_id=replay.replay_of_audit_id if replay else None,
            historical_audit_id=replay.historical_audit_id if replay else None,
            replayed_by=replay.replayed_by if replay else "",
        )
        self._repo.persist_record(record)
        return record

    def export_audit_json(
        self,
        record: RecallAuditRecord,
        export_dir: str | Path | None = None,
    ) -> AuditExportManifest:
        target_dir = Path(export_dir) if export_dir else self._default_export_dir
        if target_dir is None:
            raise ValueError("export_dir must be specified when no default_export_dir is configured")
        return self._repo.export_record_atomic(record, target_dir)

    def get_audit_record(self, audit_id: str) -> dict[str, Any] | None:
        return self._repo.fetch_by_audit_id(audit_id)

    def find_latest_live_audit(
        self,
        query_id: str,
        policy_version: int | None = None,
        exclude_audit_id: str | None = None,
    ) -> dict[str, Any] | None:
        return self._repo.find_latest_live_audit(
            query_id=query_id,
            policy_version=policy_version,
            exclude_audit_id=exclude_audit_id,
        )

    def list_recent_audits(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._repo.list_recent(limit=limit)

    def list_blocked_tickets(self, audit_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.list_blocked_tickets(audit_id=audit_id, limit=limit)
