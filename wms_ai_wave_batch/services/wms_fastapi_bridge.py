from __future__ import annotations

import json
import logging
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from odoo import _, fields

_logger = logging.getLogger(__name__)


class WmsFastAPIBridgeClient:
    # The bridge client is intentionally thin: it serializes Odoo records,
    # posts them to the FastAPI service, and reshapes the response back into the
    # structures expected by the addon.
    def __init__(self, env):
        self.env = env

    def is_enabled(self):
        # Feature flag is stored in system parameters so administrators can turn
        # the bridge on or off without code changes.
        params = self.env["ir.config_parameter"].sudo()
        return params.get_param("wms_ai_wave_batch.fastapi_enabled") in ("True", "1", "true", True)

    def get_base_url(self):
        params = self.env["ir.config_parameter"].sudo()
        return (params.get_param("wms_ai_wave_batch.fastapi_url") or "").rstrip("/")

    def get_api_key(self):
        params = self.env["ir.config_parameter"].sudo()
        return params.get_param("wms_ai_wave_batch.fastapi_api_key") or ""

    def get_timeout(self):
        params = self.env["ir.config_parameter"].sudo()
        raw = params.get_param("wms_ai_wave_batch.fastapi_timeout")
        try:
            return float(raw or 20.0)
        except (TypeError, ValueError):
            return 20.0

    def is_configured(self):
        return self.is_enabled() and bool(self.get_base_url())

    def request_json(self, path, payload):
        # All bridge calls flow through this helper to keep request handling and
        # error logging in one place.
        if not self.is_configured():
            return None
        base_url = self.get_base_url()
        url = urljoin(base_url + "/", path.lstrip("/"))
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        api_key = self.get_api_key()
        if api_key:
            headers["X-API-Key"] = api_key
        req = Request(url, data=data, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=self.get_timeout()) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            _logger.warning("WMS FastAPI bridge request failed with HTTP %s for %s", error.code, path)
        except URLError as error:
            _logger.warning("WMS FastAPI bridge request failed for %s: %s", path, error)
        except Exception as error:
            _logger.warning("WMS FastAPI bridge request failed for %s: %s", path, error)
        return None

    def _serialize_policy(self, policy):
        # Keep the payload aligned with the FastAPI schema instead of exposing
        # full Odoo recordsets over the wire.
        return {
            "warehouse_id": policy.warehouse_id.id,
            "policy_name": policy.name,
            "wave_strategy": policy.strategy_type,
            "max_wave_orders": policy.max_wave_orders,
            "max_wave_lines": policy.max_wave_lines,
            "max_wave_weight": policy.max_wave_weight,
            "max_wave_volume": policy.max_wave_volume,
            "min_stock_ready_pct": policy.min_stock_ready_pct,
            "allow_partial_ready": policy.allow_partial_ready,
            "exclude_blocked": policy.exclude_blocked,
            "group_by_carrier": policy.group_by_carrier,
            "group_by_route": policy.group_by_route,
            "group_by_temp_class": policy.group_by_temp_class,
            "group_by_zone_preference": policy.group_by_zone_preference,
            "group_by_shipping_method": policy.group_by_shipping_method,
            "group_by_order_type": policy.group_by_order_type,
            "group_by_packaging": policy.group_by_packaging,
            "group_by_customer_sla": policy.group_by_customer_sla,
            "block_hazard_mismatch": policy.block_hazard_mismatch,
            "enforce_dedicated_handling": policy.enforce_dedicated_handling,
            "exclude_qc_hold": policy.exclude_qc_hold,
            "include_after_replenishment": policy.include_after_replenishment,
            "dispatch_window_tolerance_hours": policy.dispatch_window_tolerance_hours,
            "max_zone_count": policy.max_zone_count,
            "max_picker_minutes": policy.max_picker_minutes,
            "max_picker_count": policy.max_picker_count,
            "priority_weight": policy.priority_weight,
            "zone_proximity_weight": policy.zone_proximity_weight,
            "dispatch_window_weight": policy.dispatch_window_weight,
            "carrier_route_weight": policy.carrier_route_weight,
            "sku_affinity_weight": policy.sku_affinity_weight,
            "complexity_weight": policy.complexity_weight,
            "stock_readiness_weight": policy.stock_readiness_weight,
            "avg_seconds_per_line": policy.avg_seconds_per_line,
            "avg_zone_switch_penalty": policy.avg_zone_switch_penalty,
            "base_pick_overhead_minutes": policy.base_pick_overhead_minutes,
            "partial_stock_penalty_minutes": policy.partial_stock_penalty_minutes,
            "ai_json_config": policy.ai_json_config,
        }

    def _serialize_picking(self, policy, picking):
        # Flatten each picking into the minimal data set the bridge needs for
        # scoring and explanation generation.
        payload = picking._get_wave_candidate_payload(policy)
        return {
            "picking_id": payload["id"],
            "name": payload["name"],
            "priority_score": payload["priority_score"],
            "stock_ready_pct": payload["readiness_pct"],
            "zone_footprint": sorted(payload.get("zone_codes") or []),
            "aisle_footprint": sorted(payload.get("aisle_codes") or []),
            "bin_footprint": sorted(payload.get("bin_codes") or []),
            "dispatch_deadline_hours": payload.get("dispatch_deadline_hours"),
            "line_count": payload.get("line_count", 0),
            "sku_count": payload.get("sku_count", 0),
            "carrier": payload.get("carrier_key"),
            "route_key": payload.get("route_key"),
            "shipping_method": payload.get("shipping_method"),
            "order_type": payload.get("order_type"),
            "temp_class": payload.get("temp_class"),
            "packaging_profile": payload.get("packaging_profile"),
            "customer_sla_class": payload.get("customer_sla_class"),
            "hazard_category": payload.get("hazard_category"),
            "dedicated_handling_required": payload.get("dedicated_handling_required", False),
            "qc_hold": payload.get("qc_hold", False),
            "replenishment_pending": payload.get("replenishment_pending", False),
            "blocked": payload.get("blocked", False),
            "weight": payload.get("weight", 0.0),
            "volume": payload.get("volume", 0.0),
            "oversized": payload.get("oversized", False),
            "estimated_pick_minutes": payload.get("estimated_pick_minutes", 0.0),
        }

    def _deserialize_suggestions(self, policy, suggestion_type, bridge_response, pickings):
        # Bridge responses may omit some nested structures, so we backfill them
        # from local payloads when needed.
        if not bridge_response:
            return []
        payload_by_id = {item["picking_id"]: item for item in (self._serialize_picking(policy, picking) for picking in pickings)}
        suggestions = []
        for index, item in enumerate(bridge_response.get("suggestions") or [], start=1):
            metrics = item.get("metrics") or {}
            ids = item.get("pickings") or []
            cluster_payloads = [payload_by_id.get(picking_id) for picking_id in ids if payload_by_id.get(picking_id)]
            if not cluster_payloads:
                continue
            lines = item.get("lines") or []
            if not lines:
                lines = [
                    {
                        "picking_id": payload["picking_id"],
                        "priority_score": payload["priority_score"],
                        "readiness_pct": payload["stock_ready_pct"],
                        "zone_score": payload.get("zone_score", 100.0),
                        "dispatch_deadline": None,
                        "estimated_pick_minutes": payload["estimated_pick_minutes"],
                        "inclusion_reason": item.get("explanation_summary") or "",
                        "compatibility_breakdown": "{}",
                        "selected": True,
                    }
                    for payload in cluster_payloads
                ]
            suggestions.append(
                {
                    "pickings": cluster_payloads,
                    "metrics": {
                        "total_pickings": metrics.get("total_pickings", len(cluster_payloads)),
                        "total_lines": metrics.get("total_lines", sum(payload["line_count"] for payload in cluster_payloads)),
                        "total_weight": metrics.get("total_weight", 0.0),
                        "total_volume": metrics.get("total_volume", 0.0),
                        "avg_priority_score": metrics.get("avg_priority_score", 0.0),
                        "avg_stock_ready_pct": metrics.get("avg_stock_ready_pct", 0.0),
                        "estimated_pick_minutes": metrics.get("estimated_pick_minutes", 0.0),
                        "baseline_single_pick_minutes": metrics.get("baseline_single_pick_minutes", 0.0),
                        "minutes_saved": metrics.get("minutes_saved", 0.0),
                        "efficiency_benefit_pct": metrics.get("efficiency_benefit_pct", 0.0),
                        "recommended_picker_count": metrics.get("recommended_picker_count", 1),
                        "travel_efficiency_score": metrics.get("travel_efficiency_score", 0.0),
                        "sla_risk_level": metrics.get("sla_risk_level", "low"),
                        "zone_summary": metrics.get("zone_summary", ""),
                        "seed_picking_name": metrics.get("seed_picking_name"),
                        "seed_priority_score": metrics.get("seed_priority_score", 0.0),
                    },
                }
            )
        return suggestions

    def generate_suggestions(self, policy, suggestion_type="wave", pickings=None):
        # Ask the bridge to produce clusters for the eligible pickings.
        pickings = pickings or policy._get_eligible_pickings()
        response = self.request_json(
            "/api/wms/wave-suggestions/generate",
            {
                "warehouse_id": policy.warehouse_id.id,
                "policy": self._serialize_policy(policy),
                "suggestion_type": suggestion_type,
                "eligible_pickings": [self._serialize_picking(policy, picking) for picking in pickings],
            },
        )
        return self._deserialize_suggestions(policy, suggestion_type, response, pickings)

    def explain_suggestion(self, suggestion):
        # Reuse the same bridge contract to generate a short textual summary for
        # an already-created suggestion.
        response = self.request_json(
            "/api/wms/wave-suggestions/explain",
            {
                "warehouse_id": suggestion.warehouse_id.id,
                "policy": self._serialize_policy(suggestion.policy_id),
                "suggestion_type": suggestion.suggestion_type,
                "suggestion": {
                    "suggestion_id": suggestion.name,
                    "suggestion_type": suggestion.suggestion_type,
                    "pickings": suggestion.line_ids.filtered("selected").mapped("picking_id").ids,
                    "avg_priority_score": suggestion.avg_priority_score,
                    "avg_stock_ready_pct": suggestion.avg_stock_ready_pct,
                    "estimated_pick_minutes": suggestion.estimated_pick_minutes,
                    "recommended_picker_count": suggestion.recommended_picker_count,
                    "sla_risk_level": suggestion.sla_risk_level,
                    "travel_efficiency_score": suggestion.estimated_travel_score,
                    "explanation_summary": suggestion.ai_summary,
                    "metrics": {
                        "total_pickings": suggestion.total_pickings,
                        "total_lines": suggestion.total_lines,
                        "total_weight": 0.0,
                        "total_volume": 0.0,
                        "avg_priority_score": suggestion.avg_priority_score,
                        "avg_stock_ready_pct": suggestion.avg_stock_ready_pct,
                        "estimated_pick_minutes": suggestion.estimated_pick_minutes,
                        "baseline_single_pick_minutes": suggestion.baseline_single_pick_minutes,
                        "minutes_saved": 0.0,
                        "efficiency_benefit_pct": suggestion.efficiency_benefit_pct,
                        "recommended_picker_count": suggestion.recommended_picker_count,
                        "travel_efficiency_score": suggestion.estimated_travel_score,
                        "sla_risk_level": suggestion.sla_risk_level,
                        "zone_summary": suggestion.zone_summary,
                    },
                    "lines": [],
                },
            },
        )
        if not response:
            return None
        explanation = response.get("explanation") or ""
        risks = response.get("risks") or []
        benefits = response.get("benefits") or []
        lines = []
        if explanation:
            lines.append(explanation)
        if benefits:
            lines.append(_("Benefits: %s") % "; ".join(benefits))
        if risks:
            lines.append(_("Risks: %s") % "; ".join(risks))
        if response.get("suggested_picker_count"):
            lines.append(_("Suggested picker count: %s") % response["suggested_picker_count"])
        return "\n".join(lines)

    def simulate_suggestion(self, suggestion):
        # Run a what-if simulation for the current suggestion payload.
        response = self.request_json(
            "/api/wms/wave-suggestions/simulate",
            {
                "warehouse_id": suggestion.warehouse_id.id,
                "policy": self._serialize_policy(suggestion.policy_id),
                "suggestion_type": suggestion.suggestion_type,
                "eligible_pickings": [
                    self._serialize_picking(suggestion.policy_id, line.picking_id)
                    for line in suggestion.line_ids.filtered("selected")
                ],
            },
        )
        return response

    def build_policy_from_prompt(self, policy, prompt_text):
        # Convert a natural-language request into a structured policy proposal.
        response = self.request_json(
            "/api/wms/wave-policy/from-prompt",
            {
                "warehouse_id": policy.warehouse_id.id,
                "prompt_text": prompt_text,
                "base_policy": self._serialize_policy(policy),
            },
        )
        if not response:
            return None
        bridge_policy = response.get("policy") or {}
        proposal = {
            "policy_name": bridge_policy.get("policy_name") or policy.name,
            "wave_strategy": bridge_policy.get("wave_strategy") or policy.strategy_type,
            "max_wave_orders": bridge_policy.get("max_wave_orders", policy.max_wave_orders),
            "max_wave_lines": bridge_policy.get("max_wave_lines", policy.max_wave_lines),
            "eligibility": {
                "stock_reserved_pct_min": bridge_policy.get("min_stock_ready_pct", policy.min_stock_ready_pct),
                "allow_partial_ready": bridge_policy.get("allow_partial_ready", policy.allow_partial_ready),
                "exclude_blocked": bridge_policy.get("exclude_blocked", policy.exclude_blocked),
                "exclude_qc_hold": bridge_policy.get("exclude_qc_hold", policy.exclude_qc_hold),
                "include_after_replenishment": bridge_policy.get("include_after_replenishment", policy.include_after_replenishment),
            },
            "grouping_weights": {
                "priority_alignment": bridge_policy.get("priority_weight", policy.priority_weight),
                "zone_proximity": bridge_policy.get("zone_proximity_weight", policy.zone_proximity_weight),
                "dispatch_window_similarity": bridge_policy.get("dispatch_window_weight", policy.dispatch_window_weight),
                "carrier_similarity": bridge_policy.get("carrier_route_weight", policy.carrier_route_weight),
                "shipping_method_similarity": 10 if bridge_policy.get("group_by_shipping_method") else 0,
                "order_type_similarity": 10 if bridge_policy.get("group_by_order_type") else 0,
                "sku_overlap": bridge_policy.get("sku_affinity_weight", policy.sku_affinity_weight),
                "complexity_fit": bridge_policy.get("complexity_weight", policy.complexity_weight),
                "packaging_similarity": 10 if bridge_policy.get("group_by_packaging") else 0,
                "customer_sla_similarity": 10 if bridge_policy.get("group_by_customer_sla") else 0,
            },
            "constraints": [],
        }
        return {
            "policy": proposal,
            "understood_changes": response.get("understood_changes") or [],
            "unsupported_clauses": response.get("unsupported_clauses") or [],
        }
