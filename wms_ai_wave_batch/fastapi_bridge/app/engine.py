from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from .config import Settings
from .schemas import (
    PickingPayload,
    PolicyFromPromptRequest,
    PolicyFromPromptResponse,
    SimulationSummary,
    WaveExplainRequest,
    WaveExplainResponse,
    WavePolicyInput,
    WaveSimulationRequest,
    WaveSimulationResponse,
    WaveSuggestionItem,
    WaveSuggestionLine,
    WaveSuggestionMetrics,
    WaveSuggestionRequest,
    WaveSuggestionResponse,
)


@dataclass
class ClusterResult:
    # Internal bundle used to keep the generated cluster, metrics, and human
    # summary together while the engine is assembling the response.
    pickings: List[PickingPayload]
    metrics: WaveSuggestionMetrics
    lines: List[WaveSuggestionLine]
    explanation_summary: str


class WmsWaveEngine:
    def __init__(self, settings: Settings):
        self.settings = settings

    def generate(self, request: WaveSuggestionRequest) -> WaveSuggestionResponse:
        # Mirror the Odoo-side greedy clustering algorithm so both services
        # produce comparable suggestion plans.
        eligible = [item for item in request.eligible_pickings if self._is_payload_allowed(request.policy, item)]
        eligible.sort(key=lambda item: (-item.priority_score, item.dispatch_deadline_hours or 99999, item.picking_id))

        clusters: List[ClusterResult] = []
        remaining = list(eligible)
        while remaining:
            seed = remaining.pop(0)
            cluster = [seed]
            candidates: List[Tuple[float, PickingPayload]] = []
            for candidate in remaining:
                score = self._pair_score(request.policy, seed, candidate, request.suggestion_type)
                if score >= self._minimum_compatibility(request.suggestion_type):
                    candidates.append((score, candidate))
            candidates.sort(key=lambda item: (-item[0], -item[1].priority_score, item[1].picking_id))
            selected_ids = set()
            for score, candidate in candidates:
                if self._can_join_cluster(request.policy, cluster, candidate, request.suggestion_type):
                    selected_ids.add(candidate.picking_id)
                    cluster.append(candidate)
            remaining = [item for item in remaining if item.picking_id not in selected_ids]
            sanitized, recycled = self._sanitize_cluster(request.policy, seed, cluster, request.suggestion_type)
            remaining.extend(recycled)
            remaining.sort(key=lambda item: (-item.priority_score, item.dispatch_deadline_hours or 99999, item.picking_id))
            clusters.append(self._build_cluster(request.policy, sanitized, request.suggestion_type))

        suggestions = [
            WaveSuggestionItem(
                suggestion_id=f"TMP-{request.suggestion_type.upper()}-{index:03d}",
                suggestion_type=request.suggestion_type,
                pickings=[item.picking_id for item in cluster.pickings],
                avg_priority_score=cluster.metrics.avg_priority_score,
                avg_stock_ready_pct=cluster.metrics.avg_stock_ready_pct,
                estimated_pick_minutes=cluster.metrics.estimated_pick_minutes,
                recommended_picker_count=cluster.metrics.recommended_picker_count,
                sla_risk_level=cluster.metrics.sla_risk_level,
                travel_efficiency_score=cluster.metrics.travel_efficiency_score,
                explanation_summary=cluster.explanation_summary,
                metrics=cluster.metrics,
                lines=cluster.lines,
            )
            for index, cluster in enumerate(clusters, start=1)
        ]
        return WaveSuggestionResponse(
            warehouse_id=request.warehouse_id,
            policy_name=request.policy.policy_name,
            suggestion_type=request.suggestion_type,
            suggestions=suggestions,
        )

    def explain(self, request: WaveExplainRequest) -> WaveExplainResponse:
        # Return a compact operational explanation for a generated suggestion.
        metrics = request.suggestion.metrics
        explanation = (
            f"This {request.suggestion_type} groups {metrics.total_pickings} picking(s) because it balances "
            f"priority, readiness, and zone proximity. The cluster's SLA risk is {metrics.sla_risk_level}."
        )
        benefits = [
            f"High readiness at {metrics.avg_stock_ready_pct:.2f}%",
            f"Estimated completion in {metrics.estimated_pick_minutes:.2f} minutes",
            f"Travel efficiency score {metrics.travel_efficiency_score:.2f}",
        ]
        risks = []
        if metrics.sla_risk_level == "high":
            risks.append("High SLA pressure")
        if metrics.total_pickings > request.policy.max_wave_orders:
            risks.append("Wave size exceeds configured order limit")
        if metrics.recommended_picker_count > request.policy.max_picker_count:
            risks.append("Picker count exceeds policy limit")
        if metrics.avg_stock_ready_pct < request.policy.min_stock_ready_pct:
            risks.append("Readiness is below policy threshold")
        return WaveExplainResponse(
            explanation=explanation,
            risks=risks,
            benefits=benefits,
            suggested_picker_count=metrics.recommended_picker_count,
        )

    def simulate(self, request: WaveSimulationRequest) -> WaveSimulationResponse:
        # Compare a base plan with either an alternate policy or a tightened
        # fallback version of the same policy.
        base = self.generate(
            WaveSuggestionRequest(
                warehouse_id=request.warehouse_id,
                policy=request.policy,
                suggestion_type=request.suggestion_type,
                eligible_pickings=request.eligible_pickings,
            )
        )
        alternate_policy = request.alternate_policy or self._tighten_policy(request.policy)
        alternate = self.generate(
            WaveSuggestionRequest(
                warehouse_id=request.warehouse_id,
                policy=alternate_policy,
                suggestion_type=request.suggestion_type,
                eligible_pickings=request.eligible_pickings,
            )
        )
        summary = SimulationSummary(
            eligible_pickings=len(request.eligible_pickings),
            base_wave_count=len(base.suggestions),
            alternate_wave_count=len(alternate.suggestions),
            base_avg_size=self._avg_cluster_size(base.suggestions),
            alternate_avg_size=self._avg_cluster_size(alternate.suggestions),
            base_avg_minutes=self._avg_pick_minutes(base.suggestions),
            alternate_avg_minutes=self._avg_pick_minutes(alternate.suggestions),
            base_avg_travel=self._avg_travel(base.suggestions),
            alternate_avg_travel=self._avg_travel(alternate.suggestions),
            wave_count_delta=len(alternate.suggestions) - len(base.suggestions),
            minutes_delta=self._avg_pick_minutes(alternate.suggestions) - self._avg_pick_minutes(base.suggestions),
            travel_delta=self._avg_travel(alternate.suggestions) - self._avg_travel(base.suggestions),
            sla_risk_delta=self._risk_shift(base.suggestions, alternate.suggestions),
            delayed_orders_estimate=max(0, len(request.eligible_pickings) - sum(len(s.pickings) for s in alternate.suggestions)),
        )
        if (
            summary.base_wave_count == summary.alternate_wave_count
            and summary.base_avg_minutes == summary.alternate_avg_minutes
            and summary.base_avg_travel == summary.alternate_avg_travel
        ):
            reason_note = (
                "Why no change: the alternate policy did not cross any hard constraint or scoring threshold, "
                "so the same pickings stayed grouped the same way."
            )
        else:
            reason_note = (
                "Why it changed: the alternate policy shifted one or more thresholds enough to alter clustering."
            )
        narrative = (
            f"{reason_note} The alternate policy creates {summary.wave_count_delta:+d} wave(s) versus the base plan, "
            f"changes average work per wave by {summary.minutes_delta:+.2f} minutes, "
            f"and changes travel efficiency by {summary.travel_delta:+.2f}."
        )
        return WaveSimulationResponse(summary=summary, narrative=narrative)

    def build_policy_from_prompt(self, request: PolicyFromPromptRequest) -> PolicyFromPromptResponse:
        # Translate natural-language hints into structured policy adjustments.
        base = request.base_policy or WavePolicyInput(warehouse_id=request.warehouse_id)
        policy = base.model_copy(deep=True)
        prompt = (request.prompt_text or "").lower()
        understood: List[str] = []
        unsupported: List[str] = []

        def mark(text: str) -> None:
            if text not in understood:
                understood.append(text)

        if any(term in prompt for term in ("same-day", "same day", "urgent", "sla")):
            policy.wave_strategy = "urgency"
            policy.dispatch_window_tolerance_hours = min(policy.dispatch_window_tolerance_hours, 2.0)
            policy.min_stock_ready_pct = max(policy.min_stock_ready_pct, 95.0)
            mark("Prioritized urgency and SLA protection.")
        if any(term in prompt for term in ("nearby", "proximity", "same zone")):
            policy.wave_strategy = "proximity"
            policy.group_by_zone_preference = True
            policy.max_zone_count = min(policy.max_zone_count, 2)
            mark("Optimized for same-zone and nearby-location grouping.")
        if "carrier" in prompt or "route" in prompt:
            policy.group_by_carrier = True
            policy.group_by_route = True
            mark("Increased carrier and route alignment.")
        if any(term in prompt for term in ("frozen", "ambient", "temperature")):
            policy.group_by_temp_class = True
            mark("Separated pickings by temperature class.")
        if any(term in prompt for term in ("small parcel", "one person", "single picker")):
            policy.wave_strategy = "fast_lane"
            policy.max_wave_orders = min(policy.max_wave_orders, 3)
            policy.max_wave_lines = min(policy.max_wave_lines, 30)
            policy.max_picker_count = 1
            policy.max_picker_minutes = min(policy.max_picker_minutes, 25.0)
            mark("Reduced wave size for single-picker execution.")
        if "hazard" in prompt:
            policy.block_hazard_mismatch = True
            mark("Kept incompatible hazard classes isolated.")
        if "partial" in prompt and "exclude" in prompt:
            policy.allow_partial_ready = False
            mark("Excluded partially ready pickings.")
        if "replenishment" in prompt:
            policy.include_after_replenishment = "allow" in prompt or "include" in prompt
            mark("Adjusted replenishment gating.")
        if not understood:
            unsupported.append("Prompt did not match any supported policy hint, so defaults were preserved.")
        return PolicyFromPromptResponse(policy=policy, understood_changes=understood, unsupported_clauses=unsupported)

    def _build_cluster(self, policy: WavePolicyInput, cluster: Sequence[PickingPayload], suggestion_type: str) -> ClusterResult:
        # Compute the same workload, readiness, and risk metrics that the Odoo
        # layer expects in the suggestion cards.
        total_lines = sum(item.line_count for item in cluster)
        total_weight = sum(item.weight for item in cluster)
        total_volume = sum(item.volume for item in cluster)
        avg_priority = sum(item.priority_score for item in cluster) / len(cluster)
        avg_readiness = sum(item.stock_ready_pct for item in cluster) / len(cluster)
        zone_union = set().union(*(set(item.zone_footprint) for item in cluster)) if cluster else set()
        deadlines = [item.dispatch_deadline_hours for item in cluster if item.dispatch_deadline_hours is not None]
        zone_penalty = max(len(zone_union) - 1, 0) * policy.avg_zone_switch_penalty
        estimated_pick_minutes = policy.base_pick_overhead_minutes + (total_lines * policy.avg_seconds_per_line / 60.0) + zone_penalty
        if any(item.stock_ready_pct < 100.0 for item in cluster):
            estimated_pick_minutes += policy.partial_stock_penalty_minutes
        single_pick_minutes = sum(item.estimated_pick_minutes for item in cluster)
        picker_count = max(1, math.ceil(estimated_pick_minutes / max(policy.max_picker_minutes, 1.0)))
        travel_efficiency_score = max(10.0, 100.0 - (len(zone_union) * 8.0) - (picker_count - 1) * 5.0)
        minutes_saved = max(single_pick_minutes - estimated_pick_minutes, 0.0)
        efficiency_benefit_pct = round((minutes_saved / single_pick_minutes) * 100.0, 2) if single_pick_minutes else 0.0
        sla_risk = "low"
        if deadlines:
            if min(deadlines) <= 2.0:
                sla_risk = "high"
            elif min(deadlines) <= 6.0:
                sla_risk = "medium"
        metrics = WaveSuggestionMetrics(
            total_pickings=len(cluster),
            total_lines=total_lines,
            total_weight=round(total_weight, 2),
            total_volume=round(total_volume, 4),
            avg_priority_score=round(avg_priority, 2),
            avg_stock_ready_pct=round(avg_readiness, 2),
            estimated_pick_minutes=round(estimated_pick_minutes, 2),
            baseline_single_pick_minutes=round(single_pick_minutes, 2),
            minutes_saved=round(minutes_saved, 2),
            efficiency_benefit_pct=efficiency_benefit_pct,
            recommended_picker_count=picker_count,
            travel_efficiency_score=round(travel_efficiency_score, 2),
            sla_risk_level=sla_risk,  # type: ignore[arg-type]
            zone_summary=", ".join(sorted(zone_union)) if zone_union else "Mixed / Unclassified",
            seed_picking_name=cluster[0].name if cluster else None,
            seed_priority_score=round(cluster[0].priority_score if cluster else 0.0, 2),
        )
        lines = [self._build_line(policy, cluster[0], item, suggestion_type) for item in cluster]
        return ClusterResult(list(cluster), metrics, lines, self._summarize_cluster(metrics, cluster))

    def _build_line(self, policy: WavePolicyInput, seed: PickingPayload, member: PickingPayload, suggestion_type: str) -> WaveSuggestionLine:
        # Attach a reason and a compatibility breakdown to each cluster member.
        compatibility = self._pair_score(policy, seed, member, suggestion_type)
        return WaveSuggestionLine(
            picking_id=member.picking_id,
            name=member.name,
            priority_score=member.priority_score,
            readiness_pct=member.stock_ready_pct,
            zone_score=round(compatibility, 2),
            dispatch_deadline_hours=member.dispatch_deadline_hours,
            estimated_pick_minutes=member.estimated_pick_minutes,
            inclusion_reason=self._reason(member, seed, compatibility),
            compatibility_breakdown=self._breakdown(policy, seed, member, suggestion_type),
            selected=True,
        )

    def _summarize_cluster(self, metrics: WaveSuggestionMetrics, cluster: Sequence[PickingPayload]) -> str:
        names = ", ".join(item.name for item in cluster[:6])
        return (
            f"These {metrics.total_pickings} pickings were grouped because they share similar priority, "
            f"readiness, and zone footprint. Estimated completion is {metrics.estimated_pick_minutes:.2f} minutes. "
            f"Included pickings: {names}"
        )

    def _reason(self, member: PickingPayload, seed: PickingPayload, compatibility: float) -> str:
        parts = [f"Compatibility {compatibility:.1f}", f"Seed priority {seed.priority_score:.1f}", f"Readiness {member.stock_ready_pct:.1f}%"]
        if member.dispatch_deadline_hours is not None:
            parts.append(f"Deadline in {member.dispatch_deadline_hours:.1f}h")
        return "; ".join(parts)

    def _breakdown(self, policy: WavePolicyInput, left: PickingPayload, right: PickingPayload, suggestion_type: str) -> str:
        details = {
            "priority_alignment": round(max(0.0, 100.0 - abs(left.priority_score - right.priority_score)), 2),
            "zone_proximity": self._location_affinity(left, right),
            "dispatch_window_similarity": self._dispatch_similarity(policy, left, right),
            "carrier_similarity": self._carrier_route_similarity(left, right),
            "sku_overlap": self._set_similarity(self._sku_set(left), self._sku_set(right)),
            "stock_readiness": min(left.stock_ready_pct, right.stock_ready_pct),
        }
        if suggestion_type == "batch":
            details["batch_tightness"] = max(0.0, 100.0 - len(set(left.zone_footprint) | set(right.zone_footprint)) * 10.0)
        return json.dumps(details, indent=2)

    def _tighten_policy(self, policy: WavePolicyInput) -> WavePolicyInput:
        # Fallback alternate policy used when the request does not supply one.
        alternate = policy.model_copy(deep=True)
        alternate.max_wave_orders = max(5, policy.max_wave_orders - 5)
        alternate.max_wave_lines = max(15, policy.max_wave_lines - 30)
        alternate.max_picker_minutes = max(20.0, policy.max_picker_minutes - 5.0)
        alternate.dispatch_window_tolerance_hours = max(1.0, policy.dispatch_window_tolerance_hours - 1.0)
        alternate.max_zone_count = max(1, policy.max_zone_count - 1)
        return alternate

    def _is_payload_allowed(self, policy: WavePolicyInput, payload: PickingPayload) -> bool:
        # Apply the hard eligibility gates before clustering starts.
        if payload.stock_ready_pct < policy.min_stock_ready_pct and not policy.allow_partial_ready:
            return False
        if policy.exclude_blocked and payload.blocked:
            return False
        if policy.exclude_qc_hold and payload.qc_hold:
            return False
        if payload.replenishment_pending and not policy.include_after_replenishment:
            return False
        return True

    def _minimum_compatibility(self, suggestion_type: str) -> float:
        return 45.0 if suggestion_type == "wave" else 55.0

    def _can_join_cluster(self, policy: WavePolicyInput, cluster: Sequence[PickingPayload], candidate: PickingPayload, suggestion_type: str) -> bool:
        return not any(self._blocked_pair(policy, existing, candidate) for existing in cluster) and self._fits_capacity(policy, cluster, candidate, suggestion_type)

    def _blocked_pair(self, policy: WavePolicyInput, left: PickingPayload, right: PickingPayload) -> bool:
        if left.picking_id == right.picking_id:
            return True
        if policy.group_by_temp_class and left.temp_class and right.temp_class and left.temp_class != right.temp_class:
            return True
        if policy.group_by_carrier and left.carrier and right.carrier and left.carrier != right.carrier:
            return True
        if policy.group_by_route and left.route_key and right.route_key and left.route_key != right.route_key:
            return True
        if policy.group_by_shipping_method and left.shipping_method and right.shipping_method and left.shipping_method != right.shipping_method:
            return True
        if policy.group_by_order_type and left.order_type and right.order_type and left.order_type != right.order_type:
            return True
        if policy.group_by_packaging and left.packaging_profile and right.packaging_profile and left.packaging_profile != right.packaging_profile:
            return True
        if policy.group_by_customer_sla and left.customer_sla_class and right.customer_sla_class and left.customer_sla_class != right.customer_sla_class:
            return True
        if policy.block_hazard_mismatch and self._hazard_mismatch(left, right):
            return True
        if policy.enforce_dedicated_handling and (left.dedicated_handling_required or right.dedicated_handling_required):
            return True
        if policy.exclude_qc_hold and (left.qc_hold or right.qc_hold):
            return True
        if not policy.include_after_replenishment and (left.replenishment_pending or right.replenishment_pending):
            return True
        if not policy.allow_partial_ready and min(left.stock_ready_pct, right.stock_ready_pct) < policy.min_stock_ready_pct:
            return True
        deadline_gap = self._deadline_gap(left, right)
        return deadline_gap is not None and deadline_gap > policy.dispatch_window_tolerance_hours

    def _compatibility_score(self, policy: WavePolicyInput, seed: PickingPayload, cluster: Sequence[PickingPayload], candidate: PickingPayload, suggestion_type: str) -> float:
        scores = [self._pair_score(policy, member, candidate, suggestion_type) for member in cluster]
        return sum(scores) / len(scores)

    def _pair_score(self, policy: WavePolicyInput, left: PickingPayload, right: PickingPayload, suggestion_type: str) -> float:
        total_weight = (
            policy.priority_weight
            + policy.zone_proximity_weight
            + policy.dispatch_window_weight
            + policy.carrier_route_weight
            + policy.sku_affinity_weight
            + policy.complexity_weight
            + policy.stock_readiness_weight
        ) or 1.0
        priority_alignment = max(0.0, 100.0 - abs(left.priority_score - right.priority_score))
        zone_proximity = self._location_affinity(left, right)
        dispatch_similarity = self._dispatch_similarity(policy, left, right)
        carrier_similarity = self._carrier_route_similarity(left, right)
        sku_overlap = self._set_similarity(self._sku_set(left), self._sku_set(right))
        readiness = min(left.stock_ready_pct, right.stock_ready_pct)
        complexity_fit = max(0.0, 100.0 - abs(left.estimated_pick_minutes - right.estimated_pick_minutes) * 4.0)
        raw_score = (
            priority_alignment * (policy.priority_weight / total_weight)
            + zone_proximity * (policy.zone_proximity_weight / total_weight)
            + dispatch_similarity * (policy.dispatch_window_weight / total_weight)
            + carrier_similarity * (policy.carrier_route_weight / total_weight)
            + sku_overlap * (policy.sku_affinity_weight / total_weight)
            + readiness * (policy.stock_readiness_weight / total_weight)
            + complexity_fit * (policy.complexity_weight / total_weight)
        )
        if len(set(left.zone_footprint) | set(right.zone_footprint)) > policy.max_zone_count:
            raw_score -= 15.0
        if right.oversized and suggestion_type == "batch":
            raw_score -= 10.0
        if suggestion_type == "batch" and right.estimated_pick_minutes > policy.max_picker_minutes:
            raw_score -= 10.0
        if suggestion_type == "batch" and len(set(left.zone_footprint) | set(right.zone_footprint)) > 1:
            raw_score -= 8.0
        return max(0.0, min(raw_score, 100.0))

    def _dispatch_similarity(self, policy: WavePolicyInput, left: PickingPayload, right: PickingPayload) -> float:
        gap = self._deadline_gap(left, right)
        if gap is None:
            return 60.0
        tolerance = max(policy.dispatch_window_tolerance_hours, 1.0)
        return round((1.0 - min(gap / tolerance, 1.0)) * 100.0, 2)

    def _deadline_gap(self, left: PickingPayload, right: PickingPayload) -> Optional[float]:
        if left.dispatch_deadline_hours is None or right.dispatch_deadline_hours is None:
            return None
        return abs(left.dispatch_deadline_hours - right.dispatch_deadline_hours)

    def _set_similarity(self, left: Iterable[str], right: Iterable[str]) -> float:
        left_set = set(left)
        right_set = set(right)
        if not left_set and not right_set:
            return 50.0
        union = left_set | right_set
        if not union:
            return 50.0
        return round((len(left_set & right_set) / len(union)) * 100.0, 2)

    def _location_affinity(self, left: PickingPayload, right: PickingPayload) -> float:
        zone_similarity = self._set_similarity(left.zone_footprint, right.zone_footprint)
        aisle_similarity = self._set_similarity(left.aisle_footprint, right.aisle_footprint)
        bin_similarity = self._set_similarity(left.bin_footprint, right.bin_footprint)
        return round(zone_similarity * 0.5 + aisle_similarity * 0.3 + bin_similarity * 0.2, 2)

    def _carrier_route_similarity(self, left: PickingPayload, right: PickingPayload) -> float:
        carrier_similarity = 100.0 if left.carrier and left.carrier == right.carrier else 30.0
        route_similarity = 100.0 if left.route_key and left.route_key == right.route_key else 30.0
        return round(carrier_similarity * 0.6 + route_similarity * 0.4, 2)

    def _hazard_mismatch(self, left: PickingPayload, right: PickingPayload) -> bool:
        left_hazard = left.hazard_category or "none"
        right_hazard = right.hazard_category or "none"
        if left_hazard == right_hazard:
            return False
        return "none" in (left_hazard, right_hazard) or left_hazard != right_hazard

    def _sku_set(self, payload: PickingPayload) -> List[str]:
        return [f"SKU-{payload.picking_id}-{index}" for index in range(max(payload.sku_count, 1))]

    def _sanitize_cluster(self, policy: WavePolicyInput, seed: PickingPayload, cluster: Sequence[PickingPayload], suggestion_type: str) -> Tuple[List[PickingPayload], List[PickingPayload]]:
        sanitized = [seed]
        recycled: List[PickingPayload] = []
        for candidate in cluster[1:]:
            if not self._is_payload_allowed(policy, candidate):
                recycled.append(candidate)
                continue
            if self._blocked_pair(policy, seed, candidate):
                recycled.append(candidate)
                continue
            if any(self._blocked_pair(policy, existing, candidate) for existing in sanitized):
                recycled.append(candidate)
                continue
            if not self._fits_capacity(policy, sanitized, candidate, suggestion_type):
                recycled.append(candidate)
                continue
            sanitized.append(candidate)
        return sanitized, recycled

    def _fits_capacity(self, policy: WavePolicyInput, cluster: Sequence[PickingPayload], candidate: PickingPayload, suggestion_type: str) -> bool:
        current_orders = len(cluster)
        current_lines = sum(item.line_count for item in cluster)
        current_weight = sum(item.weight for item in cluster)
        current_volume = sum(item.volume for item in cluster)
        if policy.max_wave_orders and current_orders + 1 > policy.max_wave_orders:
            return False
        if policy.max_wave_lines and current_lines + candidate.line_count > policy.max_wave_lines:
            return False
        if policy.max_wave_weight and current_weight + candidate.weight > policy.max_wave_weight:
            return False
        if policy.max_wave_volume and current_volume + candidate.volume > policy.max_wave_volume:
            return False
        proposed = list(cluster) + [candidate]
        zone_union = set().union(*(set(item.zone_footprint) for item in proposed)) if proposed else set()
        if policy.max_zone_count and len(zone_union) > policy.max_zone_count:
            return False
        estimated_pick_minutes = policy.base_pick_overhead_minutes + (sum(item.line_count for item in proposed) * policy.avg_seconds_per_line / 60.0)
        estimated_pick_minutes += max(len(zone_union) - 1, 0) * policy.avg_zone_switch_penalty
        if any(item.stock_ready_pct < 100.0 for item in proposed):
            estimated_pick_minutes += policy.partial_stock_penalty_minutes
        picker_count = max(1, math.ceil(estimated_pick_minutes / max(policy.max_picker_minutes, 1.0)))
        if policy.max_picker_count and picker_count > policy.max_picker_count:
            return False
        if suggestion_type == "batch" and picker_count > 1:
            return False
        return True

    def _avg_cluster_size(self, suggestions: Sequence[WaveSuggestionItem]) -> float:
        return round(sum(item.metrics.total_pickings for item in suggestions) / len(suggestions), 2) if suggestions else 0.0

    def _avg_pick_minutes(self, suggestions: Sequence[WaveSuggestionItem]) -> float:
        return round(sum(item.metrics.estimated_pick_minutes for item in suggestions) / len(suggestions), 2) if suggestions else 0.0

    def _avg_travel(self, suggestions: Sequence[WaveSuggestionItem]) -> float:
        return round(sum(item.metrics.travel_efficiency_score for item in suggestions) / len(suggestions), 2) if suggestions else 0.0

    def _risk_shift(self, base: Sequence[WaveSuggestionItem], alternate: Sequence[WaveSuggestionItem]) -> str:
        base_high = sum(1 for item in base if item.sla_risk_level == "high")
        alt_high = sum(1 for item in alternate if item.sla_risk_level == "high")
        if alt_high > base_high:
            return "higher"
        if alt_high < base_high:
            return "lower"
        return "unchanged"
