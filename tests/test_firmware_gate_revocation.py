"""Tests for M6 rule revocation, rollback-with-supersede, and archived snapshot replay."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from drone_part_recall.core.drone_wal_db import DroneWalDatabase
from drone_part_recall.firmware_gate_cache import (
    FirmwareGateCacheService,
    FirmwareGateUpdateRequest,
    FirmwareGateVersionConflictError,
)


def _policy_seed() -> dict:
    return {
        "policy_key": "ag-drone-revoke-test",
        "initial_version": 1,
        "airframe_firmware_rules": {
            "T50": {"min_firmware": "01.02.0400", "max_firmware": "02.08.9999", "allowed_bus_voltages_v": [52.0]}
        },
        "banned_mod_skus": ["MOD-RNG-9000"],
        "airspace_ban_rules": [
            {
                "rule_id": "RULE-ALLOW-90",
                "priority": 90,
                "action": "ALLOW",
                "airspace_zone": "HEILONGJIANG-NORTH",
                "airframe_models": ["T50"],
                "mod_tags": ["overload_tank"],
                "effective_from": "2026-04-01T00:00:00+08:00",
                "effective_until": "2026-10-01T00:00:00+08:00",
                "reason": "Provincial trial allowance",
            },
            {
                "rule_id": "RULE-DENY-90",
                "priority": 90,
                "action": "DENY",
                "airspace_zone": "*",
                "airframe_models": ["T50"],
                "mod_tags": ["overload_tank"],
                "effective_from": "2026-01-01T00:00:00+08:00",
                "effective_until": None,
                "reason": "National overload ban",
            },
        ],
        "channel_weights": {"airframe_bm25": 0.52, "compat_vector": 0.48},
    }


class TestFirmwareGateRevocation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DroneWalDatabase(Path(self._tmp.name) / "revoke.db")
        self.svc = FirmwareGateCacheService(self.db, policy_key="ag-drone-revoke-test")
        self.svc.bootstrap_from_dict(_policy_seed())
        self.seen: list = []
        self.svc.register_invalidation_listener(self.seen.append)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_revoking_allow_rule_retires_it_and_bumps_version(self) -> None:
        v2 = self.svc.update_gate(
            FirmwareGateUpdateRequest(
                policy_key="ag-drone-revoke-test",
                expected_version=1,
                updated_by="safety-ops",
                change_note="Retire provincial allowance",
                revoke_airspace_rule_ids=("RULE-ALLOW-90",),
            )
        )
        self.assertEqual(v2.version, 2)
        allow_rule = next(r for r in v2.airspace_ban_rules if r.rule_id == "RULE-ALLOW-90")
        self.assertIsNotNone(allow_rule.revoked_at)
        self.assertEqual(allow_rule.revoked_by, "safety-ops")
        self.assertEqual(allow_rule.revocation_note, "Retire provincial allowance")
        # The deny rule is untouched
        deny_rule = next(r for r in v2.airspace_ban_rules if r.rule_id == "RULE-DENY-90")
        self.assertIsNone(deny_rule.revoked_at)
        # Invalidation listener fired (M3 cache must flush on revocation)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(self.seen[0].version, 2)
        # Revocation changes the digest so downstream caches cannot serve stale results
        self.assertNotEqual(v2.config_digest, self.svc.fetch_historical_snapshot(1).config_digest)

    def test_revoking_unknown_rule_fails_without_bumping_version(self) -> None:
        with self.assertRaises(KeyError):
            self.svc.update_gate(
                FirmwareGateUpdateRequest(
                    policy_key="ag-drone-revoke-test",
                    expected_version=1,
                    updated_by="ops",
                    change_note="bogus",
                    revoke_airspace_rule_ids=("RULE-DOES-NOT-EXIST",),
                )
            )
        active = self.svc.get_active_snapshot(refresh=True)
        self.assertEqual(active.version, 1)
        self.assertEqual(self.svc.list_version_history()[0]["version"], 1)

    def test_stale_revocation_write_rejected_by_optimistic_lock(self) -> None:
        self.svc.update_gate(
            FirmwareGateUpdateRequest(
                policy_key="ag-drone-revoke-test",
                expected_version=1,
                updated_by="ops-a",
                change_note="revoke allow",
                revoke_airspace_rule_ids=("RULE-ALLOW-90",),
            )
        )
        with self.assertRaises(FirmwareGateVersionConflictError) as ctx:
            self.svc.update_gate(
                FirmwareGateUpdateRequest(
                    policy_key="ag-drone-revoke-test",
                    expected_version=1,
                    updated_by="ops-b",
                    change_note="revoke deny",
                    revoke_airspace_rule_ids=("RULE-DENY-90",),
                )
            )
        self.assertEqual(ctx.exception.actual_version, 2)
        active = self.svc.get_active_snapshot(refresh=True)
        deny_rule = next(r for r in active.airspace_ban_rules if r.rule_id == "RULE-DENY-90")
        self.assertIsNone(deny_rule.revoked_at)


class TestFirmwareGateRollback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DroneWalDatabase(Path(self._tmp.name) / "rollback.db")
        self.svc = FirmwareGateCacheService(self.db, policy_key="ag-drone-revoke-test")
        self.svc.bootstrap_from_dict(_policy_seed())
        self.seen: list = []
        self.svc.register_invalidation_listener(self.seen.append)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rollback_restores_payload_as_new_version_and_invalidates_cache(self) -> None:
        v2 = self.svc.update_gate(
            FirmwareGateUpdateRequest(
                policy_key="ag-drone-revoke-test",
                expected_version=1,
                updated_by="ops",
                change_note="revoke allow + ban extra sku",
                revoke_airspace_rule_ids=("RULE-ALLOW-90",),
                add_banned_skus=("MOD-EXTRA-01",),
            )
        )
        self.assertIn("MOD-EXTRA-01", v2.banned_mod_skus)
        self.assertEqual(len(self.seen), 1)

        v3 = self.svc.rollback_to_version(
            target_version=1,
            expected_version=2,
            updated_by="incident-commander",
            change_note="Rollback to pre-revocation policy",
        )
        self.assertEqual(v3.version, 3)
        self.assertNotIn("MOD-EXTRA-01", v3.banned_mod_skus)
        self.assertEqual(v3.airframe_firmware_rules["T50"].min_firmware, "01.02.0400")
        # Cache invalidation fired again on rollback, not just on forward update
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(self.seen[-1].version, 3)
        # History preserves all three immutable versions
        self.assertEqual([h["version"] for h in self.svc.list_version_history()], [1, 2, 3])

    def test_rollback_retires_rules_absent_from_target_as_superseded(self) -> None:
        self.svc.update_gate(
            FirmwareGateUpdateRequest(
                policy_key="ag-drone-revoke-test",
                expected_version=1,
                updated_by="ops",
                change_note="add emergency rule",
                add_airspace_rules=(
                    {
                        "rule_id": "RULE-EMERGENCY-99",
                        "priority": 99,
                        "action": "DENY",
                        "airspace_zone": "*",
                        "airframe_models": ["*"],
                        "mod_tags": ["emergency_grounding"],
                        "effective_from": "2026-06-01T00:00:00Z",
                        "effective_until": None,
                        "reason": "Emergency grounding rule present only in v2",
                    },
                ),
            )
        )
        v3 = self.svc.rollback_to_version(
            target_version=1,
            expected_version=2,
            updated_by="admin",
            change_note="rollback drops emergency rule",
        )
        retired = next(
            (r for r in v3.airspace_ban_rules if r.rule_id == "RULE-EMERGENCY-99"),
            None,
        )
        # Rule is not silently deleted: it stays with an explicit revocation/supersede trail
        self.assertIsNotNone(retired)
        self.assertIsNotNone(retired.revoked_at)
        self.assertEqual(retired.superseded_by, "POLICY-V3")
        self.assertEqual(retired.revoked_by, "admin")

    def test_rollback_to_missing_version_raises_and_keeps_state(self) -> None:
        with self.assertRaises(KeyError):
            self.svc.rollback_to_version(
                target_version=42,
                expected_version=1,
                updated_by="admin",
                change_note="nope",
            )
        self.assertEqual(self.svc.get_active_snapshot(refresh=True).version, 1)

    def test_stale_rollback_rejected(self) -> None:
        self.svc.update_gate(
            FirmwareGateUpdateRequest(
                policy_key="ag-drone-revoke-test",
                expected_version=1,
                updated_by="ops",
                change_note="v2 change",
                add_banned_skus=("MOD-X",),
            )
        )
        with self.assertRaises(FirmwareGateVersionConflictError):
            self.svc.rollback_to_version(
                target_version=1,
                expected_version=1,
                updated_by="admin",
                change_note="stale rollback",
            )

    def test_archived_snapshot_is_immutable_after_later_updates(self) -> None:
        archived_v1 = self.svc.fetch_historical_snapshot(1)
        digest_v1 = archived_v1.config_digest
        self.svc.update_gate(
            FirmwareGateUpdateRequest(
                policy_key="ag-drone-revoke-test",
                expected_version=1,
                updated_by="ops",
                change_note="forward change",
                add_banned_skus=("MOD-NEW",),
            )
        )
        reread = self.svc.fetch_historical_snapshot(1)
        self.assertEqual(reread.config_digest, digest_v1)
        self.assertNotIn("MOD-NEW", reread.banned_mod_skus)
        with self.assertRaises(LookupError):
            self.svc.fetch_historical_snapshot(77)


if __name__ == "__main__":
    unittest.main()
