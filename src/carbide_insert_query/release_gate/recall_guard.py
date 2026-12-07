"""Fixed-input recall snapshots and rollback consistency verification."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from carbide_insert_query.release_gate.contracts import (
    RecallConsistencyReport,
    RecallSnapshot,
)

if TYPE_CHECKING:
    from carbide_insert_query.pipeline import CarbideQueryPipeline

# Fields that must be identical for a fixed input once the original config_hash is restored.
COMPARED_FIELDS: tuple[str, ...] = (
    "canonical_targets",
    "top_candidate",
    "decision_status",
    "blocked_reason",
    "nose_radius_mm",
)


class RecallGuardService:
    """Captures fixed-input recall outputs and verifies they reproduce after rollback."""

    def __init__(self, pipeline: "CarbideQueryPipeline") -> None:
        self.pipeline = pipeline

    def capture_snapshot(self, raw_query: str, request_id: str, **kwargs: Any) -> RecallSnapshot:
        """Run one fixed input through the online pipeline and freeze its recall output."""
        output = self.pipeline.process_query(
            raw_query=raw_query,
            request_id=request_id,
            use_receipt_cache=False,
            **kwargs,
        )
        geometry = output.get("geometry") or {}
        return RecallSnapshot(
            request_id=request_id,
            raw_query=raw_query,
            config_hash=str(output["config_hash"]),
            edition_id=str(output["edition_id"]),
            canonical_targets=tuple(output.get("canonical_targets", [])),
            top_candidate=(output.get("calibration") or {}).get("top_candidate"),
            decision_status=str(output["decision_status"]),
            blocked_reason=str(output["blocked_reason"]),
            nose_radius_mm=geometry.get("nose_radius_mm"),
        )

    def capture_many(
        self, fixed_inputs: list[dict[str, Any]]
    ) -> list[RecallSnapshot]:
        """Capture snapshots for a batch of fixed inputs deterministically."""
        snapshots: list[RecallSnapshot] = []
        for item in fixed_inputs:
            kwargs = {k: v for k, v in item.items() if k not in {"raw_query", "request_id"}}
            snapshots.append(
                self.capture_snapshot(
                    raw_query=str(item["raw_query"]),
                    request_id=str(item["request_id"]),
                    **kwargs,
                )
            )
        return snapshots

    @staticmethod
    def _snapshot_field(snapshot: RecallSnapshot, field: str) -> Any:
        value = getattr(snapshot, field)
        return list(value) if isinstance(value, tuple) else value

    def verify_rollback_consistency(
        self,
        baseline_snapshots: list[RecallSnapshot],
    ) -> RecallConsistencyReport:
        """Re-run every fixed input under the current edition and compare against the baseline."""
        baseline_hashes = {s.config_hash for s in baseline_snapshots}
        current_snapshots: list[RecallSnapshot] = []
        mismatches: list[dict[str, Any]] = []

        for baseline in baseline_snapshots:
            current = self.capture_snapshot(
                raw_query=baseline.raw_query,
                request_id=baseline.request_id,
            )
            current_snapshots.append(current)
            for field in COMPARED_FIELDS:
                before = self._snapshot_field(baseline, field)
                after = self._snapshot_field(current, field)
                if before != after:
                    mismatches.append(
                        {
                            "request_id": baseline.request_id,
                            "field": field,
                            "baseline_config_hash": baseline.config_hash,
                            "current_config_hash": current.config_hash,
                            "before": before,
                            "after": after,
                        }
                    )

        current_hashes = {s.config_hash for s in current_snapshots}
        baseline_hash = next(iter(baseline_hashes)) if len(baseline_hashes) == 1 else ""
        current_hash = next(iter(current_hashes)) if len(current_hashes) == 1 else ""
        consistent = (
            not mismatches
            and bool(baseline_snapshots)
            and baseline_hashes == current_hashes
        )
        return RecallConsistencyReport(
            baseline_config_hash=baseline_hash,
            current_config_hash=current_hash,
            consistent=consistent,
            compared_fields=COMPARED_FIELDS,
            mismatches=tuple(mismatches),
            snapshots=tuple(current_snapshots),
        )
