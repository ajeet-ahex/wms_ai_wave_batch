import math

from odoo import fields


class WaveSuggestionEngine:
    """Greedy clustering engine anchored on the Agent 1 priority score.

    The engine keeps the clustering logic deterministic and explainable so the
    Odoo side and the FastAPI bridge produce the same operational story.
    """

    BATCH_DEFAULT_MAX_ORDERS = 3
    BATCH_DEFAULT_MAX_LINES = 30
    BATCH_DEFAULT_MAX_ZONES = 2
    BATCH_DEFAULT_MAX_PICKERS = 1

    def __init__(self, env, policy, suggestion_type="wave"):
        self.env = env
        self.policy = policy
        self.suggestion_type = suggestion_type or "wave"

    def generate(self, pickings=None):
        # Build candidate payloads once, sort them by release urgency, and then
        # grow clusters greedily from the highest-priority seed.
        pickings = pickings or self.policy._get_eligible_pickings()
        payloads = [picking._get_wave_candidate_payload(self.policy) for picking in pickings]
        payloads = [payload for payload in payloads if self._is_payload_eligible(payload)]
        payloads.sort(
            key=lambda item: (
                -(item["priority_score"] or 0.0),
                item["dispatch_deadline_hours"] if item["dispatch_deadline_hours"] is not None else 99999,
                item["id"],
            )
        )
        suggestions = []
        remaining = list(payloads)
        while remaining:
            seed = remaining.pop(0)
            cluster = [seed]
            candidates = []
            for payload in remaining:
                score = self._compatibility_score(seed, cluster, payload)
                if score >= self._minimum_compatibility():
                    candidates.append((score, payload))
            candidates.sort(key=lambda item: (-item[0], -(item[1]["priority_score"] or 0.0), item[1]["id"]))
            selected_ids = set()
            for score, payload in candidates:
                if self._can_join_cluster(cluster, payload):
                    payload["compatibility_score"] = round(score, 2)
                    cluster.append(payload)
                    selected_ids.add(payload["id"])
            remaining = [payload for payload in remaining if payload["id"] not in selected_ids]
            cluster, recycled = self._sanitize_cluster(seed, cluster)
            if recycled:
                remaining.extend(recycled)
                remaining.sort(
                    key=lambda item: (
                        -(item["priority_score"] or 0.0),
                        item["dispatch_deadline_hours"] if item["dispatch_deadline_hours"] is not None else 99999,
                        item["id"],
                    )
                )
            suggestions.append(self._build_suggestion_payload(cluster))
        return suggestions

    def _is_payload_eligible(self, payload):
        # Delegate hard eligibility checks back to the policy model.
        return self.policy._is_payload_allowed_for_policy(payload)

    def _minimum_compatibility(self):
        return 45.0 if self.suggestion_type == "wave" else 55.0

    def _effective_max_orders(self):
        if self.suggestion_type != "batch":
            return self.policy.max_wave_orders
        return self._minimum_positive(self.policy.max_wave_orders, self.BATCH_DEFAULT_MAX_ORDERS)

    def _effective_max_lines(self):
        if self.suggestion_type != "batch":
            return self.policy.max_wave_lines
        return self._minimum_positive(self.policy.max_wave_lines, self.BATCH_DEFAULT_MAX_LINES)

    def _effective_max_zones(self):
        if self.suggestion_type != "batch":
            return self.policy.max_zone_count
        return self._minimum_positive(self.policy.max_zone_count, self.BATCH_DEFAULT_MAX_ZONES)

    def _effective_max_picker_count(self):
        if self.suggestion_type != "batch":
            return self.policy.max_picker_count
        return self._minimum_positive(self.policy.max_picker_count, self.BATCH_DEFAULT_MAX_PICKERS)

    def _minimum_positive(self, configured_value, fallback_value):
        if configured_value and configured_value > 0:
            return min(configured_value, fallback_value)
        return fallback_value

    def _can_join_cluster(self, cluster, payload):
        # A candidate must satisfy both pairwise blocking rules and capacity
        # limits before it can join the current cluster.
        if any(self._blocked_pair(existing, payload) for existing in cluster):
            return False
        return self._fits_capacity(cluster, payload)

    def _blocked_pair_reasons(self, left, right):
        reasons = []
        if left["picking_type_id"] != right["picking_type_id"]:
            reasons.append("different operation type")
        if self.policy.group_by_temp_class and left["temp_class"] and right["temp_class"] and left["temp_class"] != right["temp_class"]:
            reasons.append("temp class mismatch")
        if self.policy.group_by_carrier and left["carrier_key"] and right["carrier_key"] and left["carrier_key"] != right["carrier_key"]:
            reasons.append("carrier mismatch")
        if self.policy.group_by_route and left["route_key"] and right["route_key"] and left["route_key"] != right["route_key"]:
            reasons.append("route mismatch")
        if self.policy.group_by_shipping_method and left["shipping_method"] and right["shipping_method"] and left["shipping_method"] != right["shipping_method"]:
            reasons.append("shipping method mismatch")
        if self.policy.group_by_order_type and left["order_type"] and right["order_type"] and left["order_type"] != right["order_type"]:
            reasons.append("order type mismatch")
        if self.policy.group_by_packaging and left["packaging_profile"] and right["packaging_profile"] and left["packaging_profile"] != right["packaging_profile"]:
            reasons.append("packaging mismatch")
        if self.policy.group_by_customer_sla and left["customer_sla_class"] and right["customer_sla_class"] and left["customer_sla_class"] != right["customer_sla_class"]:
            reasons.append("customer SLA mismatch")
        if self.policy.block_hazard_mismatch and self._hazard_mismatch(left, right):
            reasons.append("hazard mismatch")
        if self.policy.enforce_dedicated_handling and (left["dedicated_handling_required"] or right["dedicated_handling_required"]):
            reasons.append("dedicated handling required")
        if self.policy.exclude_qc_hold and (left["qc_hold"] or right["qc_hold"]):
            reasons.append("QC hold excluded")
        if not self.policy.include_after_replenishment and (left["replenishment_pending"] or right["replenishment_pending"]):
            reasons.append("pending replenishment excluded")
        if min(left["readiness_pct"], right["readiness_pct"]) < self.policy.min_stock_ready_pct:
            reasons.append("readiness below minimum")
        if self.policy.exclude_blocked and (left["blocked"] or right["blocked"]):
            reasons.append("blocked by readiness rules")
        deadline_gap = self._deadline_gap(left, right)
        if deadline_gap is not None and deadline_gap > self.policy.dispatch_window_tolerance_hours:
            reasons.append("dispatch window gap too large")
        proposed_zone_count = len(left["zone_codes"] | right["zone_codes"])
        if proposed_zone_count > self._effective_max_zones():
            reasons.append("zone limit exceeded")
        if self.suggestion_type == "batch" and (left["oversized"] or right["oversized"]):
            reasons.append("oversized item in batch mode")
        if self.suggestion_type == "batch" and (
            left["estimated_pick_minutes"] > self.policy.max_picker_minutes or right["estimated_pick_minutes"] > self.policy.max_picker_minutes
        ):
            reasons.append("picker minutes limit exceeded")
        return reasons

    def _blocked_pair(self, left, right):
        return bool(self._blocked_pair_reasons(left, right))

    def _compatibility_score(self, seed, cluster, candidate):
        cluster_scores = []
        for member in cluster:
            cluster_scores.append(self._pair_score(seed, member, candidate))
        return sum(cluster_scores) / len(cluster_scores)

    def _pair_score(self, seed, member, candidate):
        # Score candidate compatibility relative to the current seed and every
        # accepted cluster member, then normalize to a 0-100 band.
        weights = self.policy._get_grouping_weights()
        total_weight = sum(weights.values()) or 1.0
        priority_alignment = max(0.0, 100.0 - abs((seed["priority_score"] or 0.0) - (candidate["priority_score"] or 0.0)))
        zone_proximity = self._location_affinity(member, candidate)
        dispatch_similarity = self._dispatch_similarity(member, candidate)
        carrier_similarity = self._carrier_route_similarity(member, candidate)
        shipping_method_similarity = self._categorical_similarity(member["shipping_method"], candidate["shipping_method"])
        order_type_similarity = self._categorical_similarity(member["order_type"], candidate["order_type"])
        sku_overlap = self._set_similarity(member["sku_ids"], candidate["sku_ids"])
        readiness = min(member["readiness_pct"], candidate["readiness_pct"])
        complexity_fit = max(0.0, 100.0 - abs(member["estimated_pick_minutes"] - candidate["estimated_pick_minutes"]) * 4.0)
        packaging_similarity = self._categorical_similarity(member["packaging_profile"], candidate["packaging_profile"])
        customer_sla_similarity = self._categorical_similarity(member["customer_sla_class"], candidate["customer_sla_class"])
        parcel_mix_penalty = self._oversized_small_parcel_penalty(member, candidate)
        raw_score = (
            priority_alignment * (weights["priority_alignment"] / total_weight)
            + zone_proximity * (weights["zone_proximity"] / total_weight)
            + dispatch_similarity * (weights["dispatch_window_similarity"] / total_weight)
            + carrier_similarity * (weights["carrier_similarity"] / total_weight)
            + shipping_method_similarity * (weights["shipping_method_similarity"] / total_weight)
            + order_type_similarity * (weights["order_type_similarity"] / total_weight)
            + sku_overlap * (weights["sku_overlap"] / total_weight)
            + readiness * (weights["stock_readiness"] / total_weight)
            + complexity_fit * (weights["complexity_fit"] / total_weight)
            + packaging_similarity * (weights["packaging_similarity"] / total_weight)
            + customer_sla_similarity * (weights["customer_sla_similarity"] / total_weight)
        )
        raw_score -= parcel_mix_penalty
        if len(member["zone_codes"] | candidate["zone_codes"]) > self._effective_max_zones():
            raw_score -= 15.0
        if candidate["oversized"] and self.suggestion_type == "batch":
            raw_score -= 10.0
        if self.suggestion_type == "batch" and candidate["estimated_pick_minutes"] > self.policy.max_picker_minutes:
            raw_score -= 10.0
        if self.suggestion_type == "batch" and len(member["zone_codes"] | candidate["zone_codes"]) > 1:
            raw_score -= 8.0
        return max(0.0, min(raw_score, 100.0))

    def _dispatch_similarity(self, left, right):
        gap = self._deadline_gap(left, right)
        if gap is None:
            return 60.0
        tolerance = max(self.policy.dispatch_window_tolerance_hours, 1.0)
        ratio = min(gap / tolerance, 1.0)
        return round((1.0 - ratio) * 100.0, 2)

    def _deadline_gap(self, left, right):
        if left["dispatch_deadline_hours"] is None or right["dispatch_deadline_hours"] is None:
            return None
        return abs(left["dispatch_deadline_hours"] - right["dispatch_deadline_hours"])

    def _set_similarity(self, left, right):
        if not left and not right:
            return 50.0
        union = left | right
        if not union:
            return 50.0
        return round((len(left & right) / len(union)) * 100.0, 2)

    def _location_affinity(self, left, right):
        zone_similarity = self._set_similarity(left["zone_codes"], right["zone_codes"])
        aisle_similarity = self._set_similarity(left.get("aisle_codes", set()), right.get("aisle_codes", set()))
        bin_similarity = self._set_similarity(left.get("bin_codes", set()), right.get("bin_codes", set()))
        return round(zone_similarity * 0.5 + aisle_similarity * 0.3 + bin_similarity * 0.2, 2)

    def _carrier_route_similarity(self, left, right):
        carrier_similarity = 100.0 if left["carrier_key"] and left["carrier_key"] == right["carrier_key"] else 30.0
        route_similarity = 100.0 if left["route_key"] and left["route_key"] == right["route_key"] else 30.0
        return round(carrier_similarity * 0.6 + route_similarity * 0.4, 2)

    def _categorical_similarity(self, left, right):
        if not left and not right:
            return 50.0
        if left and right:
            return 100.0 if left == right else 25.0
        return 45.0

    def _hazard_mismatch(self, left, right):
        left_hazard = left.get("hazard_category") or "none"
        right_hazard = right.get("hazard_category") or "none"
        if left_hazard == right_hazard:
            return False
        return "none" in (left_hazard, right_hazard) or left_hazard != right_hazard

    def _oversized_small_parcel_penalty(self, left, right):
        left_profile = (left.get("packaging_profile") or "").lower()
        right_profile = (right.get("packaging_profile") or "").lower()
        left_small_parcel = any(term in left_profile for term in ("small", "parcel", "envelope", "satchel"))
        right_small_parcel = any(term in right_profile for term in ("small", "parcel", "envelope", "satchel"))
        left_heavy = bool(left.get("oversized")) or any(term in left_profile for term in ("pallet", "heavy", "bulk", "crate"))
        right_heavy = bool(right.get("oversized")) or any(term in right_profile for term in ("pallet", "heavy", "bulk", "crate"))
        if (left_heavy and right_small_parcel) or (right_heavy and left_small_parcel):
            return 12.0
        return 0.0

    def _build_suggestion_payload(self, cluster):
        # Summarize a finished cluster using operational metrics that the UI can
        # explain without exposing the internal scoring math.
        total_lines = sum(item["line_count"] for item in cluster)
        total_weight = sum(item["weight"] for item in cluster)
        total_volume = sum(item["volume"] for item in cluster)
        avg_priority = sum(item["priority_score"] for item in cluster) / len(cluster)
        avg_readiness = sum(item["readiness_pct"] for item in cluster) / len(cluster)
        zone_union = set().union(*(item["zone_codes"] for item in cluster)) if cluster else set()
        all_deadlines = [item["dispatch_deadline_hours"] for item in cluster if item["dispatch_deadline_hours"] is not None]
        zone_switch_penalty = max(len(zone_union) - 1, 0) * self.policy.avg_zone_switch_penalty
        estimated_pick_minutes = self.policy.base_pick_overhead_minutes + (total_lines * self.policy.avg_seconds_per_line / 60.0) + zone_switch_penalty
        if any(item["readiness_pct"] < 100.0 for item in cluster):
            estimated_pick_minutes += self.policy.partial_stock_penalty_minutes
        single_pick_minutes = sum(item["estimated_pick_minutes"] for item in cluster)
        picker_capacity = max(self.policy.max_picker_minutes, 1.0)
        picker_count = max(1, math.ceil(estimated_pick_minutes / picker_capacity))
        travel_efficiency_score = max(10.0, 100.0 - (len(zone_union) * 8.0) - (picker_count - 1) * 5.0)
        minutes_saved = max(single_pick_minutes - estimated_pick_minutes, 0.0)
        efficiency_benefit_pct = round((minutes_saved / single_pick_minutes) * 100.0, 2) if single_pick_minutes else 0.0
        sla_risk = "low"
        if all_deadlines:
            if min(all_deadlines) <= 2.0:
                sla_risk = "high"
            elif min(all_deadlines) <= 6.0:
                sla_risk = "medium"
        seed = cluster[0] if cluster else {}
        return {
            "pickings": cluster,
            "metrics": {
                "total_pickings": len(cluster),
                "total_lines": total_lines,
                "total_weight": round(total_weight, 2),
                "total_volume": round(total_volume, 4),
                "avg_priority_score": round(avg_priority, 2),
                "avg_stock_ready_pct": round(avg_readiness, 2),
                "estimated_pick_minutes": round(estimated_pick_minutes, 2),
                "baseline_single_pick_minutes": round(single_pick_minutes, 2),
                "minutes_saved": round(minutes_saved, 2),
                "efficiency_benefit_pct": efficiency_benefit_pct,
                "recommended_picker_count": picker_count,
                "travel_efficiency_score": round(travel_efficiency_score, 2),
                "sla_risk_level": sla_risk,
                "zone_summary": ", ".join(sorted(zone_union)) if zone_union else "Mixed / Unclassified",
                "seed_picking_name": seed.get("name"),
                "seed_priority_score": round(seed.get("priority_score", 0.0), 2),
            },
        }

    def _sanitize_cluster(self, seed, cluster):
        """
        Final hard-rule validation before persisting a suggestion.
        Any payload that violates pairwise hard constraints with the seed or
        another accepted member is recycled back to the remaining pool.
        """
        if not cluster:
            return [], []

        sanitized = [seed]
        recycled = []
        for payload in cluster[1:]:
            if not self.policy._is_payload_allowed_for_policy(payload):
                recycled.append(payload)
                continue
            if self._blocked_pair(seed, payload):
                recycled.append(payload)
                continue
            if any(self._blocked_pair(existing, payload) for existing in sanitized):
                recycled.append(payload)
                continue
            if not self._fits_capacity(sanitized, payload):
                recycled.append(payload)
                continue
            sanitized.append(payload)
        return sanitized, recycled

    def _fits_capacity(self, cluster, payload):
        # Capacity checks are intentionally strict because a later UI workflow
        # expects each suggestion to remain executable as a single unit.
        current_orders = len(cluster)
        current_lines = sum(item["line_count"] for item in cluster)
        current_weight = sum(item["weight"] for item in cluster)
        current_volume = sum(item["volume"] for item in cluster)
        max_orders = self._effective_max_orders()
        max_lines = self._effective_max_lines()
        max_zones = self._effective_max_zones()
        max_picker_count = self._effective_max_picker_count()
        if max_orders and current_orders + 1 > max_orders:
            return False
        if max_lines and current_lines + payload["line_count"] > max_lines:
            return False
        if self.policy.max_wave_weight and current_weight + payload["weight"] > self.policy.max_wave_weight:
            return False
        if self.policy.max_wave_volume and current_volume + payload["volume"] > self.policy.max_wave_volume:
            return False
        proposed_cluster = list(cluster) + [payload]
        zone_union = set().union(*(item["zone_codes"] for item in proposed_cluster)) if proposed_cluster else set()
        if max_zones and len(zone_union) > max_zones:
            return False
        total_lines = sum(item["line_count"] for item in proposed_cluster)
        estimated_pick_minutes = self.policy.base_pick_overhead_minutes + (total_lines * self.policy.avg_seconds_per_line / 60.0)
        estimated_pick_minutes += max(len(zone_union) - 1, 0) * self.policy.avg_zone_switch_penalty
        if any(item["readiness_pct"] < 100.0 for item in proposed_cluster):
            estimated_pick_minutes += self.policy.partial_stock_penalty_minutes
        picker_capacity = max(self.policy.max_picker_minutes, 1.0)
        picker_count = max(1, math.ceil(estimated_pick_minutes / picker_capacity))
        if max_picker_count and picker_count > max_picker_count:
            return False
        return True


