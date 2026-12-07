"""Release admission gate: cycle quarantine, in-use grade reachability, and window conflict isolation."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from carbide_insert_query.coating_compat_gate.service import (
    CoatingCompatGateService,
)
from carbide_insert_query.grade_alias_dag.service import GradeAliasDagService
from carbide_insert_query.release_gate.contracts import (
    AdmissionDecision,
    AliasCycleFinding,
    CoatingWindowFinding,
    ReleaseAdmissionError,
    ReleaseAdmissionTicket,
    SanitizationAction,
    SanitizationRecord,
)
from carbide_insert_query.wal_store import compute_config_hash, utc_now_iso


class ReleaseGateService:
    """Produces a go/no-go release ticket and a sanitized effective payload.

    Admission policy:
      * NO_GO: an alias SCC whose members cannot reach any in-use grade, or a
        structurally invalid coating window (naive timestamp / end<=start).
      * CONDITIONAL_GO: every cycle can be edge-quarantined while preserving an
        in-use grade path, and/or overlapping window rules can be removed. The
        effective (sanitized) payload must be used for activation.
      * GO: no cycles and no window conflicts; the raw candidate payload activates as-is.
    """

    def __init__(self, alias_dag: GradeAliasDagService | None = None) -> None:
        self.alias_dag = alias_dag or GradeAliasDagService()
        self._gate = CoatingCompatGateService(reject_overlapping_windows=True)

    # ------------------------------------------------------------------ cycles

    def analyze_alias_cycles(
        self,
        raw_edges: list[dict[str, Any]],
        in_use_grades: frozenset[str],
    ) -> tuple[list[AliasCycleFinding], set[tuple[str, str]]]:
        """Compile SCCs, report each cycle, and return the edge set to quarantine."""
        # Dedicated compiler per admission run: the shared online DAG caches graphs by
        # config_hash, so reusing one synthetic hash across distinct candidate payloads
        # would leak a previous payload's SCC structure into this verdict.
        compiler = GradeAliasDagService(self.alias_dag.config)
        compiled = compiler.compile_graph(raw_edges, config_hash="release-probe")
        quarantine_edges: set[tuple[str, str]] = set()
        findings: list[AliasCycleFinding] = []

        # Condensed DAG reachability: every SCC member maps to its representative, and the
        # representative keeps any outgoing edge toward an in-use grade (those edges are not
        # intra-cycle and therefore never quarantined).
        dag_adj: dict[str, list[str]] = defaultdict(list)
        for src, targets in compiled.adj.items():
            for dst, _weight, _priority in targets:
                dag_adj[src].append(dst)

        def dag_reachable(start: str) -> set[str]:
            seen: set[str] = set()
            queue: deque[str] = deque([start])
            grades: set[str] = set()
            while queue:
                node = queue.popleft()
                if node in seen:
                    continue
                seen.add(node)
                if node in in_use_grades:
                    grades.add(node)
                for nxt in dag_adj.get(node, ()):
                    if nxt not in seen:
                        queue.append(nxt)
            return grades

        for diag in compiled.cycles:
            for edge in diag.broken_edges:
                quarantine_edges.add(edge)

            rep_reachable = dag_reachable(diag.representative)
            # A member is covered when its SCC representative can still reach an in-use grade.
            missing = (
                sorted(diag.members) if not rep_reachable else []
            )
            findings.append(
                AliasCycleFinding(
                    members=tuple(sorted(diag.members)),
                    representative=diag.representative,
                    broken_edges=tuple(sorted(diag.broken_edges)),
                    reachable_grades=tuple(sorted(rep_reachable)),
                    missing_grade_members=tuple(missing),
                    hard_blocked=bool(missing),
                )
            )
        return findings, quarantine_edges

    # ------------------------------------------------------------- gate windows

    def analyze_gate_windows(
        self, raw_windows: list[dict[str, Any]]
    ) -> tuple[list[CoatingWindowFinding], set[str]]:
        """Validate windows and return overlap findings plus rule ids to remove."""
        findings: list[CoatingWindowFinding] = []
        rules_by_id: dict[str, Any] = {}

        for item in raw_windows:
            rule_id = str(item.get("rule_id"))
            try:
                rule = self._gate.parse_rules([item])[0]
            except Exception as exc:  # naive tz / end<=start -> hard NO_GO
                findings.append(
                    CoatingWindowFinding(
                        rule_a=rule_id,
                        rule_b=None,
                        coating_class=str(item.get("coating_class", "UNKNOWN")),
                        cut_mode=str(item.get("cut_mode", "UNKNOWN")),
                        reason_code=f"INVALID_GATE_WINDOW:{type(exc).__name__}",
                    )
                )
                continue
            rules_by_id[rule_id] = rule

        conflicts = self._gate.detect_window_overlaps(list(rules_by_id.values()))
        to_remove: set[str] = set()
        for conflict in conflicts:
            findings.append(
                CoatingWindowFinding(
                    rule_a=conflict.rule_a,
                    rule_b=conflict.rule_b,
                    coating_class=conflict.coating_class,
                    cut_mode=conflict.cut_mode,
                    reason_code="GATE_WINDOW_OVERLAP_CONFLICT",
                    overlap_start_utc=conflict.overlap_start_utc.isoformat(),
                    overlap_end_utc=conflict.overlap_end_utc.isoformat(),
                )
            )
            # Deterministic isolation: keep the lowest rule_id, drop the other one.
            to_remove.add(max(conflict.rule_a, conflict.rule_b))
        return findings, to_remove

    # ------------------------------------------------------------- full admission

    def evaluate_release(
        self,
        edition_id: str,
        payload: dict[str, Any],
    ) -> ReleaseAdmissionTicket:
        """Evaluate a candidate edition payload and build the release ticket."""
        alias_edges = list(payload.get("alias_edges", []))
        gate_windows = list(payload.get("gate_windows", []))
        grade_profiles = dict(payload.get("grade_profiles", {}))
        in_use_grades = frozenset(str(g).strip().upper() for g in grade_profiles)

        candidate_body = {
            "alias_edges": alias_edges,
            "grade_profiles": grade_profiles,
            "gate_windows": gate_windows,
        }
        candidate_hash = compute_config_hash(candidate_body)

        alias_findings, quarantine_edges = self.analyze_alias_cycles(
            alias_edges, in_use_grades
        )
        window_findings, rules_to_remove = self.analyze_gate_windows(gate_windows)

        sanitization: list[SanitizationRecord] = []
        hard_block_reasons: list[str] = []

        # Hard block: cycle member loses all in-use grade reachability.
        for finding in alias_findings:
            if finding.hard_blocked:
                hard_block_reasons.append(
                    f"{finding.reason_code}:{','.join(finding.missing_grade_members)}"
                )

        # Hard block: structurally invalid windows cannot be safely isolated.
        invalid_window_ids = [
            f.rule_a for f in window_findings if f.reason_code.startswith("INVALID_GATE_WINDOW")
        ]
        if invalid_window_ids:
            hard_block_reasons.append(
                "INVALID_GATE_WINDOW:" + ",".join(sorted(set(invalid_window_ids)))
            )

        # Build effective alias edges (drop quarantined intra-SCC cycle edges).
        effective_edges: list[dict[str, Any]] = []
        removed_edge_keys: set[tuple[str, str]] = set()
        for edge in alias_edges:
            key = (str(edge["src"]).strip(), str(edge["dst"]).strip())
            if key in quarantine_edges:
                removed_edge_keys.add(key)
                continue
            effective_edges.append(edge)
        if removed_edge_keys:
            sanitization.append(
                SanitizationRecord(
                    action=SanitizationAction.QUARANTINE_CYCLE_EDGES,
                    reason_code="ALIAS_CYCLE_QUARANTINED",
                    affected_items=tuple(
                        sorted(f"{u}->{v}" for u, v in removed_edge_keys)
                    ),
                    detail=(
                        "Tarjan SCC intra-cycle edges quarantined; every cycle member "
                        "retains >=1 reachable in-use grade on the condensed DAG."
                    ),
                )
            )

        # Build effective gate windows (drop the deterministic loser of each overlap).
        effective_windows: list[dict[str, Any]] = []
        for window in gate_windows:
            if str(window.get("rule_id")) in rules_to_remove:
                continue
            effective_windows.append(window)
        if rules_to_remove:
            sanitization.append(
                SanitizationRecord(
                    action=SanitizationAction.REMOVE_CONFLICTING_WINDOW_RULE,
                    reason_code="GATE_WINDOW_OVERLAP_CONFLICT",
                    affected_items=tuple(sorted(rules_to_remove)),
                    detail=(
                        "Conflicting rules must not enter the effective edition; for each "
                        "overlapping (coating_class, cut_mode) pair the higher rule_id is removed "
                        "and the surviving rule keeps a strict half-open [start, end) window."
                    ),
                )
            )

        effective_body = {
            "alias_edges": effective_edges,
            "grade_profiles": grade_profiles,
            "gate_windows": effective_windows,
        }
        effective_hash = compute_config_hash(effective_body)

        if hard_block_reasons:
            decision = AdmissionDecision.NO_GO
        elif sanitization:
            decision = AdmissionDecision.CONDITIONAL_GO
        else:
            decision = AdmissionDecision.GO

        recall_basis = self._build_recall_basis(
            alias_findings=alias_findings,
            window_findings=window_findings,
            in_use_grades=in_use_grades,
            candidate_hash=candidate_hash,
            effective_hash=effective_hash,
            removed_edge_count=len(removed_edge_keys),
            removed_window_count=len(rules_to_remove),
        )

        return ReleaseAdmissionTicket(
            edition_id=edition_id,
            candidate_config_hash=candidate_hash,
            effective_config_hash=effective_hash,
            decision=decision,
            recall_basis=tuple(recall_basis),
            alias_cycle_findings=tuple(alias_findings),
            coating_window_findings=tuple(window_findings),
            sanitization=tuple(sanitization),
            effective_payload=effective_body,
            removed_alias_edge_count=len(removed_edge_keys),
            removed_window_rule_count=len(rules_to_remove),
            evaluated_at_utc=utc_now_iso(),
        )

    @staticmethod
    def _build_recall_basis(
        alias_findings: list[AliasCycleFinding],
        window_findings: list[CoatingWindowFinding],
        in_use_grades: frozenset[str],
        candidate_hash: str,
        effective_hash: str,
        removed_edge_count: int,
        removed_window_count: int,
    ) -> list[str]:
        basis: list[str] = [
            f"CANDIDATE_CONFIG_HASH={candidate_hash}",
            f"EFFECTIVE_CONFIG_HASH={effective_hash}",
            f"IN_USE_GRADE_SET={sorted(in_use_grades)}",
            f"CYCLE_SCC_COUNT={len(alias_findings)}",
            f"QUARANTINED_ALIAS_EDGE_COUNT={removed_edge_count}",
            f"REMOVED_CONFLICT_WINDOW_RULE_COUNT={removed_window_count}",
        ]
        for finding in alias_findings:
            basis.append(
                f"{finding.reason_code}:members={list(finding.members)}:"
                f"reachable_grades={list(finding.reachable_grades)}"
            )
        for finding in window_findings:
            basis.append(f"{finding.reason_code}:{finding.rule_a}|{finding.rule_b}")
        return basis

    def enforce_publishable(self, ticket: ReleaseAdmissionTicket) -> None:
        """Raise ReleaseAdmissionError when a NO_GO ticket would be activated."""
        if ticket.decision is AdmissionDecision.NO_GO:
            reason_codes = tuple(
                [f.reason_code for f in ticket.alias_cycle_findings if f.hard_blocked]
                + [
                    f.reason_code
                    for f in ticket.coating_window_findings
                    if f.reason_code.startswith("INVALID_GATE_WINDOW")
                ]
            ) or ("RELEASE_ADMISSION_NO_GO",)
            raise ReleaseAdmissionError(reason_codes)
