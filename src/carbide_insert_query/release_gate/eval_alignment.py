"""Offline evaluation that reuses the exact online rewrite pipeline and active config_hash."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from carbide_insert_query.carbide_eval_probe import CarbideEvalProbeService
from carbide_insert_query.release_gate.contracts import (
    OfflineEvalAlignmentReport,
    PipelineEvalCase,
)

if TYPE_CHECKING:  # avoid circular import at module load time
    from carbide_insert_query.pipeline import CarbideQueryPipeline

ONLINE_CODE_PATH = (
    "carbide_insert_query.pipeline.CarbideQueryPipeline.process_query"
)


class AlignedOfflineEvalService:
    """Runs fixed-input cases through the online pipeline and feeds outputs to the MRR/NDCG probe."""

    def __init__(self, pipeline: "CarbideQueryPipeline") -> None:
        self.pipeline = pipeline
        self.probe = CarbideEvalProbeService(
            default_k=int(pipeline.policy.get("eval", {}).get("default_k", 5))
        )

    @staticmethod
    def _ranked_candidates(process_output: dict[str, Any]) -> tuple[str, ...]:
        """Extract the deterministic ranked candidate list produced by the online pipeline."""
        calibration = process_output.get("calibration") or {}
        ranked = calibration.get("ranked_candidates") or []
        return tuple(str(item.get("candidate")) for item in ranked if item.get("candidate"))

    def evaluate_aligned(
        self,
        cases: list[PipelineEvalCase | dict[str, Any]],
        k: int | None = None,
        edition_id: str | None = None,
    ) -> OfflineEvalAlignmentReport:
        """Execute each case via process_query (same lexer/DAG/gate/calibration path as online)."""
        normalized_cases = [
            c if isinstance(c, PipelineEvalCase) else PipelineEvalCase.from_dict(c)
            for c in cases
        ]

        probe_cases: list[dict[str, Any]] = []
        per_case_outputs: list[dict[str, Any]] = []
        observed_hashes: set[str] = set()
        observed_editions: set[str] = set()

        for case in normalized_cases:
            fixed_request_id = f"eval-{case.query_id}"
            output = self.pipeline.process_query(
                raw_query=case.raw_query,
                cut_mode=case.cut_mode,
                workpiece_group=case.workpiece_group,
                request_id=fixed_request_id,
                eval_time_utc=case.eval_time_utc,
                candidate_logits=case.candidate_logits,
                use_receipt_cache=False,
            )
            predicted = self._ranked_candidates(output)
            observed_hashes.add(str(output["config_hash"]))
            observed_editions.add(str(output["edition_id"]))
            probe_cases.append(
                {
                    "query_id": case.query_id,
                    "bucket": case.bucket,
                    "predicted_ids": list(predicted),
                    "relevance": dict(case.relevance),
                }
            )
            per_case_outputs.append(
                {
                    "query_id": case.query_id,
                    "request_id": fixed_request_id,
                    "edition_id": output["edition_id"],
                    "config_hash": output["config_hash"],
                    "predicted_ids": list(predicted),
                    "canonical_targets": output.get("canonical_targets", []),
                    "decision_status": output["decision_status"],
                    "blocked_reason": output["blocked_reason"],
                    "cache_hit": bool(output.get("receipt_cache_hit")),
                }
            )

        eval_report = self.probe.evaluate_dataset(probe_cases, k=k).to_dict()

        if edition_id is not None:
            observed_editions.add(edition_id)
        aligned = len(observed_hashes) == 1 and all(
            not item["cache_hit"] for item in per_case_outputs
        )
        return OfflineEvalAlignmentReport(
            config_hash=next(iter(observed_hashes)) if observed_hashes else "",
            edition_id=next(iter(observed_editions)) if observed_editions else "",
            online_code_path=ONLINE_CODE_PATH,
            pipeline_aligned=aligned,
            case_count=len(normalized_cases),
            eval_report=eval_report,
            per_case_outputs=tuple(per_case_outputs),
        )
