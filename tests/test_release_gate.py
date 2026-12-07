"""Unit tests for the release admission gate, aligned offline eval, and rollback recall guard."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from carbide_insert_query.pipeline import CarbideQueryPipeline
from carbide_insert_query.release_gate import (
    AdmissionDecision,
    AlignedOfflineEvalService,
    RecallGuardService,
    ReleaseAdmissionError,
    ReleaseGateService,
)


class TestReleaseGateService(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = ReleaseGateService()
        self.grade_profiles = {
            "GC4325": {"coating_class": "THICK_CVD", "safe_fallback": "GC1125"},
            "GC1125": {"coating_class": "PVD_ALTIN", "safe_fallback": "GC1125"},
            "CC650": {"coating_class": "CERAMIC", "safe_fallback": "KC5010"},
        }

    def test_clean_payload_is_go_without_sanitization(self) -> None:
        payload = {
            "alias_edges": [
                {"src": "黄皮", "dst": "GC4325", "weight": 0.9, "priority": 10},
            ],
            "grade_profiles": self.grade_profiles,
            "gate_windows": [
                {
                    "rule_id": "gw-ok",
                    "coating_class": "CERAMIC",
                    "cut_mode": "INTERRUPTED",
                    "action": "BLOCK",
                    "replacement_grade": "GC1125",
                    "reason_code": "X",
                    "start_utc": "2026-01-01T00:00:00Z",
                    "end_utc": "2027-01-01T00:00:00Z",
                }
            ],
        }
        ticket = self.gate.evaluate_release("ed-clean", payload)
        self.assertEqual(ticket.decision, AdmissionDecision.GO)
        self.assertTrue(ticket.can_publish_raw)
        self.assertEqual(ticket.candidate_config_hash, ticket.effective_config_hash)
        self.assertEqual(ticket.removed_alias_edge_count, 0)
        self.assertEqual(ticket.removed_window_rule_count, 0)
        self.assertEqual(ticket.sanitization, ())

    def test_cycle_with_grade_exit_is_conditional_and_isolates_only_cycle_edges(self) -> None:
        payload = {
            "alias_edges": [
                {"src": "黄皮", "dst": "CVD厚膜", "weight": 0.9, "priority": 10},
                {"src": "CVD厚膜", "dst": "金黄厚涂层", "weight": 0.9, "priority": 9},
                {"src": "金黄厚涂层", "dst": "黄皮", "weight": 0.9, "priority": 8},
                # Exit edge toward an in-use grade (must survive quarantine).
                {"src": "CVD厚膜", "dst": "GC4325", "weight": 0.95, "priority": 12},
                # Unrelated normal slang edge (must not be blocked by the cycle).
                {"src": "黑皮", "dst": "GC1125", "weight": 0.9, "priority": 10},
            ],
            "grade_profiles": self.grade_profiles,
            "gate_windows": [],
        }
        ticket = self.gate.evaluate_release("ed-cycle-ok", payload)
        self.assertEqual(ticket.decision, AdmissionDecision.CONDITIONAL_GO)
        self.assertFalse(ticket.can_publish_raw)
        self.assertEqual(len(ticket.alias_cycle_findings), 1)
        finding = ticket.alias_cycle_findings[0]
        self.assertFalse(finding.hard_blocked)
        self.assertEqual(finding.reachable_grades, ("GC4325",))
        self.assertEqual(finding.missing_grade_members, ())
        # Only the three intra-SCC edges are quarantined; exit and normal slang edges remain.
        self.assertEqual(ticket.removed_alias_edge_count, 3)
        effective_src_dst = {
            (e["src"], e["dst"]) for e in ticket.effective_payload["alias_edges"]
        }
        self.assertIn(("CVD厚膜", "GC4325"), effective_src_dst)
        self.assertIn(("黑皮", "GC1125"), effective_src_dst)
        self.assertNotIn(("黄皮", "CVD厚膜"), effective_src_dst)
        self.assertNotEqual(ticket.candidate_config_hash, ticket.effective_config_hash)
        # Recall basis must document the quarantine evidence and grade reachability.
        joined = "|".join(ticket.recall_basis)
        self.assertIn("ALIAS_CYCLE_QUARANTINED", joined)
        self.assertIn("GC4325", joined)

    def test_cycle_without_any_grade_exit_is_no_go(self) -> None:
        payload = {
            "alias_edges": [
                {"src": "俗称A", "dst": "俗称B", "weight": 0.9, "priority": 10},
                {"src": "俗称B", "dst": "俗称A", "weight": 0.9, "priority": 10},
            ],
            "grade_profiles": self.grade_profiles,
            "gate_windows": [],
        }
        ticket = self.gate.evaluate_release("ed-cycle-dead", payload)
        self.assertEqual(ticket.decision, AdmissionDecision.NO_GO)
        finding = ticket.alias_cycle_findings[0]
        self.assertTrue(finding.hard_blocked)
        self.assertEqual(set(finding.missing_grade_members), {"俗称A", "俗称B"})
        self.assertEqual(finding.reachable_grades, ())
        with self.assertRaises(ReleaseAdmissionError) as ctx:
            self.gate.enforce_publishable(ticket)
        self.assertIn("ALIAS_CYCLE_GRADE_UNREACHABLE", ctx.exception.reason_codes)

    def test_overlapping_windows_are_removed_from_effective_edition(self) -> None:
        windows = [
            {
                "rule_id": "gw-a",
                "coating_class": "CERAMIC",
                "cut_mode": "INTERRUPTED",
                "action": "BLOCK",
                "replacement_grade": "GC1125",
                "reason_code": "A",
                "start_utc": "2026-06-01T00:00:00+08:00",
                "end_utc": "2026-06-30T16:00:00Z",
            },
            {
                "rule_id": "gw-b",
                "coating_class": "CERAMIC",
                "cut_mode": "INTERRUPTED",
                "action": "WARN",
                "replacement_grade": "KC5010",
                "reason_code": "B",
                "start_utc": "2026-06-15T00:00:00Z",
                "end_utc": "2026-07-15T00:00:00Z",
            },
        ]
        payload = {
            "alias_edges": [],
            "grade_profiles": self.grade_profiles,
            "gate_windows": windows,
        }
        ticket = self.gate.evaluate_release("ed-overlap", payload)
        self.assertEqual(ticket.decision, AdmissionDecision.CONDITIONAL_GO)
        self.assertEqual(ticket.removed_window_rule_count, 1)
        surviving = [w["rule_id"] for w in ticket.effective_payload["gate_windows"]]
        self.assertEqual(surviving, ["gw-a"])  # higher rule_id gw-b is deterministically dropped
        # Adjacent half-open windows must NOT be treated as conflict.
        adjacent = [
            dict(windows[0], rule_id="gw-q1", end_utc="2026-07-01T00:00:00Z"),
            dict(windows[1], rule_id="gw-q2", start_utc="2026-07-01T00:00:00Z",
                 end_utc="2027-01-01T00:00:00Z"),
        ]
        ticket_adj = self.gate.evaluate_release(
            "ed-adjacent", {**payload, "gate_windows": adjacent}
        )
        self.assertEqual(ticket_adj.decision, AdmissionDecision.GO)

    def test_naive_timestamp_window_is_hard_no_go(self) -> None:
        payload = {
            "alias_edges": [],
            "grade_profiles": self.grade_profiles,
            "gate_windows": [
                {
                    "rule_id": "gw-naive",
                    "coating_class": "CERAMIC",
                    "cut_mode": "INTERRUPTED",
                    "action": "BLOCK",
                    "replacement_grade": "GC1125",
                    "reason_code": "X",
                    "start_utc": "2026-06-01T00:00:00",  # no timezone
                    "end_utc": "2026-07-01T00:00:00Z",
                }
            ],
        }
        ticket = self.gate.evaluate_release("ed-naive", payload)
        self.assertEqual(ticket.decision, AdmissionDecision.NO_GO)
        self.assertTrue(
            ticket.coating_window_findings[0].reason_code.startswith("INVALID_GATE_WINDOW")
        )

    def test_admission_runs_are_isolated_across_distinct_payloads(self) -> None:
        # First evaluate a cyclic payload, then an unrelated self-loop payload. A shared
        # graph cache keyed by the synthetic probe hash would otherwise leak SCC structure.
        cyclic = {
            "alias_edges": [
                {"src": "黄皮", "dst": "CVD厚膜"},
                {"src": "CVD厚膜", "dst": "黄皮"},
                {"src": "CVD厚膜", "dst": "GC4325"},
            ],
            "grade_profiles": self.grade_profiles,
            "gate_windows": [],
        }
        first = self.gate.evaluate_release("ed-first", cyclic)
        self.assertEqual(first.decision, AdmissionDecision.CONDITIONAL_GO)

        self_loop = {
            "alias_edges": [
                {"src": "黑陶瓷", "dst": "黑陶瓷"},
                {"src": "黑陶瓷", "dst": "GC1125"},
            ],
            "grade_profiles": self.grade_profiles,
            "gate_windows": [],
        }
        second = self.gate.evaluate_release("ed-second", self_loop)
        self.assertEqual(second.decision, AdmissionDecision.CONDITIONAL_GO)
        self.assertEqual(len(second.alias_cycle_findings), 1)
        self.assertEqual(second.alias_cycle_findings[0].members, ("黑陶瓷",))
        self.assertEqual(second.alias_cycle_findings[0].reachable_grades, ("GC1125",))


class TestPipelineReleaseAndRecall(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.pipeline = CarbideQueryPipeline(
            db_path=Path(self._tmp.name) / "release.sqlite3"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cyclic_payload(self) -> dict:
        import json

        doc = json.loads(
            (self.pipeline.project_root / "sample_data" / "coating_editions_dirty.json")
            .read_text(encoding="utf-8")
        )
        return dict(doc["cyclic_edition"])

    def test_publish_with_admission_uses_sanitized_payload(self) -> None:
        state = self.pipeline.vault.get_state()
        result = self.pipeline.publish_with_admission(
            edition_id="ed-cond-1",
            payload=self._cyclic_payload(),
            expected_version=state.active_version,
            description="conditional release",
        )
        self.assertEqual(result["admission_ticket"]["decision"], "CONDITIONAL_GO")
        self.assertEqual(result["published_payload_source"], "EFFECTIVE_SANITIZED")
        active = self.pipeline.vault.get_edition(
            self.pipeline.vault.get_state().active_edition_id
        )
        # No quarantined cycle edge and no conflicting rule entered the effective edition.
        edges = [(e["src"], e["dst"]) for e in active.payload["alias_edges"]]
        self.assertNotIn(("金黄厚涂层", "黄皮"), edges)
        self.assertIn(("CVD厚膜TiCN-Al2O3", "GC4325"), edges)
        self.assertEqual(active.config_hash, result["applied_config_hash"])

    def test_no_go_payload_is_rejected_until_force(self) -> None:
        dead_payload = {
            "alias_edges": [
                {"src": "俗称A", "dst": "俗称B", "weight": 0.9, "priority": 10},
                {"src": "俗称B", "dst": "俗称A", "weight": 0.9, "priority": 10},
            ],
            "grade_profiles": {"GC1125": {"coating_class": "PVD_ALTIN"}},
            "gate_windows": [],
        }
        state = self.pipeline.vault.get_state()
        with self.assertRaises(ReleaseAdmissionError):
            self.pipeline.publish_with_admission(
                edition_id="ed-dead",
                payload=dead_payload,
                expected_version=state.active_version,
            )
        # Force still raises through the same guard unless explicitly allowed; here force=True passes.
        forced = self.pipeline.publish_with_admission(
            edition_id="ed-dead-force",
            payload=dead_payload,
            expected_version=state.active_version,
            force=True,
            use_effective_payload=False,
        )
        self.assertEqual(forced["admission_ticket"]["decision"], "NO_GO")

    def test_aligned_offline_eval_uses_same_pipeline_and_config_hash(self) -> None:
        cases = [
            {
                "query_id": "align-01",
                "raw_query": "CNMG120408-PM 黄皮",
                "cut_mode": "CONTINUOUS",
                "workpiece_group": "ISO-P",
                "eval_time_utc": "2026-06-15T00:00:00Z",
                "candidate_logits": {
                    "CNMG120408-PM::GC4325": 4.2,
                    "CNMG120408-PM::GC1125": 1.1,
                },
                "relevance": {"CNMG120408-PM::GC4325": 3},
            },
            {
                "query_id": "align-empty",
                "raw_query": "家用厨房菜刀 磨刀石",
                "cut_mode": "CONTINUOUS",
                "workpiece_group": "UNKNOWN",
                "eval_time_utc": "2026-08-20T14:05:00Z",
                "candidate_logits": {
                    "CNMG120408-PM::GC4325": -498.0,
                },
                "relevance": {},
            },
        ]
        report = self.pipeline.evaluate_aligned_cases(cases, k=5)
        self.assertTrue(report["pipeline_aligned"])
        self.assertEqual(report["online_code_path"],
                         "carbide_insert_query.pipeline.CarbideQueryPipeline.process_query")
        self.assertEqual(report["case_count"], 2)
        self.assertEqual(
            report["config_hash"], self.pipeline.vault.get_state().active_config_hash
        )
        self.assertIn("eval_report", report)
        self.assertTrue(all(not o["cache_hit"] for o in report["per_case_outputs"]))

    def test_rollback_recall_consistency_for_fixed_inputs(self) -> None:
        fixed_inputs = [
            {
                "request_id": "fixed-1",
                "raw_query": "CNMG120408-PM 黄皮",
                "cut_mode": "CONTINUOUS",
                "eval_time_utc": "2026-06-15T00:00:00Z",
            },
            {
                "request_id": "fixed-2",
                "raw_query": "80度菱形 0.4刀尖 精车",
                "cut_mode": "CONTINUOUS",
                "eval_time_utc": "2026-06-15T00:00:00Z",
            },
        ]
        baseline = self.pipeline.capture_recall_snapshots(fixed_inputs)
        baseline_hash = self.pipeline.vault.get_state().active_config_hash
        # Slang nose radius must be materialized in the snapshot.
        slang_snapshot = next(s for s in baseline if s["request_id"] == "fixed-2")
        self.assertEqual(slang_snapshot["nose_radius_mm"], 0.4)

        # Publish a sanitized new edition, then roll back to the baseline edition.
        state = self.pipeline.vault.get_state()
        self.pipeline.publish_with_admission(
            edition_id="ed-mid",
            payload=self._cyclic_payload(),
            expected_version=state.active_version,
        )
        mid_state = self.pipeline.vault.get_state()
        self.pipeline.rollback_to_edition(
            target_edition_id="ed-2026-12-base",
            expected_version=mid_state.active_version,
            reason="RELEASE_RECALL_CHECK",
        )
        self.assertEqual(
            self.pipeline.vault.get_state().active_config_hash, baseline_hash
        )
        report = self.pipeline.verify_rollback_recall(baseline)
        self.assertTrue(report["consistent"])
        self.assertEqual(report["mismatch_count"], 0)
        self.assertEqual(report["current_config_hash"], baseline_hash)


if __name__ == "__main__":
    unittest.main()
