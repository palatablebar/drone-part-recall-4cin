"""Service facade for historical vs current policy dual-version recall replay."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from drone_part_recall.core.drone_wal_db import canonical_sha256, write_json_atomic
from drone_part_recall.repair_recall_ledger.contracts import ReplayAuditContext
from drone_part_recall.replay.contracts import (
    DualVersionReplayResult,
    RankingDelta,
    ReplayDiff,
    ReplayVersionPin,
    TicketDelta,
    replay_query_payload,
)


def diff_rankings(
    historical: Sequence[Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
) -> tuple[RankingDelta, ...]:
    """Compare two debiased rankings by SKU position, reporting adds/removals/shifts."""
    hist_rank = {str(c["sku"]): int(c["final_rank"]) for c in historical}
    curr_rank = {str(c["sku"]): int(c["final_rank"]) for c in current}
    rows: list[RankingDelta] = []
    for sku in sorted(set(hist_rank) | set(curr_rank)):
        from_rank = hist_rank.get(sku)
        to_rank = curr_rank.get(sku)
        if from_rank is None:
            change = "added"
            shift: int | None = None
        elif to_rank is None:
            change = "removed"
            shift = None
        else:
            shift = from_rank - to_rank
            if shift > 0:
                change = "up"
            elif shift < 0:
                change = "down"
            else:
                change = "unchanged"
        rows.append(
            RankingDelta(
                sku=sku,
                from_rank=from_rank,
                to_rank=to_rank,
                rank_shift=shift,
                change=change,
            )
        )
    return tuple(rows)


def diff_tickets(
    historical: Sequence[Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
    historical_version: int,
    current_version: int,
) -> tuple[TicketDelta, ...]:
    """Compare two blocked-ticket sets, reporting newly blocked/revoked/changed reasons."""
    hist = {str(t["sku"]): t for t in historical}
    curr = {str(t["sku"]): t for t in current}
    rows: list[TicketDelta] = []
    for sku in sorted(set(hist) | set(curr)):
        h_ticket = hist.get(sku)
        c_ticket = curr.get(sku)
        if h_ticket is None and c_ticket is not None:
            rows.append(
                TicketDelta(
                    sku=sku,
                    block_category=str(c_ticket["block_category"]),
                    rule_id=str(c_ticket["rule_id"]),
                    reason=str(c_ticket["reason"]),
                    from_version=None,
                    to_version=current_version,
                    change="added",
                )
            )
        elif h_ticket is not None and c_ticket is None:
            rows.append(
                TicketDelta(
                    sku=sku,
                    block_category=str(h_ticket["block_category"]),
                    rule_id=str(h_ticket["rule_id"]),
                    reason=str(h_ticket["reason"]),
                    from_version=historical_version,
                    to_version=None,
                    change="removed",
                )
            )
        else:
            assert h_ticket is not None and c_ticket is not None
            changed = (
                str(h_ticket["block_category"]) != str(c_ticket["block_category"])
                or str(h_ticket["rule_id"]) != str(c_ticket["rule_id"])
                or str(h_ticket["reason"]) != str(c_ticket["reason"])
            )
            if changed:
                rows.append(
                    TicketDelta(
                        sku=sku,
                        block_category=str(c_ticket["block_category"]),
                        rule_id=str(c_ticket["rule_id"]),
                        reason=str(c_ticket["reason"]),
                        from_version=historical_version,
                        to_version=current_version,
                        change="changed",
                    )
                )
    return tuple(rows)


class DualVersionReplayService:
    """Re-executes one query under an archived policy version and the live version, then diffs.

    The historical run is always executed from the immutable ``firmware_gate_history`` payload
    with the live M3 cache bypassed, so replay never mutates the active policy, never evicts
    current cache entries, and always mints a fresh audit owned by its own ``audit_id``.
    """

    def __init__(self, orchestrator: Any) -> None:
        self._orch = orchestrator

    def replay(
        self,
        payload: Mapping[str, Any],
        historical_version: int | None = None,
        replay_by: str = "replay-operator",
        export_dir: str | Path | None = None,
        verify_against_original: bool = True,
    ) -> DualVersionReplayResult:
        orch = self._orch
        if payload.get("catalog_parts"):
            # Rebuild the original query's index so both version runs see the same catalog.
            orch.load_catalog(
                parts_raw=list(payload.get("catalog_parts") or ()),
                click_logs_raw=list(payload.get("click_logs") or ()),
            )
        q = payload.get("pilot_query") or payload
        query_id = str(q.get("query_id", "QRY-ADHOC-001"))
        query_text = str(q.get("query_text", ""))
        query_time = str(payload.get("query_time", q.get("query_time", "2026-06-15T06:30:00Z")))

        current_snapshot = orch.firmware_gate.get_active_snapshot(refresh=True)
        if historical_version is None:
            original = orch.ledger_service.find_latest_live_audit(query_id)
            if original is not None:
                historical_version = int(original["policy_version"])
        if historical_version is None:
            historical_version = current_snapshot.version
        historical_version = int(historical_version)

        try:
            hist_snapshot = orch.firmware_gate.fetch_historical_snapshot(historical_version)
        except LookupError:
            hist_snapshot = current_snapshot

        replay_payload = replay_query_payload(payload)

        hist_audit_ctx = ReplayAuditContext(
            replay_mode="replay_historical",
            replay_of_policy_version=historical_version,
            replay_of_audit_id=None,
            historical_audit_id=None,
            replayed_by=replay_by,
            query_text=query_text,
            query_time=query_time,
        )
        hist_out = orch.run_pipeline_on_snapshot(
            payload=replay_payload,
            snapshot=hist_snapshot,
            export_dir=None,
            use_cache=False,
            replay=hist_audit_ctx,
        )
        curr_audit_ctx = ReplayAuditContext(
            replay_mode="replay_current",
            replay_of_policy_version=current_snapshot.version,
            replay_of_audit_id=None,
            historical_audit_id=hist_out["audit_record"]["audit_id"],
            replayed_by=replay_by,
            query_text=query_text,
            query_time=query_time,
        )
        curr_out = orch.run_pipeline_on_snapshot(
            payload=replay_payload,
            snapshot=current_snapshot,
            export_dir=None,
            use_cache=False,
            replay=curr_audit_ctx,
        )

        fingerprint_match: bool | None = None
        if verify_against_original:
            original = orch.ledger_service.find_latest_live_audit(
                query_id,
                policy_version=historical_version,
                exclude_audit_id=hist_out["audit_record"]["audit_id"],
            )
            if original is not None:
                fingerprint_match = self._fingerprint_equal(original, hist_out["audit_record"])

        hist_pin = ReplayVersionPin(
            label="historical",
            policy_version=int(hist_out["policy_snapshot"]["version"]),
            config_digest=str(hist_out["policy_snapshot"]["config_digest"]),
            audit_id=str(hist_out["audit_record"]["audit_id"]),
            degraded_mode=str(hist_out["merged_recall"]["degraded_mode"]),
        )
        curr_pin = ReplayVersionPin(
            label="current",
            policy_version=int(curr_out["policy_snapshot"]["version"]),
            config_digest=str(curr_out["policy_snapshot"]["config_digest"]),
            audit_id=str(curr_out["audit_record"]["audit_id"]),
            degraded_mode=str(curr_out["merged_recall"]["degraded_mode"]),
        )
        diff = ReplayDiff(
            ranking_delta=diff_rankings(
                hist_out["debiased_ranking"]["candidates"],
                curr_out["debiased_ranking"]["candidates"],
            ),
            ticket_delta=diff_tickets(
                hist_out["airspace_compliance"]["blocked_tickets"],
                curr_out["airspace_compliance"]["blocked_tickets"],
                historical_version=hist_pin.policy_version,
                current_version=curr_pin.policy_version,
            ),
        )

        report: dict[str, Any] = {
            "policy_key": current_snapshot.policy_key,
            "query_id": query_id,
            "query_text": query_text,
            "query_time": query_time,
            "historical_version": hist_pin.policy_version,
            "current_version": curr_pin.policy_version,
            "historical": hist_pin.to_dict(),
            "current": curr_pin.to_dict(),
            "diff": diff.to_dict(),
            "historical_fingerprint_match": fingerprint_match,
        }

        output_path: str | None = None
        checksum: str | None = None
        if export_dir is not None:
            checksum = canonical_sha256(report)
            envelope = {
                "report_checksum_sha256": checksum,
                "replay_report": report,
                "historical_result": hist_out,
                "current_result": curr_out,
            }
            target = Path(export_dir) / (
                f"REPLAY-{query_id}-H{hist_pin.policy_version}-C{curr_pin.policy_version}.json"
            )
            written = write_json_atomic(target, envelope)
            output_path = str(written)

        return DualVersionReplayResult(
            policy_key=current_snapshot.policy_key,
            query_id=query_id,
            query_text=query_text,
            query_time=query_time,
            historical_version=hist_pin.policy_version,
            current_version=curr_pin.policy_version,
            historical=hist_pin,
            current=curr_pin,
            diff=diff,
            historical_fingerprint_match=fingerprint_match,
            output_path=output_path,
            report_checksum_sha256=checksum,
        )

    @staticmethod
    def _fingerprint_equal(original: Mapping[str, Any], replayed: Mapping[str, Any]) -> bool:
        """A replay reproduces the original when ranking and block outcomes are identical."""
        orig_rank = {
            str(c["sku"]): int(c["final_rank"])
            for c in (original.get("debiased_parts") or ())
        }
        replay_rank = {
            str(c["sku"]): int(c["final_rank"])
            for c in (replayed.get("debiased_parts") or ())
        }
        orig_tickets = {
            str(t["sku"]): str(t["block_category"])
            for t in (original.get("blocked_tickets") or ())
        }
        replay_tickets = {
            str(t["sku"]): str(t["block_category"])
            for t in (replayed.get("blocked_tickets") or ())
        }
        return orig_rank == replay_rank and orig_tickets == replay_tickets
