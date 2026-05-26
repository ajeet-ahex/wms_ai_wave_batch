class WaveExplanationBuilder:
    def __init__(self, policy):
        self.policy = policy

    def build_summary(self, metrics, pickings):
        # Turn the raw clustering metrics into a compact plain-language summary
        # that can be shown in chatter or on a wizard form.
        zone_summary = metrics.get("zone_summary") or "mixed zones"
        top_priorities = sorted((item["priority_score"] for item in pickings), reverse=True)[:3]
        cutoff_values = [item["dispatch_deadline_hours"] for item in pickings if item["dispatch_deadline_hours"] is not None]
        cutoff_text = "no explicit cutoff"
        if cutoff_values:
            cutoff_text = "dispatch cutoff within %.1f hours" % min(cutoff_values)
        return (
            "Grouped %s pickings around seed %s because Agent 1 priority scores are leading from %.1f, "
            "the cluster stays concentrated in %s, readiness averages %.1f%%, and the group "
            "fits an estimated %.1f minute execution window with %s picker(s). %s"
        ) % (
            metrics["total_pickings"],
            metrics.get("seed_picking_name") or "n/a",
            top_priorities[0] if top_priorities else 0.0,
            zone_summary,
            metrics["avg_stock_ready_pct"],
            metrics["estimated_pick_minutes"],
            metrics["recommended_picker_count"],
            cutoff_text.capitalize(),
        )

    def build_line_reason(self, payload, seed_payload=None):
        # Build a dense but readable explanation of why this picking belongs to
        # the current cluster.
        parts = [
            "Priority %.1f" % payload["priority_score"],
            "Ready %.1f%%" % payload["readiness_pct"],
        ]
        if payload["zone_codes"]:
            parts.append("Zones %s" % ", ".join(sorted(payload["zone_codes"])))
        if payload.get("aisle_codes"):
            parts.append("Aisles %s" % ", ".join(sorted(payload["aisle_codes"])))
        if payload["carrier_key"]:
            parts.append("Carrier %s" % payload["carrier_key"])
        if payload.get("shipping_method"):
            parts.append("Shipping %s" % payload["shipping_method"])
        if payload.get("route_key"):
            parts.append("Route %s" % payload["route_key"])
        if payload.get("order_type"):
            parts.append("Order type %s" % payload["order_type"])
        if payload.get("packaging_profile"):
            parts.append("Packaging %s" % payload["packaging_profile"])
        if payload.get("customer_sla_class"):
            parts.append("Customer SLA %s" % payload["customer_sla_class"])
        if payload.get("hazard_category") and payload.get("hazard_category") != "none":
            parts.append("Hazard %s" % payload["hazard_category"])
        if payload.get("dedicated_handling_required"):
            parts.append("Dedicated handling")
        if payload.get("qc_hold"):
            parts.append("QC hold")
        if payload.get("replenishment_pending"):
            parts.append("Pending replenishment")
        if seed_payload:
            priority_gap = abs((seed_payload.get("priority_score") or 0.0) - (payload.get("priority_score") or 0.0))
            parts.append("Priority gap vs seed %.1f" % priority_gap)
            left_deadline = seed_payload.get("dispatch_deadline_hours")
            right_deadline = payload.get("dispatch_deadline_hours")
            if left_deadline is not None and right_deadline is not None:
                parts.append("Cutoff gap %.1fh" % abs(left_deadline - right_deadline))
            overlap = seed_payload.get("zone_codes", set()) & payload.get("zone_codes", set())
            if overlap:
                parts.append("Shared zones %s" % ", ".join(sorted(overlap)))
        if payload.get("compatibility_score") is not None:
            parts.append("Compatibility %.2f" % payload["compatibility_score"])
        return ", ".join(parts)

    def build_compatibility_breakdown(self, payload, seed_payload=None):
        # Reconstruct the score in named pieces so the user can inspect how the
        # compatibility number was assembled.
        if not seed_payload:
            return "Seed picking starts the wave and is treated as the baseline reference."

        weights = self.policy._get_grouping_weights()
        total_weight = sum(weights.values()) or 1.0
        priority_gap = abs((seed_payload.get("priority_score") or 0.0) - (payload.get("priority_score") or 0.0))
        priority_alignment = max(0.0, 100.0 - priority_gap)

        seed_zones = seed_payload.get("zone_codes", set())
        payload_zones = payload.get("zone_codes", set())
        union = seed_zones | payload_zones
        zone_proximity = (len(seed_zones & payload_zones) / len(union) * 100.0) if union else 50.0
        seed_aisles = seed_payload.get("aisle_codes", set())
        payload_aisles = payload.get("aisle_codes", set())
        aisle_union = seed_aisles | payload_aisles
        aisle_similarity = (len(seed_aisles & payload_aisles) / len(aisle_union) * 100.0) if aisle_union else 50.0
        seed_bins = seed_payload.get("bin_codes", set())
        payload_bins = payload.get("bin_codes", set())
        bin_union = seed_bins | payload_bins
        bin_similarity = (len(seed_bins & payload_bins) / len(bin_union) * 100.0) if bin_union else 50.0
        location_affinity = zone_proximity * 0.5 + aisle_similarity * 0.3 + bin_similarity * 0.2

        dispatch_similarity = 60.0
        left_deadline = seed_payload.get("dispatch_deadline_hours")
        right_deadline = payload.get("dispatch_deadline_hours")
        if left_deadline is not None and right_deadline is not None:
            tolerance = max(self.policy.dispatch_window_tolerance_hours, 1.0)
            dispatch_similarity = max(0.0, (1.0 - min(abs(left_deadline - right_deadline) / tolerance, 1.0)) * 100.0)

        carrier_similarity_raw = 100.0 if (
            seed_payload.get("carrier_key")
            and seed_payload.get("carrier_key") == payload.get("carrier_key")
        ) else 30.0
        route_similarity_raw = 100.0 if (
            seed_payload.get("route_key")
            and seed_payload.get("route_key") == payload.get("route_key")
        ) else 30.0
        carrier_similarity = carrier_similarity_raw * 0.6 + route_similarity_raw * 0.4
        shipping_method_similarity = 50.0
        if seed_payload.get("shipping_method") or payload.get("shipping_method"):
            shipping_method_similarity = 100.0 if seed_payload.get("shipping_method") == payload.get("shipping_method") else 25.0
        order_type_similarity = 50.0
        if seed_payload.get("order_type") or payload.get("order_type"):
            order_type_similarity = 100.0 if seed_payload.get("order_type") == payload.get("order_type") else 25.0

        seed_skus = seed_payload.get("sku_ids", set())
        payload_skus = payload.get("sku_ids", set())
        sku_union = seed_skus | payload_skus
        sku_overlap = (len(seed_skus & payload_skus) / len(sku_union) * 100.0) if sku_union else 50.0

        readiness = min(seed_payload.get("readiness_pct", 0.0), payload.get("readiness_pct", 0.0))
        complexity_fit = max(
            0.0,
            100.0 - abs((seed_payload.get("estimated_pick_minutes") or 0.0) - (payload.get("estimated_pick_minutes") or 0.0)) * 4.0,
        )
        packaging_similarity = 50.0
        if seed_payload.get("packaging_profile") or payload.get("packaging_profile"):
            packaging_similarity = 100.0 if seed_payload.get("packaging_profile") == payload.get("packaging_profile") else 25.0
        customer_sla_similarity = 50.0
        if seed_payload.get("customer_sla_class") or payload.get("customer_sla_class"):
            customer_sla_similarity = 100.0 if seed_payload.get("customer_sla_class") == payload.get("customer_sla_class") else 25.0
        parcel_mix_penalty = 0.0
        seed_profile = (seed_payload.get("packaging_profile") or "").lower()
        payload_profile = (payload.get("packaging_profile") or "").lower()
        seed_small_parcel = any(term in seed_profile for term in ("small", "parcel", "envelope", "satchel"))
        payload_small_parcel = any(term in payload_profile for term in ("small", "parcel", "envelope", "satchel"))
        seed_heavy = bool(seed_payload.get("oversized")) or any(term in seed_profile for term in ("pallet", "heavy", "bulk", "crate"))
        payload_heavy = bool(payload.get("oversized")) or any(term in payload_profile for term in ("pallet", "heavy", "bulk", "crate"))
        if (seed_heavy and payload_small_parcel) or (payload_heavy and seed_small_parcel):
            parcel_mix_penalty = 12.0

        weighted = {
            "Priority Alignment": priority_alignment * (weights["priority_alignment"] / total_weight),
            "Zone / Aisle / Bin Proximity": location_affinity * (weights["zone_proximity"] / total_weight),
            "Dispatch Window Similarity": dispatch_similarity * (weights["dispatch_window_similarity"] / total_weight),
            "Carrier / Route Similarity": carrier_similarity * (weights["carrier_similarity"] / total_weight),
            "Shipping Method Similarity": shipping_method_similarity * (weights["shipping_method_similarity"] / total_weight),
            "Order Type Similarity": order_type_similarity * (weights["order_type_similarity"] / total_weight),
            "SKU Overlap": sku_overlap * (weights["sku_overlap"] / total_weight),
            "Stock Readiness": readiness * (weights["stock_readiness"] / total_weight),
            "Complexity Fit": complexity_fit * (weights["complexity_fit"] / total_weight),
            "Packaging Similarity": packaging_similarity * (weights["packaging_similarity"] / total_weight),
            "Customer SLA Similarity": customer_sla_similarity * (weights["customer_sla_similarity"] / total_weight),
            "Oversized / Small Parcel Mix Penalty": -parcel_mix_penalty,
        }
        lines = [
            "Compatibility score explanation:",
            "Priority Alignment: %.2f" % weighted["Priority Alignment"],
            "Zone / Aisle / Bin Proximity: %.2f" % weighted["Zone / Aisle / Bin Proximity"],
            "Dispatch Window Similarity: %.2f" % weighted["Dispatch Window Similarity"],
            "Carrier / Route Similarity: %.2f" % weighted["Carrier / Route Similarity"],
            "Shipping Method Similarity: %.2f" % weighted["Shipping Method Similarity"],
            "Order Type Similarity: %.2f" % weighted["Order Type Similarity"],
            "SKU Overlap: %.2f" % weighted["SKU Overlap"],
            "Stock Readiness: %.2f" % weighted["Stock Readiness"],
            "Complexity Fit: %.2f" % weighted["Complexity Fit"],
            "Packaging Similarity: %.2f" % weighted["Packaging Similarity"],
            "Customer SLA Similarity: %.2f" % weighted["Customer SLA Similarity"],
            "Oversized / Small Parcel Mix Penalty: %.2f" % weighted["Oversized / Small Parcel Mix Penalty"],
        ]
        if payload.get("compatibility_score") is not None:
            lines.append("Final Compatibility Score: %.2f" % payload["compatibility_score"])
        return "\n".join(lines)

    def build_risk_summary(self, metrics, pickings):
        # Highlight only the operational risks that matter for release planning.
        risks = []
        if metrics["sla_risk_level"] in ("medium", "high"):
            risks.append("Tight dispatch window")
        if any(item["readiness_pct"] < 100.0 for item in pickings):
            risks.append("Partial-ready lines included")
        if len(set().union(*(item["zone_codes"] for item in pickings)) if pickings else set()) > self.policy.max_zone_count:
            risks.append("Wide zone spread")
        return ", ".join(risks) if risks else "No major blocking risks detected under the current policy."

    def build_efficiency_benefit(self, metrics):
        # Compare grouped execution against the one-by-one baseline.
        if metrics.get("total_pickings", 0) <= 1:
            return "Single picking suggestion; no grouping efficiency comparison applies."
        benefit_pct = metrics.get("efficiency_benefit_pct", 0.0)
        baseline = metrics.get("baseline_single_pick_minutes", 0.0)
        return (
            "Expected efficiency benefit: grouped execution is estimated to be more efficient than releasing the same orders one-by-one "
            "(baseline %.1f min, grouped %.1f min, %.1f%% improvement)."
        ) % (
            baseline,
            metrics.get("estimated_pick_minutes", 0.0),
            benefit_pct,
        )
