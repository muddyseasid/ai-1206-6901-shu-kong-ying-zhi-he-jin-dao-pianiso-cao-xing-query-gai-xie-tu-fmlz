"""Data contracts for release admission tickets, aligned offline eval, and rollback recall guard."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class AdmissionDecision(str, Enum):
    """Final go/no-go conclusion produced by the release admission gate."""

    GO = "GO"                       # 无环、无冲突，原样放行
    CONDITIONAL_GO = "CONDITIONAL_GO"  # 隔离环路/剔除冲突规则后可放行（须使用净化载荷）
    NO_GO = "NO_GO"                 # 存在无法安全隔离的硬阻断，整版暂缓


class SanitizationAction(str, Enum):
    """Type of sanitization applied to produce an effective (publishable) payload."""

    QUARANTINE_CYCLE_EDGES = "QUARANTINE_CYCLE_EDGES"
    REMOVE_CONFLICTING_WINDOW_RULE = "REMOVE_CONFLICTING_WINDOW_RULE"


class ReleaseAdmissionError(ValueError):
    """Raised when a release is forced without resolving a NO_GO admission finding."""

    def __init__(self, reason_codes: tuple[str, ...]) -> None:
        self.reason_codes = tuple(reason_codes)
        super().__init__(
            "Release blocked by admission gate: " + ", ".join(reason_codes)
        )


@dataclass(frozen=True)
class AliasCycleFinding:
    """Diagnostic for one cyclic alias SCC plus its in-use grade reachability verdict."""

    members: tuple[str, ...]
    representative: str
    broken_edges: tuple[tuple[str, str], ...]
    reachable_grades: tuple[str, ...]
    missing_grade_members: tuple[str, ...]
    hard_blocked: bool

    @property
    def reason_code(self) -> str:
        return (
            "ALIAS_CYCLE_GRADE_UNREACHABLE"
            if self.hard_blocked
            else "ALIAS_CYCLE_QUARANTINED"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "members": list(self.members),
            "representative": self.representative,
            "broken_edges": [f"{u}->{v}" for u, v in self.broken_edges],
            "reachable_grades": list(self.reachable_grades),
            "missing_grade_members": list(self.missing_grade_members),
            "hard_blocked": self.hard_blocked,
        }


@dataclass(frozen=True)
class CoatingWindowFinding:
    """Diagnostic for an invalid or overlapping coating gate window rule."""

    rule_a: str
    rule_b: str | None
    coating_class: str
    cut_mode: str
    reason_code: str
    overlap_start_utc: str | None = None
    overlap_end_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "rule_a": self.rule_a,
            "rule_b": self.rule_b,
            "coating_class": self.coating_class,
            "cut_mode": self.cut_mode,
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
        }


@dataclass(frozen=True)
class SanitizationRecord:
    """Single deterministic change applied while building the effective payload."""

    action: SanitizationAction
    reason_code: str
    affected_items: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "reason_code": self.reason_code,
            "affected_items": list(self.affected_items),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReleaseAdmissionTicket:
    """Release entry conclusion with recall basis, diagnostics, and sanitized effective payload."""

    edition_id: str
    candidate_config_hash: str
    effective_config_hash: str
    decision: AdmissionDecision
    recall_basis: tuple[str, ...]
    alias_cycle_findings: tuple[AliasCycleFinding, ...]
    coating_window_findings: tuple[CoatingWindowFinding, ...]
    sanitization: tuple[SanitizationRecord, ...]
    effective_payload: dict[str, Any]
    removed_alias_edge_count: int
    removed_window_rule_count: int
    evaluated_at_utc: str

    @property
    def can_publish_raw(self) -> bool:
        """True only when the untouched candidate payload is itself safe to activate."""
        return self.decision is AdmissionDecision.GO

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "decision": self.decision.value,
            "candidate_config_hash": self.candidate_config_hash,
            "effective_config_hash": self.effective_config_hash,
            "recall_basis": list(self.recall_basis),
            "alias_cycle_findings": [f.to_dict() for f in self.alias_cycle_findings],
            "coating_window_findings": [f.to_dict() for f in self.coating_window_findings],
            "sanitization": [s.to_dict() for s in self.sanitization],
            "removed_alias_edge_count": self.removed_alias_edge_count,
            "removed_window_rule_count": self.removed_window_rule_count,
            "effective_payload_alias_edges": len(
                self.effective_payload.get("alias_edges", [])
            ),
            "effective_payload_gate_windows": len(
                self.effective_payload.get("gate_windows", [])
            ),
            "evaluated_at_utc": self.evaluated_at_utc,
        }


@dataclass(frozen=True)
class PipelineEvalCase:
    """One fixed-input offline evaluation case executed through the online rewrite pipeline."""

    query_id: str
    raw_query: str
    relevance: dict[str, float]
    bucket: str = "default"
    cut_mode: str | None = None
    workpiece_group: str | None = None
    eval_time_utc: str | None = None
    candidate_logits: dict[str, float] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PipelineEvalCase":
        return cls(
            query_id=str(data["query_id"]),
            raw_query=str(data["raw_query"]),
            relevance={
                str(k): float(v) for k, v in (data.get("relevance") or {}).items()
            },
            bucket=str(data.get("bucket", "default")),
            cut_mode=data.get("cut_mode"),
            workpiece_group=data.get("workpiece_group"),
            eval_time_utc=data.get("eval_time_utc"),
            candidate_logits=data.get("candidate_logits"),
        )


@dataclass(frozen=True)
class OfflineEvalAlignmentReport:
    """Evidence that offline predictions were produced by the same pipeline/config as online."""

    config_hash: str
    edition_id: str
    online_code_path: str
    pipeline_aligned: bool
    case_count: int
    eval_report: dict[str, Any]
    per_case_outputs: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "online_code_path": self.online_code_path,
            "pipeline_aligned": self.pipeline_aligned,
            "case_count": self.case_count,
            "eval_report": self.eval_report,
            "per_case_outputs": list(self.per_case_outputs),
        }


@dataclass(frozen=True)
class RecallSnapshot:
    """Deterministic fixed-input rewrite/recall output bound to one dictionary config_hash."""

    request_id: str
    raw_query: str
    config_hash: str
    edition_id: str
    canonical_targets: tuple[str, ...]
    top_candidate: str | None
    decision_status: str
    blocked_reason: str
    nose_radius_mm: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "raw_query": self.raw_query,
            "config_hash": self.config_hash,
            "edition_id": self.edition_id,
            "canonical_targets": list(self.canonical_targets),
            "top_candidate": self.top_candidate,
            "decision_status": self.decision_status,
            "blocked_reason": self.blocked_reason,
            "nose_radius_mm": self.nose_radius_mm,
        }


@dataclass(frozen=True)
class RecallConsistencyReport:
    """Rollback verification verdict comparing fixed-input recall before change vs after rollback."""

    baseline_config_hash: str
    current_config_hash: str
    consistent: bool
    compared_fields: tuple[str, ...]
    mismatches: tuple[dict[str, Any], ...]
    snapshots: tuple[RecallSnapshot, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_config_hash": self.baseline_config_hash,
            "current_config_hash": self.current_config_hash,
            "consistent": self.consistent,
            "compared_fields": list(self.compared_fields),
            "mismatch_count": len(self.mismatches),
            "mismatches": list(self.mismatches),
            "snapshots": [s.to_dict() for s in self.snapshots],
        }
