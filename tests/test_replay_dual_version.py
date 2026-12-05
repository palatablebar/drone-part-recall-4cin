"""Dual-version replay tests: archived vs live execution, diffs, cache isolation, CLI, HTTP."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from drone_part_recall.cli import DroneRecallOrchestrator, resolve_project_root
from drone_part_recall.firmware_gate_cache import FirmwareGateUpdateRequest
from drone_part_recall.replay import DualVersionReplayService, diff_rankings, diff_tickets
from drone_part_recall.server import create_server


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestDiffPrimitives(unittest.TestCase):
    def test_ranking_delta_reports_add_remove_and_shift(self) -> None:
        hist = [{"sku": "A", "final_rank": 1}, {"sku": "B", "final_rank": 2}, {"sku": "C", "final_rank": 3}]
        curr = [{"sku": "B", "final_rank": 1}, {"sku": "A", "final_rank": 2}, {"sku": "D", "final_rank": 3}]
        delta = {d.sku: d for d in diff_rankings(hist, curr)}
        self.assertEqual(delta["A"].change, "down")
        self.assertEqual(delta["A"].rank_shift, -1)
        self.assertEqual(delta["B"].change, "up")
        self.assertEqual(delta["B"].rank_shift, 1)
        self.assertEqual(delta["C"].change, "removed")
        self.assertEqual(delta["D"].change, "added")

    def test_ticket_delta_reports_added_removed_and_reason_change(self) -> None:
        hist = [
            {"sku": "X", "block_category": "banned_mod_sku", "rule_id": "BANNED-SKU-V1", "reason": "r1"},
            {"sku": "Y", "block_category": "firmware_incompatible", "rule_id": "FW-V1", "reason": "r2"},
        ]
        curr = [
            {"sku": "X", "block_category": "banned_mod_sku", "rule_id": "BANNED-SKU-V2", "reason": "r1-v2"},
            {"sku": "Z", "block_category": "airspace_rule_deny", "rule_id": "RULE-01", "reason": "r3"},
        ]
        delta = {d.sku: d for d in diff_tickets(hist, curr, historical_version=1, current_version=2)}
        self.assertEqual(delta["X"].change, "changed")
        self.assertEqual(delta["Y"].change, "removed")
        self.assertEqual(delta["Z"].change, "added")


class TestDualVersionReplay(unittest.TestCase):
    def setUp(self) -> None:
        self.root = resolve_project_root()
        self.policy_path = self.root / "configs" / "drone_compat_policy.json"
        self.payload_path = self.root / "sample_data" / "ag_drone_parts_catalog.json"
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "replay.db"
        self.export_dir = Path(self._tmp.name) / "exports"
        self.orch = DroneRecallOrchestrator.from_paths(
            db_path=self.db_path,
            policy_path=self.policy_path,
            export_dir=self.export_dir,
        )
        self.payload = json.loads(self.payload_path.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ban_blade_to_v2(self) -> None:
        self.orch.firmware_gate.update_gate(
            FirmwareGateUpdateRequest(
                policy_key=self.orch.firmware_gate.policy_key,
                expected_version=1,
                updated_by="safety-ops",
                change_note="Emergency ban third-party blade",
                add_banned_skus=("TP-T50-BLD-LITE",),
            )
        )

    def test_replay_after_ban_shows_removed_ranking_and_added_ticket(self) -> None:
        live_v1 = self.orch.execute_recall_payload(self.payload)
        self.assertEqual(live_v1["policy_snapshot"]["version"], 1)
        self.assertIn("TP-T50-BLD-LITE", {c["sku"] for c in live_v1["debiased_ranking"]["candidates"]})

        self._ban_blade_to_v2()
        result = DualVersionReplayService(self.orch).replay(
            payload=self.payload, historical_version=1, replay_by="auditor"
        )

        self.assertEqual(result.historical.policy_version, 1)
        self.assertEqual(result.current.policy_version, 2)
        # Replay reproduces the original v1 recall exactly (fingerprint match against live audit)
        self.assertTrue(result.historical_fingerprint_match)

        ranking = {d.sku: d for d in result.diff.ranking_delta}
        self.assertEqual(ranking["TP-T50-BLD-LITE"].change, "removed")
        ticket = {d.sku: d for d in result.diff.ticket_delta}
        self.assertEqual(ticket["TP-T50-BLD-LITE"].change, "added")
        self.assertEqual(ticket["TP-T50-BLD-LITE"].to_version, 2)

        # Both replay versions are audited under their own pinned versions, never the live one
        self.assertEqual(result.historical.audit_id, result.historical.audit_id)
        hist_record = self.orch.ledger_service.get_audit_record(result.historical.audit_id)
        curr_record = self.orch.ledger_service.get_audit_record(result.current.audit_id)
        self.assertEqual(hist_record["policy_version"], 1)
        self.assertEqual(curr_record["policy_version"], 2)
        self.assertEqual(hist_record["replay_mode"], "replay_historical")
        self.assertEqual(curr_record["replay_mode"], "replay_current")

    def test_replay_reflects_revoked_airspace_rule_in_both_diff_channels(self) -> None:
        """Revoking a pure airspace rule must re-judge the ticket and shift the ranking."""
        rf_payload = {
            "scenario": "rf_relay_airport_buffer",
            "query_time": "2026-07-01T00:00:00Z",
            "airspace_zone": "AIRPORT-BUFFER-5KM",
            "pilot_query": {
                "query_id": "QRY-RF-REPLAY-01",
                "pilot_id": "PILOT-RF-01",
                "airframe_model": "T50",
                "firmware_version": "01.04.0200",
                "query_text": "T50 高功率中继 通讯模块",
                "top_k": 5,
                "target_specs": {"rated_voltage_v": 52.0},
            },
            "catalog_parts": [
                {
                    "sku": "RF-RELAY-900",
                    "part_name": "T50 高功率中继通讯模块",
                    "category": "mod_kit",
                    "airframe_models": ["T50"],
                    "min_firmware": "01.02.0400",
                    "max_firmware": "02.08.9999",
                    "description": "T50 高功率中继通讯模块 机场缓冲区限用",
                    "mod_tags": ["high_power_rf"],
                    "is_banned_mod": False,
                    "manual_boost": 5.0,
                    "specs": {"rated_voltage_v": 52.0},
                },
                {
                    "sku": "OEM-T50-NOZ",
                    "part_name": "T50 原厂喷头",
                    "category": "nozzle",
                    "airframe_models": ["T50"],
                    "min_firmware": "01.02.0400",
                    "max_firmware": "02.08.9999",
                    "description": "T50 原厂喷头",
                    "mod_tags": ["oem_standard"],
                    "is_banned_mod": False,
                    "specs": {"rated_voltage_v": 52.0},
                },
            ],
            "click_logs": [],
        }
        live_v1 = self.orch.execute_recall_payload(rf_payload)
        blocked_v1 = {t["sku"] for t in live_v1["airspace_compliance"]["blocked_tickets"]}
        self.assertIn("RF-RELAY-900", blocked_v1)

        # v2 revokes the airport-buffer RF restriction (RULE-ZONE-RES-004).
        self.orch.firmware_gate.update_gate(
            FirmwareGateUpdateRequest(
                policy_key=self.orch.firmware_gate.policy_key,
                expected_version=1,
                updated_by="safety-ops",
                change_note="retire airport RF rule",
                revoke_airspace_rule_ids=("RULE-ZONE-RES-004",),
            )
        )
        result = DualVersionReplayService(self.orch).replay(
            payload=rf_payload, historical_version=1, replay_by="auditor"
        )
        ticket = {d.sku: d for d in result.diff.ticket_delta}
        self.assertEqual(ticket["RF-RELAY-900"].change, "removed")
        self.assertEqual(ticket["RF-RELAY-900"].from_version, 1)
        self.assertIsNone(ticket["RF-RELAY-900"].to_version)
        ranking = {d.sku: d for d in result.diff.ranking_delta}
        self.assertEqual(ranking["RF-RELAY-900"].change, "added")

    def test_replay_preserves_original_query_text_and_time_verbatim(self) -> None:
        result = DualVersionReplayService(self.orch).replay(
            payload=self.payload, historical_version=1, replay_by="auditor"
        )
        self.assertEqual(result.query_text, self.payload["pilot_query"]["query_text"])
        self.assertEqual(result.query_time, self.payload["query_time"])
        record = self.orch.ledger_service.get_audit_record(result.historical.audit_id)
        self.assertEqual(record["query_text"], self.payload["pilot_query"]["query_text"])
        self.assertEqual(record["query_time"], self.payload["query_time"])

    def test_replay_bypasses_and_does_not_contaminate_live_merger_cache(self) -> None:
        # Prime the live v1 cache
        self.orch.execute_recall_payload(self.payload)
        self.orch.execute_recall_payload(self.payload)
        self.assertEqual(self.orch.merger_service.cache_size, 1)

        self._ban_blade_to_v2()
        # Update already invalidated; re-prime current-version cache with a live run.
        self.orch.execute_recall_payload(self.payload)
        self.orch.execute_recall_payload(self.payload)
        self.assertEqual(self.orch.merger_service.cache_size, 1)

        DualVersionReplayService(self.orch).replay(payload=self.payload, historical_version=1)

        # Replay ran v1 with the cache disabled: the live v2 cache survives untouched,
        # and the replay's historical pass neither evicted nor repopulated any entry.
        self.assertEqual(self.orch.merger_service.cache_size, 1)
        self.assertEqual(self.orch.firmware_gate.get_active_snapshot(refresh=True).version, 2)
        self.assertEqual(self.orch.merger_service.total_evictions, 1)

    def test_replay_does_not_evict_entries_from_a_different_live_version(self) -> None:
        # Prime live cache for v1 but do NOT move the gate past it; then replay v1 and assert
        # the pre-existing live v1 entry is still served as a cache hit afterwards.
        self.orch.execute_recall_payload(self.payload)
        self.orch.execute_recall_payload(self.payload)
        self.assertEqual(self.orch.merger_service.cache_size, 1)
        DualVersionReplayService(self.orch).replay(payload=self.payload, historical_version=1)
        out = self.orch.execute_recall_payload(self.payload)
        self.assertTrue(out["merged_recall"]["cache_hit"])
        self.assertEqual(self.orch.merger_service.total_evictions, 0)

    def test_replaying_missing_archived_version_uses_current_without_crashing(self) -> None:
        result = DualVersionReplayService(self.orch).replay(
            payload=self.payload, historical_version=999, replay_by="auditor"
        )
        self.assertEqual(result.historical.policy_version, 1)
        self.assertEqual(result.current.policy_version, 1)
        self.assertTrue(
            all(d.change == "unchanged" for d in result.diff.ranking_delta)
        )
        self.assertEqual(result.diff.ticket_delta, ())

    def test_repeated_replays_do_not_overwrite_prior_audit_ownership(self) -> None:
        live = self.orch.execute_recall_payload(self.payload)
        original_audit = live["audit_record"]["audit_id"]
        original_recorded_at = live["audit_record"]["recorded_at"]

        seen_ids: set[str] = set()
        for idx in range(3):
            result = DualVersionReplayService(self.orch).replay(
                payload=self.payload, historical_version=1, replay_by=f"auditor-{idx}"
            )
            self.assertNotIn(result.historical.audit_id, seen_ids)
            seen_ids.add(result.historical.audit_id)

        preserved = self.orch.ledger_service.get_audit_record(original_audit)
        self.assertEqual(preserved["recorded_at"], original_recorded_at)
        self.assertEqual(preserved["replay_mode"], "live")
        self.assertEqual(preserved["replayed_by"], "")
        # All replay entries remain separately retrievable.
        for audit_id in seen_ids:
            self.assertIsNotNone(self.orch.ledger_service.get_audit_record(audit_id))

    def test_replay_export_writes_checksummed_envelope(self) -> None:
        result = DualVersionReplayService(self.orch).replay(
            payload=self.payload,
            historical_version=1,
            replay_by="auditor",
            export_dir=self.export_dir,
        )
        self.assertIsNotNone(result.output_path)
        parsed = json.loads(Path(str(result.output_path)).read_text(encoding="utf-8"))
        self.assertEqual(parsed["report_checksum_sha256"], result.report_checksum_sha256)
        self.assertEqual(parsed["replay_report"]["query_id"], result.query_id)
        self.assertEqual(parsed["replay_report"]["historical_version"], 1)


class TestReplayHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.root = resolve_project_root()
        self.policy_path = self.root / "configs" / "drone_compat_policy.json"
        self.normal_path = self.root / "sample_data" / "ag_drone_parts_catalog.json"
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http.db"
        self.export_dir = Path(self._tmp.name) / "exports"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_replay_and_revocation_routes(self) -> None:
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            policy_path=self.policy_path,
            catalog_path=self.normal_path,
            export_dir=self.export_dir,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            payload = json.loads(self.normal_path.read_text(encoding="utf-8"))
            st, live = _http_json(f"{base}/api/v1/recall/pipeline", method="POST", body=payload)
            self.assertEqual(st, 200)

            # Revoke the provincial ALLOW rule; MOD-OVL-75L stays blocked through the banned list.
            st, rev = _http_json(
                f"{base}/api/v1/firmware-gate/revoke-airspace-rule",
                method="POST",
                body={
                    "expected_version": 1,
                    "updated_by": "safety-http",
                    "change_note": "retire provincial allowance",
                    "revoke_airspace_rule_ids": ["RULE-PROV-SPRAY-003"],
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(rev["snapshot"]["version"], 2)
            self.assertEqual(rev["merger_cache_size"], 0)
            rule = next(r for r in rev["snapshot"]["airspace_ban_rules"] if r["rule_id"] == "RULE-PROV-SPRAY-003")
            self.assertIsNotNone(rule["revoked_at"])

            st, replay = _http_json(
                f"{base}/api/v1/recall/replay",
                method="POST",
                body={
                    **payload,
                    "historical_version": 1,
                    "replay_by": "http-auditor",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(replay["historical_version"], 1)
            self.assertEqual(replay["current_version"], 2)
            self.assertTrue(replay["historical_fingerprint_match"])
            self.assertIn("ranking_delta", replay["diff"])
            self.assertIn("ticket_delta", replay["diff"])
            self.assertNotEqual(replay["historical"]["audit_id"], replay["current"]["audit_id"])

            st, hist_snap = _http_json(f"{base}/api/v1/firmware-gate/history/1")
            self.assertEqual(st, 200)
            self.assertEqual(hist_snap["snapshot"]["version"], 1)
            st, missing = _http_json(f"{base}/api/v1/firmware-gate/history/42")
            self.assertEqual(st, 404)

            st, routes = _http_json(f"{base}/routes")
            paths = {r["path"] for r in routes["routes"]}
            self.assertIn("/api/v1/recall/replay", paths)
            self.assertIn("/api/v1/firmware-gate/rollback", paths)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_http_rollback_route_restores_archived_version(self) -> None:
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            policy_path=self.policy_path,
            catalog_path=self.normal_path,
            export_dir=self.export_dir,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            st, banned = _http_json(
                f"{base}/api/v1/firmware-gate/update",
                method="POST",
                body={"expected_version": 1, "add_banned_skus": ["MOD-NEW-77"], "updated_by": "ops"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(banned["snapshot"]["version"], 2)
            st, rolled = _http_json(
                f"{base}/api/v1/firmware-gate/rollback",
                method="POST",
                body={"expected_version": 2, "target_version": 1, "updated_by": "admin", "change_note": "rollback"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(rolled["snapshot"]["version"], 3)
            self.assertNotIn("MOD-NEW-77", rolled["snapshot"]["banned_mod_skus"])
            self.assertEqual(rolled["merger_cache_size"], 0)

            st, stale = _http_json(
                f"{base}/api/v1/firmware-gate/rollback",
                method="POST",
                body={"expected_version": 1, "target_version": 1},
            )
            self.assertEqual(st, 409)
            st, absent = _http_json(
                f"{base}/api/v1/firmware-gate/rollback",
                method="POST",
                body={"expected_version": 3, "target_version": 99},
            )
            self.assertEqual(st, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_replay_subcommand_emits_valid_json(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.root / "src")
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "drone_part_recall.cli",
                "replay",
                "--historical-version",
                "1",
                "--export-dir",
                str(self.export_dir),
            ],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed["historical_version"], 1)
        self.assertIn("diff", parsed)
        self.assertIsNotNone(parsed["output_path"])
        self.assertTrue(Path(parsed["output_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