class PolicySimulationEngine:
    # Lightweight comparison helper used by the alternate-policy wizard.
    def __init__(self, env, base_policy):
        self.env = env
        self.base_policy = base_policy

    def compare(self, alternate_policy):
        base_engine = WaveSuggestionEngine(self.env, self.base_policy)
        alt_engine = WaveSuggestionEngine(self.env, alternate_policy)
        pickings = self.base_policy._get_eligible_pickings()
        base_suggestions = base_engine.generate(pickings=pickings)
        alternate_suggestions = alt_engine.generate(pickings=pickings)
        return {
            "eligible_pickings": len(pickings),
            "base_wave_count": len(base_suggestions),
            "alternate_wave_count": len(alternate_suggestions),
            "base_avg_size": self._average_cluster_size(base_suggestions),
            "alternate_avg_size": self._average_cluster_size(alternate_suggestions),
            "base_avg_minutes": self._average_pick_minutes(base_suggestions),
            "alternate_avg_minutes": self._average_pick_minutes(alternate_suggestions),
            "base_avg_travel": self._average_travel(base_suggestions),
            "alternate_avg_travel": self._average_travel(alternate_suggestions),
        }

    def _average_cluster_size(self, suggestions):
        if not suggestions:
            return 0.0
        return round(sum(item["metrics"]["total_pickings"] for item in suggestions) / len(suggestions), 2)

    def _average_pick_minutes(self, suggestions):
        if not suggestions:
            return 0.0
        return round(sum(item["metrics"]["estimated_pick_minutes"] for item in suggestions) / len(suggestions), 2)

    def _average_travel(self, suggestions):
        if not suggestions:
            return 0.0
        return round(sum(item["metrics"]["travel_efficiency_score"] for item in suggestions) / len(suggestions), 2)
