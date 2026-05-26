import json
import logging
import re
from markupsafe import escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..services.wave_engine import PolicySimulationEngine, WaveSuggestionEngine
from ..services.wms_fastapi_bridge import WmsFastAPIBridgeClient

_logger = logging.getLogger(__name__)


class WmsWavePolicy(models.Model):
    # Policy records store the hard constraints, weights, and AI prompt state
    # that drive wave and batch suggestion generation.
    _name = "wms.wave.policy"
    _description = "WMS Wave Policy"
    _inherit = ["mail.thread", "mail.activity.mixin", "wms.ai.copilot.mixin"]
    _order = "active desc, sequence, id desc"

    name = fields.Char(required=True, tracking=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True, tracking=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company, index=True)
    warehouse_id = fields.Many2one("stock.warehouse", required=True, index=True, tracking=True)
    policy_mode = fields.Selection(
        [("wave", "Wave Policy"), ("batch", "Batch Policy")],
        default="wave",
        required=True,
        tracking=True,
    )
    # Compatibility field kept so older loaded views or records do not crash if they still reference it.
    operation_type_ids = fields.Many2many(
        "stock.picking.type",
        "wms_wave_policy_picking_type_rel",
        "policy_id",
        "picking_type_id",
        string="Operation Types",
    )
    strategy_type = fields.Selection(
        [
            ("urgency", "Urgency-first wave"),
            ("proximity", "Zone-optimized wave"),
            ("hybrid", "Cutoff-protected urgent wave"),
            ("carrier", "Carrier-aligned wave"),
            ("fast_lane", "Fast-lane small-order batch"),
        ],
        string="Suggestion Type",
        default="hybrid",
        required=True,
        tracking=True,
    )
    strategy_display_name = fields.Char(compute="_compute_strategy_display_name", readonly=True)
    max_wave_orders = fields.Integer(default=20, required=True)
    max_wave_lines = fields.Integer(default=120, required=True)
    max_wave_weight = fields.Float(default=0.0)
    max_wave_volume = fields.Float(default=0.0)
    min_stock_ready_pct = fields.Float(default=90.0, required=True)
    allow_partial_ready = fields.Boolean(default=False)
    exclude_blocked = fields.Boolean(default=True)
    group_by_carrier = fields.Boolean(default=True)
    group_by_route = fields.Boolean(default=False)
    group_by_temp_class = fields.Boolean(default=True)
    group_by_zone_preference = fields.Boolean(default=True)
    group_by_shipping_method = fields.Boolean(default=False)
    group_by_order_type = fields.Boolean(default=False)
    group_by_packaging = fields.Boolean(default=False)
    group_by_customer_sla = fields.Boolean(default=False)
    block_hazard_mismatch = fields.Boolean(default=True)
    enforce_dedicated_handling = fields.Boolean(default=True)
    exclude_qc_hold = fields.Boolean(default=True)
    include_after_replenishment = fields.Boolean(default=False)
    dispatch_window_tolerance_hours = fields.Float(default=4.0, required=True)
    max_zone_count = fields.Integer(default=3, required=True)
    max_picker_minutes = fields.Float(default=35.0, required=True)
    max_picker_count = fields.Integer(default=4, required=True)
    priority_weight = fields.Float(string="Priority Weight", default=20.0, required=True)
    zone_proximity_weight = fields.Float(string="Zone / Aisle / Bin Weight", default=20.0, required=True)
    dispatch_window_weight = fields.Float(string="Dispatch Window Weight", default=20.0, required=True)
    carrier_route_weight = fields.Float(string="Carrier / Route Weight", default=10.0, required=True)
    sku_affinity_weight = fields.Float(string="SKU Affinity Weight", default=10.0, required=True)
    complexity_weight = fields.Float(string="Order Size / Complexity Weight", default=10.0, required=True)
    stock_readiness_weight = fields.Float(string="Stock Readiness Weight", default=10.0, required=True)
    avg_seconds_per_line = fields.Float(default=90.0, required=True)
    avg_zone_switch_penalty = fields.Float(default=4.0, required=True)
    base_pick_overhead_minutes = fields.Float(default=5.0, required=True)
    partial_stock_penalty_minutes = fields.Float(default=8.0, required=True)
    auto_generate_enabled = fields.Boolean(default=False)
    auto_generate_type = fields.Selection([("wave", "Wave"), ("batch", "Batch")], default="wave", required=True)
    execution_output_mode = fields.Selection(
        [("wave", "Wave Suggestions"), ("batch", "Batch Suggestions")],
        default="wave",
        required=True,
    )
    auto_create_execution_on_approval = fields.Boolean(default=True)
    created_from_prompt = fields.Boolean(default=False, readonly=True)
    prompt_text = fields.Text(tracking=True)
    ai_json_config = fields.Text(string="AI Policy JSON")
    prompt_understood_changes_html = fields.Html(readonly=True, sanitize=False)
    prompt_unsupported_feedback_html = fields.Html(readonly=True, sanitize=False)
    approval_status = fields.Selection(
        [("draft", "Draft"), ("approved", "Approved"), ("archived", "Archived")],
        default="draft",
        tracking=True,
    )
    notes = fields.Text()
    suggestion_ids = fields.One2many("wms.wave.suggestion", "policy_id", string="Suggestions")
    audit_log_ids = fields.One2many("wms.wave.audit.log", "policy_id", string="Audit Logs")
    last_generated_at = fields.Datetime(readonly=True)
    last_recomputed_at = fields.Datetime(readonly=True)
    last_simulation_summary = fields.Text(readonly=True)
    last_simulation_json = fields.Text(readonly=True)
    recompute_needed = fields.Boolean(readonly=True)
    recompute_reason_summary = fields.Text(readonly=True)
    wave_mode_summary = fields.Text(compute="_compute_mode_summaries", readonly=True)
    batch_mode_summary = fields.Text(compute="_compute_mode_summaries", readonly=True)
    suggestion_count = fields.Integer(compute="_compute_suggestion_count")
    recommended_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    created_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    rejected_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    explained_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    avg_estimated_lines_per_hour = fields.Float(compute="_compute_goal_kpis")
    avg_travel_efficiency_score = fields.Float(compute="_compute_goal_kpis")
    low_sla_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    medium_sla_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    high_sla_suggestion_count = fields.Integer(compute="_compute_goal_kpis")
    audit_entry_count = fields.Integer(compute="_compute_goal_kpis")

    @api.depends("suggestion_ids")
    def _compute_suggestion_count(self):
        # Simple aggregate used in dashboard counters.
        for record in self:
            record.suggestion_count = len(record.suggestion_ids)

    @api.depends(
        "suggestion_ids.state",
        "suggestion_ids.ai_summary",
        "suggestion_ids.total_lines",
        "suggestion_ids.estimated_pick_minutes",
        "suggestion_ids.estimated_travel_score",
        "suggestion_ids.sla_risk_level",
        "audit_log_ids",
    )
    def _compute_goal_kpis(self):
        # Fold the suggestion stream into management-friendly KPI values.
        for record in self:
            active_suggestions = record.suggestion_ids.filtered(lambda item: item.state in ("recommended", "approved", "created"))
            created = record.suggestion_ids.filtered(lambda item: item.state == "created")
            rejected = record.suggestion_ids.filtered(lambda item: item.state == "rejected")
            recommended = record.suggestion_ids.filtered(lambda item: item.state == "recommended")
            explained = record.suggestion_ids.filtered(lambda item: bool(item.ai_summary))
            total_lines = sum(active_suggestions.mapped("total_lines"))
            total_minutes = sum(active_suggestions.mapped("estimated_pick_minutes"))
            record.recommended_suggestion_count = len(recommended)
            record.created_suggestion_count = len(created)
            record.rejected_suggestion_count = len(rejected)
            record.explained_suggestion_count = len(explained)
            record.avg_estimated_lines_per_hour = round((total_lines / total_minutes) * 60.0, 2) if total_minutes else 0.0
            record.avg_travel_efficiency_score = (
                round(sum(active_suggestions.mapped("estimated_travel_score")) / len(active_suggestions), 2) if active_suggestions else 0.0
            )
            record.low_sla_suggestion_count = len(active_suggestions.filtered(lambda item: item.sla_risk_level == "low"))
            record.medium_sla_suggestion_count = len(active_suggestions.filtered(lambda item: item.sla_risk_level == "medium"))
            record.high_sla_suggestion_count = len(active_suggestions.filtered(lambda item: item.sla_risk_level == "high"))
            record.audit_entry_count = len(record.audit_log_ids)

    @api.depends(
        "max_wave_orders",
        "max_wave_lines",
        "dispatch_window_tolerance_hours",
        "max_picker_minutes",
        "max_picker_count",
        "max_zone_count",
        "strategy_type",
        "policy_mode",
        "allow_partial_ready",
        "min_stock_ready_pct",
    )
    def _compute_mode_summaries(self):
        # Explain the practical difference between wave and batch using the
        # same configured limits.
        for record in self:
            wave_lines = [
                "Wave mode is for release planning in a controlled time bucket.",
                "It uses the full policy limits configured here.",
                "Main focus: urgency, dispatch timing, and broader grouped release.",
                "Current strategy name: %s." % record.strategy_display_name,
                "Current wave limits: up to %s orders, %s lines, %s zones, and %s picker(s)." % (
                    record.max_wave_orders or "unlimited",
                    record.max_wave_lines or "unlimited",
                    record.max_zone_count or "unlimited",
                    record.max_picker_count or "unlimited",
                ),
                "Dispatch tolerance for wave grouping: %.1f hour(s)." % (record.dispatch_window_tolerance_hours or 0.0),
            ]
            batch_max_orders = min(record.max_wave_orders, 3) if record.max_wave_orders else 3
            batch_max_lines = min(record.max_wave_lines, 30) if record.max_wave_lines else 30
            batch_max_zones = min(record.max_zone_count, 2) if record.max_zone_count else 2
            batch_max_pickers = min(record.max_picker_count, 1) if record.max_picker_count else 1
            batch_lines = [
                "Batch mode is for smaller picker-friendly execution groups.",
                "It applies stricter engine defaults even when this policy is shared with waves.",
                "Main focus: compact workload, fewer zones, and one-picker-friendly grouping.",
                "Current strategy name: %s." % record.strategy_display_name,
                "Current effective batch limits: up to %s orders, %s lines, %s zones, and %s picker(s)." % (
                    batch_max_orders,
                    batch_max_lines,
                    batch_max_zones,
                    batch_max_pickers,
                ),
                "Batch mode still checks timing, but it prioritizes compact execution more than broad release planning.",
            ]
            record.wave_mode_summary = "\n".join("- %s" % line for line in wave_lines)
            record.batch_mode_summary = "\n".join("- %s" % line for line in batch_lines)

    @api.depends(
        "strategy_type",
        "policy_mode",
        "allow_partial_ready",
        "dispatch_window_tolerance_hours",
        "min_stock_ready_pct",
        "max_picker_count",
    )
    def _compute_strategy_display_name(self):
        # Keep the display label aligned with the active gating rules.
        for record in self:
            record.strategy_display_name = record._get_strategy_display_name()

    def _get_strategy_display_name(self):
        # Return a concise human-readable name for the selected strategy.
        self.ensure_one()
        if self.strategy_type == "urgency":
            if not self.allow_partial_ready:
                return "Partial-ready exclusion wave"
            if (self.dispatch_window_tolerance_hours or 0.0) <= 2.0 and (self.min_stock_ready_pct or 0.0) >= 95.0:
                return "Cutoff-protected urgent wave"
            return "Urgency-first wave"
        if self.strategy_type == "proximity":
            return "Zone-optimized wave"
        if self.strategy_type == "carrier":
            return "Carrier-aligned wave"
        if self.strategy_type == "fast_lane":
            if self.policy_mode == "batch" and (self.max_picker_count or 0) <= 1:
                return "Single-picker batch"
            return "Fast-lane small-order batch"
        if not self.allow_partial_ready:
            return "Partial-ready exclusion wave"
        return "Cutoff-protected urgent wave"

    @api.onchange("policy_mode")
    def _onchange_policy_mode(self):
        # Keep automatic generation aligned with the selected policy mode.
        for record in self:
            if record.policy_mode == "batch":
                record.auto_generate_type = "batch"
                record.execution_output_mode = "batch"
            else:
                record.auto_generate_type = "wave"
                record.execution_output_mode = "wave"

    @api.onchange("prompt_text")
    def _onchange_prompt_text(self):
        # Clearing the prompt should also clear any generated preview state.
        for record in self:
            if not (record.prompt_text or "").strip():
                record.ai_json_config = False
                record.prompt_understood_changes_html = False
                record.prompt_unsupported_feedback_html = False
                record.created_from_prompt = False

    def write(self, vals):
        # Preserve the previous state before writing so audit entries can show
        # real field-level changes.
        reset_prompt_preview = "prompt_text" in vals and not (vals.get("prompt_text") or "").strip()
        if reset_prompt_preview:
            vals = dict(vals)
            vals.update(
                {
                    "ai_json_config": False,
                    "prompt_understood_changes_html": False,
                    "prompt_unsupported_feedback_html": False,
                    "created_from_prompt": False,
                }
            )
        audit_fields = {
            "name",
            "sequence",
            "active",
            "company_id",
            "warehouse_id",
            "policy_mode",
            "strategy_type",
            "max_wave_orders",
            "max_wave_lines",
            "max_wave_weight",
            "max_wave_volume",
            "min_stock_ready_pct",
            "allow_partial_ready",
            "exclude_blocked",
            "group_by_carrier",
            "group_by_route",
            "group_by_temp_class",
            "group_by_zone_preference",
            "group_by_shipping_method",
            "group_by_order_type",
            "group_by_packaging",
            "group_by_customer_sla",
            "block_hazard_mismatch",
            "enforce_dedicated_handling",
            "exclude_qc_hold",
            "include_after_replenishment",
            "dispatch_window_tolerance_hours",
            "max_zone_count",
            "max_picker_minutes",
            "max_picker_count",
            "priority_weight",
            "zone_proximity_weight",
            "dispatch_window_weight",
            "carrier_route_weight",
            "sku_affinity_weight",
            "complexity_weight",
            "stock_readiness_weight",
            "avg_seconds_per_line",
            "avg_zone_switch_penalty",
            "base_pick_overhead_minutes",
            "partial_stock_penalty_minutes",
            "auto_generate_enabled",
            "auto_generate_type",
            "execution_output_mode",
            "auto_create_execution_on_approval",
            "prompt_text",
            "ai_json_config",
            "notes",
            "approval_status",
        }
        tracked = bool(audit_fields & set(vals))
        before_records = {}
        if tracked and not self.env.context.get("wms_wave_skip_audit_log"):
            for record in self:
                before_records[record.id] = {
                    "name": record.name,
                    "sequence": record.sequence,
                    "active": record.active,
                    "company_id": record.company_id.id if record.company_id else False,
                    "warehouse_id": record.warehouse_id.id if record.warehouse_id else False,
                    "policy_mode": record.policy_mode,
                    "strategy_type": record.strategy_type,
                    "max_wave_orders": record.max_wave_orders,
                    "max_wave_lines": record.max_wave_lines,
                    "max_wave_weight": record.max_wave_weight,
                    "max_wave_volume": record.max_wave_volume,
                    "min_stock_ready_pct": record.min_stock_ready_pct,
                    "allow_partial_ready": record.allow_partial_ready,
                    "exclude_blocked": record.exclude_blocked,
                    "group_by_carrier": record.group_by_carrier,
                    "group_by_route": record.group_by_route,
                    "group_by_temp_class": record.group_by_temp_class,
                    "group_by_zone_preference": record.group_by_zone_preference,
                    "group_by_shipping_method": record.group_by_shipping_method,
                    "group_by_order_type": record.group_by_order_type,
                    "group_by_packaging": record.group_by_packaging,
                    "group_by_customer_sla": record.group_by_customer_sla,
                    "block_hazard_mismatch": record.block_hazard_mismatch,
                    "enforce_dedicated_handling": record.enforce_dedicated_handling,
                    "exclude_qc_hold": record.exclude_qc_hold,
                    "include_after_replenishment": record.include_after_replenishment,
                    "dispatch_window_tolerance_hours": record.dispatch_window_tolerance_hours,
                    "max_zone_count": record.max_zone_count,
                    "max_picker_minutes": record.max_picker_minutes,
                    "max_picker_count": record.max_picker_count,
                    "priority_weight": record.priority_weight,
                    "zone_proximity_weight": record.zone_proximity_weight,
                    "dispatch_window_weight": record.dispatch_window_weight,
                    "carrier_route_weight": record.carrier_route_weight,
                    "sku_affinity_weight": record.sku_affinity_weight,
                    "complexity_weight": record.complexity_weight,
                    "stock_readiness_weight": record.stock_readiness_weight,
                    "avg_seconds_per_line": record.avg_seconds_per_line,
                    "avg_zone_switch_penalty": record.avg_zone_switch_penalty,
                    "base_pick_overhead_minutes": record.base_pick_overhead_minutes,
                    "partial_stock_penalty_minutes": record.partial_stock_penalty_minutes,
                    "auto_generate_enabled": record.auto_generate_enabled,
                    "auto_generate_type": record.auto_generate_type,
                    "execution_output_mode": record.execution_output_mode,
                    "auto_create_execution_on_approval": record.auto_create_execution_on_approval,
                    "prompt_text": record.prompt_text,
                    "ai_json_config": record.ai_json_config,
                    "notes": record.notes,
                    "approval_status": record.approval_status,
                }
        result = super().write(vals)
        if tracked and not self.env.context.get("wms_wave_skip_audit_log"):
            for record in self:
                detail = record._build_policy_audit_detail(vals, before_records.get(record.id))
                if detail:
                    record._log_policy_action("modified", detail=detail)
        return result

    def unlink(self):
        # Log deletions before the record disappears.
        audit_entries = [
            {
                "policy_id": record.id,
                "action_type": "deleted",
                "detail": _("Deleted policy %(name)s.") % {"name": record.display_name},
                "reference_name": record.name,
            }
            for record in self
        ]
        result = super().unlink()
        if audit_entries and not self.env.context.get("wms_wave_skip_audit_log"):
            self.env["wms.wave.audit.log"].create_audit_entry(audit_entries)
        return result

    @api.constrains("min_stock_ready_pct")
    def _check_readiness_pct(self):
        for record in self:
            if record.min_stock_ready_pct < 0 or record.min_stock_ready_pct > 100:
                raise ValidationError(_("Minimum stock readiness must be between 0 and 100."))

    def _default_policy_json(self):
        self.ensure_one()
        return {
            "policy_name": self.name,
            "wave_strategy": self.strategy_type,
            "max_wave_orders": self.max_wave_orders,
            "max_wave_lines": self.max_wave_lines,
            "eligibility": {
                "stock_reserved_pct_min": self.min_stock_ready_pct,
                "allow_partial_ready": self.allow_partial_ready,
                "exclude_blocked": self.exclude_blocked,
                "exclude_qc_hold": self.exclude_qc_hold,
                "include_after_replenishment": self.include_after_replenishment,
            },
            "grouping_weights": {
                "priority_alignment": self.priority_weight,
                "zone_proximity": self.zone_proximity_weight,
                "dispatch_window_similarity": self.dispatch_window_weight,
                "carrier_similarity": self.carrier_route_weight,
                "shipping_method_similarity": 0,
                "order_type_similarity": 0,
                "sku_overlap": self.sku_affinity_weight,
                "complexity_fit": self.complexity_weight,
                "stock_readiness": self.stock_readiness_weight,
                "packaging_similarity": 0,
                "customer_sla_similarity": 0,
            },
            "constraints": self._default_constraints(),
        }

    def _get_grouping_weights(self):
        self.ensure_one()
        default = self._default_policy_json()["grouping_weights"]
        if not self.ai_json_config:
            return default
        try:
            proposal = json.loads(self.ai_json_config)
        except json.JSONDecodeError:
            return default
        if not isinstance(proposal, dict):
            return default
        weights = proposal.get("grouping_weights") or {}
        if not isinstance(weights, dict):
            return default
        return {
            "priority_alignment": float(weights.get("priority_alignment", default["priority_alignment"])),
            "zone_proximity": float(weights.get("zone_proximity", default["zone_proximity"])),
            "dispatch_window_similarity": float(weights.get("dispatch_window_similarity", default["dispatch_window_similarity"])),
            "carrier_similarity": float(weights.get("carrier_similarity", default["carrier_similarity"])),
            "shipping_method_similarity": float(weights.get("shipping_method_similarity", default["shipping_method_similarity"])),
            "order_type_similarity": float(weights.get("order_type_similarity", default["order_type_similarity"])),
            "sku_overlap": float(weights.get("sku_overlap", default["sku_overlap"])),
            "complexity_fit": float(weights.get("complexity_fit", default["complexity_fit"])),
            "stock_readiness": float(weights.get("stock_readiness", default["stock_readiness"])),
            "packaging_similarity": float(weights.get("packaging_similarity", default["packaging_similarity"])),
            "customer_sla_similarity": float(weights.get("customer_sla_similarity", default["customer_sla_similarity"])),
        }

    def _default_constraints(self):
        self.ensure_one()
        constraints = [
            "dispatch window must stay within tolerance",
            "blocked pickings excluded when policy requires it",
            "pickings under minimum readiness are excluded",
        ]
        if self.group_by_temp_class:
            constraints.append("temperature class must match")
        if self.group_by_shipping_method:
            constraints.append("shipping method must match")
        if self.group_by_order_type:
            constraints.append("order type must match")
        if self.group_by_packaging:
            constraints.append("packaging profile must match")
        if self.group_by_customer_sla:
            constraints.append("customer SLA class must match")
        if self.block_hazard_mismatch:
            constraints.append("hazard category must be compatible")
        if self.enforce_dedicated_handling:
            constraints.append("dedicated-handling pickings must stay isolated")
        if self.exclude_qc_hold:
            constraints.append("QC or approval hold pickings are excluded")
        if not self.include_after_replenishment:
            constraints.append("pickings pending replenishment are excluded")
        return constraints

    def action_generate_policy_preview(self):
        for record in self:
            prompt_text = (record.prompt_text or "").strip()
            if not prompt_text:
                record.write(
                    {
                        "ai_json_config": False,
                        "prompt_understood_changes_html": False,
                        "prompt_unsupported_feedback_html": False,
                        "created_from_prompt": False,
                    }
                )
                continue
            proposal = record._build_wave_policy_proposal(prompt_text)
            record.write(
                {
                    "ai_json_config": json.dumps(proposal, indent=2),
                    "created_from_prompt": True,
                    "prompt_understood_changes_html": record._build_interpreted_changes_html(
                        proposal.get("understood_changes") or []
                    ),
                    "prompt_unsupported_feedback_html": record._build_unsupported_feedback_html(
                        proposal.get("unsupported_clauses") or []
                    ),
                }
            )
        return True

    def action_apply_prompt_policy(self):
        for record in self:
            if not record.ai_json_config:
                raise ValidationError(_("Generate a preview before applying the policy prompt."))
            proposal = json.loads(record.ai_json_config)
            weights = proposal.get("grouping_weights", {})
            constraints = [item.lower() for item in (proposal.get("constraints") or [])]
            understood_changes = [item.lower() for item in (proposal.get("understood_changes") or [])]
            record.write(
                {
                    "strategy_type": proposal.get("wave_strategy") or record.strategy_type,
                    "max_wave_orders": int(proposal.get("max_wave_orders") or record.max_wave_orders),
                    "max_wave_lines": int(proposal.get("max_wave_lines") or record.max_wave_lines),
                    "max_picker_minutes": float(proposal.get("max_picker_minutes") or record.max_picker_minutes),
                    "max_picker_count": int(proposal.get("max_picker_count") or record.max_picker_count),
                    "min_stock_ready_pct": float(
                        (proposal.get("eligibility") or {}).get("stock_reserved_pct_min", record.min_stock_ready_pct)
                    ),
                    "priority_weight": float(weights.get("priority_alignment", record.priority_weight)),
                    "zone_proximity_weight": float(weights.get("zone_proximity", record.zone_proximity_weight)),
                    "dispatch_window_weight": float(weights.get("dispatch_window_similarity", record.dispatch_window_weight)),
                    "carrier_route_weight": float(weights.get("carrier_similarity", record.carrier_route_weight)),
                    "sku_affinity_weight": float(weights.get("sku_overlap", record.sku_affinity_weight)),
                    "complexity_weight": float(weights.get("complexity_fit", record.complexity_weight)),
                    "stock_readiness_weight": float(weights.get("stock_readiness", record.stock_readiness_weight)),
                    "allow_partial_ready": not any("under minimum readiness are excluded" in item for item in constraints),
                    "exclude_blocked": any("exclude blocked pickings" in item for item in understood_changes)
                    or record.exclude_blocked,
                    "group_by_carrier": bool(weights.get("carrier_similarity", 0) > 0),
                    "group_by_zone_preference": bool(weights.get("zone_proximity", 0) > 0),
                    "group_by_temp_class": any("temperature class must match" in item for item in constraints)
                    or record.group_by_temp_class,
                    "group_by_shipping_method": bool(weights.get("shipping_method_similarity", 0) > 0),
                    "group_by_order_type": bool(weights.get("order_type_similarity", 0) > 0),
                    "group_by_packaging": bool(weights.get("packaging_similarity", 0) > 0),
                    "group_by_customer_sla": bool(weights.get("customer_sla_similarity", 0) > 0),
                    "block_hazard_mismatch": True,
                    "enforce_dedicated_handling": True,
                    "exclude_qc_hold": any("qc or approval hold" in item for item in constraints) or record.exclude_qc_hold,
                    "include_after_replenishment": not any("pending replenishment are excluded" in item for item in constraints),
                    "approval_status": "approved",
                    "notes": record._build_prompt_application_note(proposal),
                }
            )
        return True

    def action_approve_policy(self):
        self.write({"approval_status": "approved"})
        return True

    def action_archive_policy(self):
        self.write({"approval_status": "archived", "active": False})
        return True

    def action_generate_wave_suggestions(self):
        return self._action_generate_suggestions("wave")

    def action_generate_batch_suggestions(self):
        return self._action_generate_suggestions("batch")

    def action_recompute_wave_suggestions(self):
        self.ensure_one()
        return self._action_generate_suggestions("wave")

    def action_recompute_batch_suggestions(self):
        self.ensure_one()
        return self._action_generate_suggestions("batch")

    def action_debug_candidate_pool(self):
        self.ensure_one()
        breakdown = self._build_candidate_pool_breakdown()
        title_mode = _("Wave") if self.policy_mode == "wave" else _("Batch")
        lines = [
            _("Candidate pool for %(policy)s (%(mode)s)") % {"policy": self.display_name, "mode": self.policy_mode},
            _("Warehouse scope: %(warehouse)s") % {"warehouse": self.warehouse_id.display_name},
            _("Records in scope: %(scope)s") % {"scope": breakdown["scope_count"]},
            _("Already batched: %(batched)s") % {"batched": breakdown["batched_count"]},
            _("Strict eligible: %(strict)s") % {"strict": breakdown["strict_eligible_count"]},
            _("Relaxed eligible: %(relaxed)s") % {"relaxed": breakdown["relaxed_eligible_count"]},
        ]
        if breakdown["reasons"]:
            lines.append(_("Primary exclusion reasons:"))
            for reason, count in breakdown["reasons"].items():
                lines.append(_("- %(reason)s: %(count)s") % {"reason": reason, "count": count})
        if breakdown["grouping_blockers"]:
            lines.append(_("Why eligible orders are not grouped:"))
            for reason, count in breakdown["grouping_blockers"].items():
                lines.append(_("- %(reason)s: %(count)s pair(s)") % {"reason": reason, "count": count})
        message = "\n".join(lines)
        body = "<br/>".join(escape(line) for line in lines)
        self.message_post(body=body)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("%(title_mode)s Candidate Check") % {"title_mode": title_mode},
                "message": message,
                "type": "warning" if breakdown["strict_eligible_count"] == 0 else "success",
                "sticky": False,
            },
        }

    def _action_generate_suggestions(self, suggestion_type):
        self.ensure_one()
        self._validate_policy_mode(suggestion_type)
        suggestions = self.generate_suggestions(suggestion_type=suggestion_type)
        action_xmlid = (
            "wms_ai_wave_batch.action_wms_batch_suggestion"
            if suggestion_type == "batch"
            else "wms_ai_wave_batch.action_wms_wave_only_suggestion"
        )
        action = self.env["ir.actions.actions"]._for_xml_id(action_xmlid)
        action["domain"] = [("id", "in", suggestions.ids), ("suggestion_type", "=", suggestion_type)]
        return action

    def generate_suggestions(self, suggestion_type="wave"):
        suggestion_model = self.env["wms.wave.suggestion"]
        created = suggestion_model.browse()
        for record in self:
            if record.approval_status != "approved":
                raise UserError(_("Approve the policy before generating suggestions."))
            record._validate_policy_mode(suggestion_type)
            policy = record.sudo()
            if suggestion_type == "wave":
                policy = policy.with_context(wave_include_batched_pickings=True)
            policy._cleanup_open_suggestions(suggestion_type)
            results = policy._generate_suggestions_with_bridge(suggestion_type)
            if not results:
                engine = WaveSuggestionEngine(self.env, policy, suggestion_type=suggestion_type)
                results = engine.generate()
            if suggestion_type == "batch":
                relaxed_policy = policy.with_context(wave_include_batched_pickings=True)
                relaxed_results = relaxed_policy._generate_suggestions_with_bridge(suggestion_type)
                if not relaxed_results:
                    engine = WaveSuggestionEngine(self.env, relaxed_policy, suggestion_type=suggestion_type)
                    relaxed_results = engine.generate()
                if relaxed_results:
                    results = relaxed_results
            if not results:
                if suggestion_type == "batch":
                    now = fields.Datetime.now()
                    policy.write({"last_generated_at": now, "last_recomputed_at": now, "recompute_needed": False, "recompute_reason_summary": False})
                    policy._log_policy_action("generated", detail="0 batch suggestion(s) generated; no eligible pickings matched the policy filters.")
                    continue
                raise UserError(record._build_no_suggestion_message(suggestion_type))
            for index, payload in enumerate(results, start=1):
                created |= suggestion_model.create_from_engine_payload(policy, payload, suggestion_type, index)
            now = fields.Datetime.now()
            policy.write({"last_generated_at": now, "last_recomputed_at": now, "recompute_needed": False, "recompute_reason_summary": False})
            policy._log_policy_action("generated", detail="%s %s suggestion(s) generated." % (len(results), suggestion_type))
        return created

    def _cleanup_open_suggestions(self, suggestion_type):
        self.ensure_one()
        open_suggestions = self.env["wms.wave.suggestion"].search(
            [
                ("policy_id", "=", self.id),
                ("suggestion_type", "=", suggestion_type),
                ("state", "in", ["draft", "recommended", "rejected"]),
            ]
        )
        if open_suggestions:
            count = len(open_suggestions)
            open_suggestions.unlink()
            self._log_policy_action(
                "modified",
                detail=_("Cleared %s existing %s suggestion(s) before regenerating.") % (count, suggestion_type),
            )

    def _validate_policy_mode(self, suggestion_type):
        self.ensure_one()
        if self.policy_mode != suggestion_type:
            raise UserError(
                _("This is a %(policy_mode)s policy, so it can only generate %(policy_mode)s suggestions.") % {
                    "policy_mode": self.policy_mode,
                }
            )

    def _get_eligible_pickings(self):
        self.ensure_one()
        warehouse_ids = self.env.context.get("wave_warehouse_ids") or []
        include_batched_pickings = bool(self.env.context.get("wave_include_batched_pickings"))
        base_domain = [
            ("company_id", "=", self.company_id.id),
            ("state", "not in", ["cancel", "done"]),
        ]
        if not include_batched_pickings:
            base_domain.append(("batch_id", "=", False))
        if warehouse_ids:
            base_domain.append(("picking_type_id.warehouse_id", "in", warehouse_ids))
        else:
            base_domain.append(("picking_type_id.warehouse_id", "=", self.warehouse_id.id))

        def _search_pickings(state_values):
            domain = list(base_domain)
            domain.append(("state", "in", state_values))
            return self.env["stock.picking"].search(
                domain,
                order="x_ai_priority_score desc, x_display_priority_rank asc, scheduled_date asc, id asc",
            )

        candidate_pickings = _search_pickings(["assigned", "confirmed", "waiting"])
        self._capture_generation_exceptions(candidate_pickings)
        final_states = ["assigned", "confirmed"] if not self.allow_partial_ready else ["assigned", "confirmed", "waiting"]
        eligible_pickings = _search_pickings(final_states)
        return eligible_pickings

    def _build_candidate_pool_breakdown(self):
        self.ensure_one()
        warehouse_ids = self.env.context.get("wave_warehouse_ids") or [self.warehouse_id.id]
        candidate_domain = [
            ("company_id", "=", self.company_id.id),
            ("picking_type_id.warehouse_id", "in", warehouse_ids),
            ("state", "in", ["assigned", "confirmed", "waiting"]),
        ]
        scope_pickings = self.env["stock.picking"].search(candidate_domain)
        strict_candidates = scope_pickings.filtered(lambda picking: not picking.batch_id)
        relaxed_candidates = scope_pickings
        strict_eligible = self.env["stock.picking"]
        relaxed_eligible = self.env["stock.picking"]
        reasons = {
            _("Readiness below minimum"): 0,
            _("Blocked by readiness rules"): 0,
            _("QC hold"): 0,
            _("Pending replenishment"): 0,
        }
        for picking in strict_candidates:
            payload = picking._get_wave_candidate_payload(self)
            if self._is_payload_allowed_for_policy(payload):
                strict_eligible |= picking
                continue
            reason = self._get_candidate_exclusion_reason(payload)
            if reason and reason in reasons:
                reasons[reason] += 1
        for picking in relaxed_candidates:
            payload = picking._get_wave_candidate_payload(self)
            if self._is_payload_allowed_for_policy(payload):
                relaxed_eligible |= picking
        grouping_blockers = self._build_grouping_blocker_breakdown(strict_eligible or relaxed_eligible)
        return {
            "scope_count": len(scope_pickings),
            "batched_count": len(scope_pickings.filtered(lambda picking: bool(picking.batch_id))),
            "strict_eligible_count": len(strict_eligible),
            "relaxed_eligible_count": len(relaxed_eligible),
            "reasons": {reason: count for reason, count in reasons.items() if count},
            "grouping_blockers": grouping_blockers,
        }

    def _get_candidate_exclusion_reason(self, payload):
        self.ensure_one()
        if not payload:
            return False
        if payload.get("readiness_pct", 0.0) < self.min_stock_ready_pct and (
            self._requires_hard_min_stock_ready() or not self.allow_partial_ready
        ):
            return _("Readiness below minimum")
        if self.exclude_blocked and payload.get("blocked"):
            return _("Blocked by readiness rules")
        if self.exclude_qc_hold and payload.get("qc_hold"):
            return _("QC hold")
        if payload.get("replenishment_pending") and not self.include_after_replenishment:
            return _("Pending replenishment")
        return False

    def _build_grouping_blocker_breakdown(self, pickings):
        self.ensure_one()
        blocker_counts = {}
        pickings = pickings or self.env["stock.picking"]
        if len(pickings) < 2:
            return blocker_counts
        engine = WaveSuggestionEngine(self.env, self, suggestion_type=self.policy_mode)
        payloads = [picking._get_wave_candidate_payload(self) for picking in pickings]
        for index, left in enumerate(payloads):
            for right in payloads[index + 1 :]:
                reasons = engine._blocked_pair_reasons(left, right)
                for reason in reasons:
                    blocker_counts[reason] = blocker_counts.get(reason, 0) + 1
        return dict(sorted(blocker_counts.items(), key=lambda item: (-item[1], item[0])))

    def _requires_hard_min_stock_ready(self):
        self.ensure_one()
        return self.policy_mode == "batch"

    def _capture_generation_exceptions(self, pickings):
        self.ensure_one()
        exception_model = self.env["wms.wave.exception"]
        for picking in pickings:
            payload = picking._get_wave_candidate_payload(self)
            exception_model.build_exception_from_payload(self, picking, payload)

    def _is_payload_allowed_for_policy(self, payload):
        self.ensure_one()
        if not payload:
            return False
        if payload.get("readiness_pct", 0.0) < self.min_stock_ready_pct and (
            self._requires_hard_min_stock_ready() or not self.allow_partial_ready
        ):
            return False
        if self.exclude_blocked and payload.get("blocked"):
            return False
        if self.exclude_qc_hold and payload.get("qc_hold"):
            return False
        if payload.get("replenishment_pending") and not self.include_after_replenishment:
            return False
        return True

    def _build_no_suggestion_message(self, suggestion_type):
        self.ensure_one()
        return _(
            "No %(stype)s suggestions could be generated for policy '%(policy)s'.\n"
            "Check these filters:\n"
            "- Warehouse: %(warehouse)s\n"
            "- Minimum Stock Ready %%: %(ready)s\n"
            "- Allow Partial Ready: %(partial)s\n"
            "- Exclude Blocked: %(blocked)s\n"
            "- Exclude QC Hold: %(qc)s\n"
            "- Include After Replenishment: %(replenishment)s\n"
            "- Max Wave Orders: %(orders)s"
        ) % {
            "stype": suggestion_type,
            "policy": self.display_name,
            "warehouse": self.warehouse_id.display_name,
            "ready": self.min_stock_ready_pct,
            "partial": _("Yes") if self.allow_partial_ready else _("No"),
            "blocked": _("Yes") if self.exclude_blocked else _("No"),
            "qc": _("Yes") if self.exclude_qc_hold else _("No"),
            "replenishment": _("Yes") if self.include_after_replenishment else _("No"),
            "orders": self.max_wave_orders,
        }

    def _build_wave_policy_proposal(self, prompt_text):
        policy_name = self.name or "Wave Policy"
        interpreted = self._interpret_policy_prompt(prompt_text)
        if not (prompt_text or "").strip():
            return self._build_wave_policy_proposal_heuristic("", policy_name)
        bridge_proposal = self._build_wave_policy_proposal_with_bridge(prompt_text, policy_name)
        if bridge_proposal:
            return self._enrich_prompt_feedback(
                self._merge_proposal_with_manual_values(bridge_proposal),
                interpreted,
            )
        if self._is_ai_configured():
            try:
                proposal = self._build_wave_policy_proposal_with_ai(prompt_text, policy_name)
                return self._enrich_prompt_feedback(
                    self._merge_proposal_with_manual_values(proposal),
                    interpreted,
                )
            except Exception as error:
                _logger.warning("Wave prompt builder fallback used for policy %s: %s", self.display_name, error)
        return self._build_wave_policy_proposal_heuristic(prompt_text, policy_name)

    def _get_fastapi_bridge_client(self):
        return WmsFastAPIBridgeClient(self.env)

    def _generate_suggestions_with_bridge(self, suggestion_type):
        self.ensure_one()
        client = self._get_fastapi_bridge_client()
        if not client.is_configured():
            return []
        try:
            return client.generate_suggestions(self, suggestion_type=suggestion_type)
        except Exception as error:
            _logger.warning("WMS FastAPI bridge generation failed for policy %s: %s", self.display_name, error)
            return []

    def _build_wave_policy_proposal_with_bridge(self, prompt_text, policy_name):
        client = self._get_fastapi_bridge_client()
        if not client.is_configured():
            return None
        try:
            response = client.build_policy_from_prompt(self, prompt_text)
            if not response:
                return None
            proposal = response.get("proposal") or {}
            if proposal:
                return proposal
            policy = response.get("policy") or {}
            return {
                "policy_name": policy.get("policy_name") or policy_name,
                "wave_strategy": policy.get("wave_strategy") or self.strategy_type,
                "max_wave_orders": policy.get("max_wave_orders", self.max_wave_orders),
                "max_wave_lines": policy.get("max_wave_lines", self.max_wave_lines),
                "eligibility": {
                    "stock_reserved_pct_min": policy.get("min_stock_ready_pct", self.min_stock_ready_pct),
                    "allow_partial_ready": policy.get("allow_partial_ready", self.allow_partial_ready),
                    "exclude_blocked": policy.get("exclude_blocked", self.exclude_blocked),
                    "exclude_qc_hold": policy.get("exclude_qc_hold", self.exclude_qc_hold),
                    "include_after_replenishment": policy.get("include_after_replenishment", self.include_after_replenishment),
                },
                "grouping_weights": {
                    "priority_alignment": policy.get("priority_weight", self.priority_weight),
                    "zone_proximity": policy.get("zone_proximity_weight", self.zone_proximity_weight),
                    "dispatch_window_similarity": policy.get("dispatch_window_weight", self.dispatch_window_weight),
                    "carrier_similarity": policy.get("carrier_route_weight", self.carrier_route_weight),
                    "shipping_method_similarity": 10 if policy.get("group_by_shipping_method") else 0,
                    "order_type_similarity": 10 if policy.get("group_by_order_type") else 0,
                    "sku_overlap": policy.get("sku_affinity_weight", self.sku_affinity_weight),
                    "complexity_fit": policy.get("complexity_weight", self.complexity_weight),
                    "packaging_similarity": 10 if policy.get("group_by_packaging") else 0,
                    "customer_sla_similarity": 10 if policy.get("group_by_customer_sla") else 0,
                },
                "constraints": [],
                "understood_changes": response.get("understood_changes") or [],
                "unsupported_clauses": response.get("unsupported_clauses") or [],
            }
        except Exception as error:
            _logger.warning("WMS FastAPI bridge policy prompt failed for %s: %s", self.display_name, error)
            return None

    def _build_wave_policy_proposal_heuristic(self, prompt_text, policy_name):
        config = self._default_policy_json()
        config["policy_name"] = policy_name
        parsed = self._interpret_policy_prompt(prompt_text)
        config["wave_strategy"] = parsed.get("wave_strategy") or config["wave_strategy"]
        config["max_wave_orders"] = parsed.get("max_wave_orders", config["max_wave_orders"])
        config["max_wave_lines"] = parsed.get("max_wave_lines", config["max_wave_lines"])
        config["eligibility"]["stock_reserved_pct_min"] = parsed.get(
            "stock_reserved_pct_min",
            config["eligibility"]["stock_reserved_pct_min"],
        )
        config["grouping_weights"].update(parsed.get("grouping_weights") or {})
        extra_constraints = parsed.get("constraints") or []
        for constraint in extra_constraints:
            if constraint not in config["constraints"]:
                config["constraints"].append(constraint)
        return self._enrich_prompt_feedback(self._merge_proposal_with_manual_values(config), parsed)

    def _extract_first_integer(self, prompt, patterns):
        text = prompt or ""
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                try:
                    return int(match.group(1))
                except (TypeError, ValueError):
                    continue
        return None

    def _split_prompt_clauses(self, prompt):
        text = (prompt or "").strip()
        if not text:
            return []
        raw_parts = re.split(r",|\band\b|\bthen\b|\balso\b", text, flags=re.IGNORECASE)
        return [part.strip(" .") for part in raw_parts if part.strip(" .")]

    def _interpret_policy_prompt(self, prompt_text):
        prompt = (prompt_text or "").lower()
        weights = {}
        constraints = []
        understood = []
        mapped_clauses = set()
        proposal = {"grouping_weights": weights, "constraints": constraints, "understood_changes": understood}

        def mark(*keywords):
            for clause in self._split_prompt_clauses(prompt_text):
                clause_lower = clause.lower()
                if any(keyword in clause_lower for keyword in keywords):
                    mapped_clauses.add(clause)

        if "marketplace" in prompt or "same-day" in prompt or "urgent" in prompt:
            proposal["wave_strategy"] = "urgency"
            weights["priority_alignment"] = 30
            weights["dispatch_window_similarity"] = 25
            understood.append("Prioritize urgency and dispatch timing.")
            mark("marketplace", "same-day", "urgent")
        if "priority first" in prompt or "prioritize priority" in prompt or "highest priority" in prompt:
            proposal["wave_strategy"] = "urgency"
            weights["priority_alignment"] = max(weights.get("priority_alignment", 0), 30)
            understood.append("Increase priority alignment.")
            mark("priority first", "prioritize priority", "highest priority")
        if "nearby bins" in prompt or "zone" in prompt or "aisle" in prompt or "travel" in prompt:
            proposal["wave_strategy"] = "proximity"
            weights["zone_proximity"] = 30
            understood.append("Increase proximity preference for zones, aisles, and bins.")
            mark("nearby bins", "zone", "aisle", "travel")
        if "nearby locations" in prompt or "nearby zones" in prompt or "same aisle" in prompt or "same bin" in prompt:
            proposal["wave_strategy"] = "proximity"
            weights["zone_proximity"] = max(weights.get("zone_proximity", 0), 30)
            understood.append("Keep grouping concentrated in nearby warehouse locations.")
            mark("nearby locations", "nearby zones", "same aisle", "same bin")
        if "carrier" in prompt or "route" in prompt:
            weights["carrier_similarity"] = 20
            understood.append("Increase carrier and route alignment.")
            mark("carrier", "route")
        if "same carrier" in prompt or "same route" in prompt:
            weights["carrier_similarity"] = max(weights.get("carrier_similarity", 0), 22)
            understood.append("Favor grouping pickings with the same carrier or route.")
            mark("same carrier", "same route")
        if "shipping method" in prompt or "service level" in prompt:
            weights["shipping_method_similarity"] = 18
            understood.append("Consider shipping method similarity.")
            mark("shipping method", "service level")
        if "marketplace" in prompt or "b2b" in prompt or "b2c" in prompt or "order type" in prompt:
            weights["order_type_similarity"] = 18
            understood.append("Consider order type similarity.")
            mark("marketplace", "b2b", "b2c", "order type")
        if "single-line" in prompt or "fast-lane" in prompt or "small parcel" in prompt:
            proposal["wave_strategy"] = "fast_lane"
            proposal["max_wave_orders"] = 15
            proposal["max_wave_lines"] = 60
            understood.append("Use fast-lane behavior for smaller, simpler pickings.")
            mark("single-line", "fast-lane", "small parcel")
        if "single line" in prompt or "single-line orders first" in prompt or "single line orders first" in prompt:
            proposal["wave_strategy"] = "fast_lane"
            proposal["max_wave_orders"] = min(proposal.get("max_wave_orders", 15), 15)
            proposal["max_wave_lines"] = min(proposal.get("max_wave_lines", 60), 40)
            weights["complexity_fit"] = max(weights.get("complexity_fit", 0), 18)
            understood.append("Favor simpler single-line orders first.")
            mark("single line", "single-line orders first", "single line orders first")
        if "carton" in prompt or "packaging" in prompt or "pallet" in prompt:
            weights["packaging_similarity"] = 16
            understood.append("Consider packaging compatibility.")
            mark("carton", "packaging", "pallet")
        if "sla" in prompt or "premium" in prompt or "same-day" in prompt:
            weights["customer_sla_similarity"] = 18
            understood.append("Increase customer SLA alignment.")
            mark("sla", "premium", "same-day")
        if "optimize for sla" in prompt or "sla instead of travel" in prompt:
            proposal["wave_strategy"] = "urgency"
            weights["dispatch_window_similarity"] = max(weights.get("dispatch_window_similarity", 0), 30)
            weights["zone_proximity"] = min(weights.get("zone_proximity", 20), 12) if "zone_proximity" in weights else 12
            understood.append("Favor SLA protection over travel efficiency.")
            mark("optimize for sla", "sla instead of travel")
        if "optimize for travel" in prompt or "reduce travel" in prompt or "travel first" in prompt:
            proposal["wave_strategy"] = "proximity"
            weights["zone_proximity"] = max(weights.get("zone_proximity", 0), 32)
            understood.append("Favor travel efficiency and tighter zone concentration.")
            mark("optimize for travel", "reduce travel", "travel first")
        if "frozen" in prompt or "ambient" in prompt or "temperature" in prompt or "chilled" in prompt:
            if "temperature class must match" not in constraints:
                constraints.append("temperature class must match")
            understood.append("Require matching temperature class.")
            mark("frozen", "ambient", "temperature", "chilled")
        if "do not mix" in prompt and ("frozen" in prompt or "ambient" in prompt or "chilled" in prompt):
            if "temperature class must match" not in constraints:
                constraints.append("temperature class must match")
            understood.append("Prevent mixing incompatible temperature classes.")
            mark("do not mix")
        if "exclude blocked" in prompt or "do not include blocked" in prompt:
            constraints.append("blocked pickings excluded when policy requires it")
            understood.append("Exclude blocked pickings.")
            mark("exclude blocked", "do not include blocked")
        if "exclude partial" in prompt or "partial-ready exclusion" in prompt:
            constraints.append("pickings under minimum readiness are excluded")
            understood.append("Exclude partial-ready pickings.")
            mark("exclude partial", "partial-ready exclusion")
        if "exclude qc" in prompt or "qc hold" in prompt or "approval hold" in prompt:
            constraints.append("QC or approval hold pickings are excluded")
            understood.append("Exclude QC or approval-hold pickings.")
            mark("exclude qc", "qc hold", "approval hold")
        if "replenishment" in prompt and ("exclude" in prompt or "wait" in prompt):
            constraints.append("pickings pending replenishment are excluded")
            understood.append("Exclude replenishment-pending pickings.")
            mark("replenishment", "wait")

        max_orders = self._extract_first_integer(prompt_text, [r"max wave size is (\d+)", r"max orders? (?:is|to)? ?(\d+)", r"up to (\d+) orders"])
        if max_orders:
            proposal["max_wave_orders"] = max_orders
            understood.append("Set max wave orders to %s." % max_orders)
            mark("max wave size", "max order", "orders")
        max_lines = self._extract_first_integer(prompt_text, [r"max lines? (?:is|to)? ?(\d+)", r"under (\d+) lines", r"up to (\d+) lines"])
        if max_lines:
            proposal["max_wave_lines"] = max_lines
            understood.append("Set max wave lines to %s." % max_lines)
            mark("max lines", "lines")
        max_minutes = self._extract_first_integer(
            prompt_text,
            [r"under (\d+) minutes?", r"within (\d+) minutes?", r"can be picked by one person in under (\d+)"],
        )
        if max_minutes:
            proposal["max_picker_minutes"] = float(max_minutes)
            constraint_text = "exclude orders with estimated_pick_time > %s minutes" % max_minutes
            if constraint_text not in constraints:
                constraints.append(constraint_text)
            understood.append("Keep suggestions within about %s picking minutes." % max_minutes)
            mark("minutes", "under", "within", "one person")
        min_ready = self._extract_first_integer(prompt_text, [r"reserved(?: pct| %)? min(?:imum)? ?(\d+)", r"stock ready(?: pct| %)? min(?:imum)? ?(\d+)", r"readiness(?: pct| %)? ?(\d+)"])
        if min_ready:
            proposal["stock_reserved_pct_min"] = min_ready
            understood.append("Set minimum stock readiness to %s%%." % min_ready)
            mark("reserved", "stock ready", "readiness")
        if "one picker" in prompt or "single picker" in prompt or "one person" in prompt:
            proposal["max_picker_count"] = 1
            understood.append("Target one-picker execution.")
            mark("one picker", "single picker", "one person")

        unsupported = []
        for clause in self._split_prompt_clauses(prompt_text):
            if clause not in mapped_clauses and re.search(r"[A-Za-z]", clause):
                unsupported.append(clause)
        proposal["unsupported_clauses"] = unsupported
        return proposal

    def _enrich_prompt_feedback(self, proposal, interpreted):
        proposal = dict(proposal or {})
        proposal["understood_changes"] = list(
            dict.fromkeys((proposal.get("understood_changes") or []) + (interpreted.get("understood_changes") or []))
        )
        proposal["unsupported_clauses"] = list(
            dict.fromkeys((proposal.get("unsupported_clauses") or []) + (interpreted.get("unsupported_clauses") or []))
        )
        return proposal

    def _build_wave_policy_proposal_with_ai(self, prompt_text, policy_name):
        system_prompt = """
You convert a warehouse supervisor wave-planning request into strict JSON.
Return:
{
  "policy_name": "...",
  "wave_strategy": "urgency|proximity|hybrid|carrier|fast_lane",
  "max_wave_orders": number,
  "max_wave_lines": number,
  "eligibility": {"stock_reserved_pct_min": number},
  "grouping_weights": {
    "priority_alignment": number,
    "zone_proximity": number,
    "dispatch_window_similarity": number,
    "carrier_similarity": number,
    "shipping_method_similarity": number,
    "order_type_similarity": number,
    "sku_overlap": number,
    "complexity_fit": number,
    "packaging_similarity": number,
    "customer_sla_similarity": number
  },
  "constraints": ["..."]
}
JSON only.
""".strip()
        content = self._call_ai_provider(system_prompt, "Policy: %s\nPrompt:\n%s" % (policy_name, prompt_text), temperature=0.1)
        proposal = self._extract_json_object(content)
        if not isinstance(proposal, dict):
            proposal = {}
        proposal["policy_name"] = proposal.get("policy_name") or policy_name
        return proposal

    def _merge_proposal_with_manual_values(self, proposal):
        self.ensure_one()
        merged = dict(proposal or {})
        eligibility = dict(merged.get("eligibility") or {})
        grouping_weights = dict(merged.get("grouping_weights") or {})
        constraints = [str(item).strip() for item in (merged.get("constraints") or []) if str(item).strip()]

        eligibility["stock_reserved_pct_min"] = self.min_stock_ready_pct
        merged.update(
            {
                "policy_name": self.name,
                "wave_strategy": merged.get("wave_strategy") or self.strategy_type,
                "max_wave_orders": self.max_wave_orders,
                "max_wave_lines": self.max_wave_lines,
                "eligibility": eligibility,
                "grouping_weights": {
                    "priority_alignment": grouping_weights.get("priority_alignment", 25),
                    "zone_proximity": grouping_weights.get("zone_proximity", 25),
                    "dispatch_window_similarity": grouping_weights.get("dispatch_window_similarity", 20),
                    "carrier_similarity": grouping_weights.get("carrier_similarity", 10),
                    "shipping_method_similarity": grouping_weights.get("shipping_method_similarity", 0),
                    "order_type_similarity": grouping_weights.get("order_type_similarity", 0),
                    "sku_overlap": grouping_weights.get("sku_overlap", 10),
                    "complexity_fit": grouping_weights.get("complexity_fit", 10),
                    "packaging_similarity": grouping_weights.get("packaging_similarity", 0),
                    "customer_sla_similarity": grouping_weights.get("customer_sla_similarity", 0),
                },
                "constraints": constraints or self._default_constraints(),
            }
        )
        return merged

    def _build_prompt_application_note(self, proposal):
        self.ensure_one()
        lines = [
            "Prompt policy applied.",
            "Applied policy values: max orders %s, max lines %s, min readiness %s%%."
            % (self.max_wave_orders, self.max_wave_lines, self.min_stock_ready_pct),
        ]
        if proposal.get("wave_strategy"):
            lines.append(
                "Strategy set from prompt preview: %s."
                % self._strategy_display_label(proposal["wave_strategy"])
            )
        constraints = proposal.get("constraints") or []
        if constraints:
            lines.append("Constraints kept in policy JSON: %s." % ", ".join(constraints[:5]))
        unsupported = proposal.get("unsupported_clauses") or []
        if unsupported:
            lines.append("Manual review still needed for: %s." % ", ".join(unsupported[:5]))
        return "\n".join(lines)

    def _strategy_display_label(self, strategy_key):
        mapping = {
            "urgency": "Urgency-first wave",
            "proximity": "Zone-optimized wave",
            "hybrid": "Cutoff-protected urgent wave",
            "carrier": "Carrier-aligned wave",
            "fast_lane": "Fast-lane small-order batch",
        }
        return mapping.get(strategy_key, strategy_key)

    def _build_policy_audit_detail(self, vals, before=None):
        # Translate raw field changes into a readable audit sentence.
        self.ensure_one()
        before = before or {}
        labels = {
            "name": "Name",
            "sequence": "Sequence",
            "active": "Active",
            "company_id": "Company",
            "warehouse_id": "Warehouse",
            "policy_mode": "Policy Mode",
            "strategy_type": "Suggestion Type",
            "max_wave_orders": "Max Wave Orders",
            "max_wave_lines": "Max Wave Lines",
            "max_wave_weight": "Max Wave Weight",
            "max_wave_volume": "Max Wave Volume",
            "min_stock_ready_pct": "Minimum Stock Ready %",
            "allow_partial_ready": "Allow Partial Ready",
            "exclude_blocked": "Exclude Blocked",
            "group_by_carrier": "Group by Carrier",
            "group_by_route": "Group by Route",
            "group_by_temp_class": "Group by Temperature Class",
            "group_by_zone_preference": "Group by Zone Preference",
            "group_by_shipping_method": "Group by Shipping Method",
            "group_by_order_type": "Group by Order Type",
            "group_by_packaging": "Group by Packaging",
            "group_by_customer_sla": "Group by Customer SLA",
            "block_hazard_mismatch": "Block Hazard Mismatch",
            "enforce_dedicated_handling": "Dedicated Handling",
            "exclude_qc_hold": "Exclude QC Hold",
            "include_after_replenishment": "Include After Replenishment",
            "dispatch_window_tolerance_hours": "Dispatch Window Tolerance (hours)",
            "max_zone_count": "Max Zone Count",
            "max_picker_minutes": "Max Picker Minutes",
            "max_picker_count": "Max Picker Count",
            "priority_weight": "Priority Weight",
            "zone_proximity_weight": "Zone Proximity Weight",
            "dispatch_window_weight": "Dispatch Window Weight",
            "carrier_route_weight": "Carrier / Route Weight",
            "sku_affinity_weight": "SKU Affinity Weight",
            "complexity_weight": "Complexity Weight",
            "stock_readiness_weight": "Stock Readiness Weight",
            "avg_seconds_per_line": "Average Seconds / Line",
            "avg_zone_switch_penalty": "Zone Switch Penalty",
            "base_pick_overhead_minutes": "Base Pick Overhead (minutes)",
            "partial_stock_penalty_minutes": "Partial Stock Penalty (minutes)",
            "auto_generate_enabled": "Auto Generate",
            "auto_generate_type": "Auto Generate Type",
            "execution_output_mode": "Execution Output Mode",
            "auto_create_execution_on_approval": "Auto Create Execution on Approval",
            "prompt_text": "Prompt Text",
            "ai_json_config": "AI Policy JSON",
            "notes": "Notes",
            "approval_status": "Approval Status",
        }
        bool_fields = {
            "active",
            "allow_partial_ready",
            "exclude_blocked",
            "group_by_carrier",
            "group_by_route",
            "group_by_temp_class",
            "group_by_zone_preference",
            "group_by_shipping_method",
            "group_by_order_type",
            "group_by_packaging",
            "group_by_customer_sla",
            "block_hazard_mismatch",
            "enforce_dedicated_handling",
            "exclude_qc_hold",
            "include_after_replenishment",
            "auto_generate_enabled",
            "auto_create_execution_on_approval",
        }
        selection_fields = {"policy_mode", "strategy_type", "auto_generate_type", "execution_output_mode", "approval_status"}
        many2one_fields = {"company_id", "warehouse_id"}
        parts = []
        for field in labels:
            if field not in vals:
                continue
            label = labels[field]
            value = vals[field]
            previous = before.get(field)
            if field in many2one_fields:
                current_value = value or False
                if previous == current_value:
                    continue
            elif field in bool_fields:
                if previous is not None and bool(previous) == bool(value):
                    continue
            elif field in selection_fields:
                if previous == value:
                    continue
            elif previous == value:
                continue
            if field in bool_fields:
                parts.append("%s set to %s" % (label, _("enabled") if value else _("disabled")))
            elif field in selection_fields:
                selection = dict(self._fields[field].selection or [])
                if field == "strategy_type":
                    parts.append("%s set to %s" % (label, self._strategy_display_label(value)))
                else:
                    parts.append("%s set to %s" % (label, selection.get(value, value)))
            elif field in many2one_fields:
                model_name = self._fields[field].comodel_name
                display_name = self.env[model_name].browse(value).display_name if value else _("n/a")
                parts.append("%s set to %s" % (label, display_name))
            elif field == "prompt_text":
                parts.append("Prompt text updated")
            elif field == "ai_json_config":
                parts.append("AI policy JSON updated")
            elif field == "notes":
                parts.append("Notes updated")
            else:
                parts.append("%s set to %s" % (label, value))
        return "; ".join(parts)

    def action_open_suggestions(self):
        self.ensure_one()
        action = self.env["ir.actions.actions"]._for_xml_id("wms_ai_wave_batch.action_wms_wave_suggestion")
        action["domain"] = [("policy_id", "=", self.id)]
        return action

    def action_open_wave_suggestions(self):
        self.ensure_one()
        if self.policy_mode != "wave":
            raise UserError(_("This record belongs to Batch Policies. Open batch suggestions instead."))
        action = self.env["ir.actions.actions"]._for_xml_id("wms_ai_wave_batch.action_wms_wave_only_suggestion")
        action["domain"] = [("policy_id", "=", self.id), ("suggestion_type", "=", "wave")]
        return action

    def action_open_batch_suggestions(self):
        self.ensure_one()
        if self.policy_mode != "batch":
            raise UserError(_("This record belongs to Wave Policies. Open wave suggestions instead."))
        action = self.env["ir.actions.actions"]._for_xml_id("wms_ai_wave_batch.action_wms_batch_suggestion")
        action["domain"] = [("policy_id", "=", self.id), ("suggestion_type", "=", "batch")]
        return action

    def action_open_alternate_request_wizard(self):
        self.ensure_one()
        view = self.env.ref("wms_ai_wave_batch.view_wms_wave_policy_alternate_wizard")
        return {
            "type": "ir.actions.act_window",
            "name": _("Ask AI For Alternate Policy"),
            "res_model": "wms.wave.policy.alternate.wizard",
            "view_mode": "form",
            "view_id": view.id,
            "target": "new",
            "context": {
                "default_policy_id": self.id,
                "default_prompt": "",
                "default_current_rules_summary": self._build_policy_rule_summary(),
            },
        }

    def action_open_auto_generate_cron(self):
        self.ensure_one()
        action_xmlid = (
            "wms_ai_wave_batch.action_wms_ai_batch_auto_generate_cron"
            if self.policy_mode == "batch"
            else "wms_ai_wave_batch.action_wms_ai_wave_auto_generate_cron"
        )
        return self.env["ir.actions.actions"]._for_xml_id(action_xmlid)

    def action_run_simulation(self):
        self.ensure_one()
        alternate = self.copy(
            {
                "name": "%s (Simulation)" % self.name,
                "approval_status": "draft",
                "active": False,
                "max_wave_orders": max(self.max_wave_orders - 5, 5),
                "allow_partial_ready": False,
            }
        )
        try:
            bridge_client = self._get_fastapi_bridge_client()
            simulation = None
            if bridge_client.is_configured():
                try:
                    response = bridge_client.request_json(
                        "/api/wms/wave-suggestions/simulate",
                        {
                            "warehouse_id": self.warehouse_id.id,
                            "policy": self._serialize_policy_for_bridge(),
                            "suggestion_type": self.policy_mode,
                            "eligible_pickings": [
                                bridge_client._serialize_picking(self, picking) for picking in self._get_eligible_pickings()
                            ],
                            "alternate_policy": bridge_client._serialize_policy(alternate),
                        },
                    )
                    if response and response.get("summary"):
                        simulation = response["summary"]
                except Exception as error:
                    _logger.warning("WMS FastAPI bridge simulation failed for policy %s: %s", self.display_name, error)
            if not simulation:
                simulation = PolicySimulationEngine(self.env, self).compare(alternate)
            message = _(
                "Simulation complete. Base waves: %(base)s, Alternate waves: %(alt)s, "
                "Base avg minutes: %(base_min)s, Alternate avg minutes: %(alt_min)s"
            ) % {
                "base": simulation["base_wave_count"],
                "alt": simulation["alternate_wave_count"],
                "base_min": simulation["base_avg_minutes"],
                "alt_min": simulation["alternate_avg_minutes"],
            }
            self.write(
                {
                    "last_simulation_summary": message,
                    "last_simulation_json": json.dumps(simulation, indent=2),
                }
            )
            self.message_post(body=message)
            self._log_policy_action("simulated", detail=message)
        finally:
            alternate.unlink()
        return True

    def _serialize_policy_for_bridge(self):
        self.ensure_one()
        return {
            "warehouse_id": self.warehouse_id.id,
            "policy_name": self.name,
            "wave_strategy": self.strategy_type,
            "max_wave_orders": self.max_wave_orders,
            "max_wave_lines": self.max_wave_lines,
            "max_wave_weight": self.max_wave_weight,
            "max_wave_volume": self.max_wave_volume,
            "min_stock_ready_pct": self.min_stock_ready_pct,
            "allow_partial_ready": self.allow_partial_ready,
            "exclude_blocked": self.exclude_blocked,
            "group_by_carrier": self.group_by_carrier,
            "group_by_route": self.group_by_route,
            "group_by_temp_class": self.group_by_temp_class,
            "group_by_zone_preference": self.group_by_zone_preference,
            "group_by_shipping_method": self.group_by_shipping_method,
            "group_by_order_type": self.group_by_order_type,
            "group_by_packaging": self.group_by_packaging,
            "group_by_customer_sla": self.group_by_customer_sla,
            "block_hazard_mismatch": self.block_hazard_mismatch,
            "enforce_dedicated_handling": self.enforce_dedicated_handling,
            "exclude_qc_hold": self.exclude_qc_hold,
            "include_after_replenishment": self.include_after_replenishment,
            "dispatch_window_tolerance_hours": self.dispatch_window_tolerance_hours,
            "max_zone_count": self.max_zone_count,
            "max_picker_minutes": self.max_picker_minutes,
            "max_picker_count": self.max_picker_count,
            "priority_weight": self.priority_weight,
            "zone_proximity_weight": self.zone_proximity_weight,
            "dispatch_window_weight": self.dispatch_window_weight,
            "carrier_route_weight": self.carrier_route_weight,
            "sku_affinity_weight": self.sku_affinity_weight,
            "complexity_weight": self.complexity_weight,
            "stock_readiness_weight": self.stock_readiness_weight,
            "avg_seconds_per_line": self.avg_seconds_per_line,
            "avg_zone_switch_penalty": self.avg_zone_switch_penalty,
            "base_pick_overhead_minutes": self.base_pick_overhead_minutes,
            "partial_stock_penalty_minutes": self.partial_stock_penalty_minutes,
        }

    def _build_alternate_policy_values(self, prompt):
        self.ensure_one()
        prompt_text = (prompt or "").strip()
        fallback = {
            "intent_type": "generate_alternate",
            "values": {},
            "label": "Alternate",
            "understood_changes": [],
            "unsupported_clauses": [],
            "summary": "",
        }
        if not prompt_text or not self._is_ai_configured():
            return fallback

        context = {
            "prompt": prompt_text,
            "policy": {
                "name": self.name,
                "policy_mode": self.policy_mode,
                "strategy_type": self.strategy_type,
                "max_wave_orders": self.max_wave_orders,
                "max_wave_lines": self.max_wave_lines,
                "max_picker_minutes": self.max_picker_minutes,
                "max_picker_count": self.max_picker_count,
                "min_stock_ready_pct": self.min_stock_ready_pct,
                "allow_partial_ready": self.allow_partial_ready,
                "exclude_blocked": self.exclude_blocked,
                "exclude_qc_hold": self.exclude_qc_hold,
                "include_after_replenishment": self.include_after_replenishment,
                "dispatch_window_tolerance_hours": self.dispatch_window_tolerance_hours,
                "group_by_carrier": self.group_by_carrier,
                "group_by_route": self.group_by_route,
                "group_by_temp_class": self.group_by_temp_class,
                "group_by_shipping_method": self.group_by_shipping_method,
                "group_by_order_type": self.group_by_order_type,
                "group_by_packaging": self.group_by_packaging,
                "group_by_customer_sla": self.group_by_customer_sla,
            },
        }
        system_prompt = """
You are a warehouse planning copilot.
Interpret the user's request by intent, not keywords.
Return JSON only with these keys:
{
  "intent_type": "explain_impact" or "compare_options" or "generate_alternate",
  "label": "short title",
  "summary": "clear, concise response",
  "values": {
    "allow_partial_ready": true/false,
    "exclude_blocked": true/false,
    "exclude_qc_hold": true/false,
    "include_after_replenishment": true/false,
    "dispatch_window_tolerance_hours": number,
    "max_wave_orders": number,
    "max_wave_lines": number,
    "max_picker_minutes": number,
    "max_picker_count": number,
    "auto_generate_type": "wave" or "batch",
    "ai_json_config": object or null
  },
  "understood_changes": ["..."],
  "unsupported_clauses": ["..."]
}
Rules:
- If the user asks what happens, why, downside, impact, or risk, use intent_type=explain_impact.
- If the user asks to compare options or tradeoffs, use intent_type=compare_options.
- If the user asks to make the policy safer, faster, smaller, one-picker, or more SLA-focused, use intent_type=generate_alternate.
- If intent_type=compare_options, return a contrasting alternate policy in values so the comparison is measurable.
- Use only supported policy fields.
- Do not invent unsupported warehouse fields.
- Keep understood_changes short and practical.
""".strip()
        try:
            response = self._call_ai_provider(system_prompt, json.dumps(context, indent=2), temperature=0.2)
            parsed = self._extract_json_object(response)
            if not isinstance(parsed, dict):
                raise ValueError("Alternate policy interpreter returned a non-object JSON payload.")
            intent_type = (parsed.get("intent_type") or "generate_alternate").strip().lower()
            if intent_type not in ("explain_impact", "compare_options", "generate_alternate"):
                intent_type = "generate_alternate"
            values = parsed.get("values") or {}
            allowed = {
                "allow_partial_ready",
                "exclude_blocked",
                "exclude_qc_hold",
                "include_after_replenishment",
                "dispatch_window_tolerance_hours",
                "max_wave_orders",
                "max_wave_lines",
                "max_picker_minutes",
                "max_picker_count",
                "auto_generate_type",
                "ai_json_config",
            }
            values = {key: values[key] for key in allowed if key in values}
            if intent_type == "compare_options" and not values:
                contrast_prompt = (
                    "Generate a contrasting alternate policy for this comparison request.\n"
                    "Make it measurably different from the current policy and aligned with the user's comparison intent.\n"
                    "Return JSON only with a values object compatible with the policy schema."
                )
                contrast_response = self._call_ai_provider(
                    contrast_prompt,
                    json.dumps(context, indent=2),
                    temperature=0.2,
                )
                contrast_parsed = self._extract_json_object(contrast_response)
                if isinstance(contrast_parsed, dict):
                    contrast_values = contrast_parsed.get("values") or contrast_parsed.get("policy_values") or {}
                    if isinstance(contrast_values, dict):
                        values = {key: contrast_values[key] for key in allowed if key in contrast_values}
            if intent_type == "compare_options" and not values:
                values = self._build_compare_options_fallback_values()
            if "ai_json_config" in values and not isinstance(values["ai_json_config"], str):
                values["ai_json_config"] = json.dumps(values["ai_json_config"], indent=2)
            return {
                "intent_type": intent_type,
                "values": values,
                "label": (parsed.get("label") or "Alternate").strip() or "Alternate",
                "understood_changes": parsed.get("understood_changes") or [],
                "unsupported_clauses": parsed.get("unsupported_clauses") or [],
                "summary": (parsed.get("summary") or "").strip(),
            }
        except Exception as error:
            _logger.warning("Alternate policy interpretation fallback used for policy %s: %s", self.display_name, error)
            return fallback

    def _build_compare_options_fallback_values(self):
        self.ensure_one()
        proposal = self._default_policy_json()
        weights = dict(proposal.get("grouping_weights") or {})
        weights.update(
            {
                "customer_sla_similarity": max(45, weights.get("customer_sla_similarity", 0)),
                "dispatch_window_similarity": max(35, weights.get("dispatch_window_similarity", 20)),
                "zone_proximity": min(weights.get("zone_proximity", 25), 5),
                "carrier_similarity": min(weights.get("carrier_similarity", 10), 5),
                "sku_overlap": min(weights.get("sku_overlap", 10), 5),
                "complexity_fit": min(weights.get("complexity_fit", 10), 5),
            }
        )
        return {
            "group_by_customer_sla": True,
            "dispatch_window_tolerance_hours": min(self.dispatch_window_tolerance_hours, 1.0),
            "max_wave_orders": max(3, min(self.max_wave_orders - 2, max(3, self.max_wave_orders // 2))),
            "max_wave_lines": max(10, min(self.max_wave_lines - 20, max(10, self.max_wave_lines // 2))),
            "max_picker_minutes": max(15.0, min(self.max_picker_minutes, 25.0)),
            "ai_json_config": json.dumps(
                {
                    "policy_name": self.name,
                    "wave_strategy": "urgency",
                    "grouping_weights": weights,
                    "constraints": self._default_constraints(),
                },
                indent=2,
            ),
        }

    def _build_interpreted_changes_html(self, understood_changes):
        if not understood_changes:
            return "<div style='font-family:Segoe UI, sans-serif;color:#64748b;'>No clear supported changes were detected.</div>"
        items = "".join(
            "<li style='margin:0 0 6px 0;'>%s</li>" % escape(item)
            for item in understood_changes
        )
        return (
            "<div style='font-family:Segoe UI, sans-serif;color:#111827;'>"
            "<ul style='margin:0 0 0 18px;padding:0;'>%s</ul>"
            "</div>"
        ) % items

    def _build_unsupported_feedback_html(self, unsupported_clauses):
        if not unsupported_clauses:
            return (
                "<div style='font-family:Segoe UI, sans-serif;color:#166534;'>"
                "Everything in this request was mapped to supported policy changes."
                "</div>"
            )
        items = "".join(
            "<li style='margin:0 0 6px 0;'>%s</li>" % escape(item)
            for item in unsupported_clauses
        )
        return (
            "<div style='font-family:Segoe UI, sans-serif;color:#92400e;'>"
            "<div style='margin-bottom:6px;'>These parts were not mapped automatically and may need manual policy changes:</div>"
            "<ul style='margin:0 0 0 18px;padding:0;'>%s</ul>"
            "</div>"
        ) % items

    def _html_table(self, rows, title):
        table_rows = "".join(
            "<tr>"
            "<td style='padding:8px 10px;border-bottom:1px solid #e5e7eb;color:#475569;font-weight:600;width:62%%;'>%s</td>"
            "<td style='padding:8px 10px;border-bottom:1px solid #e5e7eb;color:#111827;text-align:right;white-space:nowrap;'>%s</td>"
            "</tr>" % (escape(label), escape(value))
            for label, value in rows
        )
        return (
            "<div style='font-family:Segoe UI, sans-serif;'>"
            "<table style='width:100%%;border-collapse:collapse;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;'>%s</table>"
            "</div>"
        ) % table_rows

    def _html_section(self, title, body):
        return (
            "<div style='margin-bottom:14px;'>"
            "<div style='font-size:12px;font-weight:700;letter-spacing:0.02em;color:#334155;margin-bottom:6px;text-transform:uppercase;'>%s</div>"
            "%s"
            "</div>"
        ) % (escape(title), body)

    def _build_policy_rule_summary(self, title=None, override_values=None, override_policy=None):
        # Summarize the current policy in the same language the AI prompts use.
        self.ensure_one()
        policy = override_policy or self
        values = override_values or {}
        yes_no = lambda field_name: _("Yes") if values.get(field_name, getattr(policy, field_name)) else _("No")
        blocks = []
        if title:
            blocks.append(
                "<div style='font-size:14px;font-weight:700;color:#111827;margin-bottom:10px;'>%s</div>" % escape(title)
            )
        blocks.append(
            self._html_section(
                "Limits",
                self._html_table(
                    [
                        ("Max orders per wave", str(values.get("max_wave_orders", policy.max_wave_orders))),
                        ("Max lines per wave", str(values.get("max_wave_lines", policy.max_wave_lines))),
                        ("Max picker minutes", str(values.get("max_picker_minutes", policy.max_picker_minutes))),
                        ("Max picker count", str(values.get("max_picker_count", policy.max_picker_count))),
                        ("Dispatch tolerance", "%sh" % values.get("dispatch_window_tolerance_hours", policy.dispatch_window_tolerance_hours)),
                    ],
                    "Limits",
                ),
            )
        )
        blocks.append(
            self._html_section(
                "Hard Rules",
                self._html_table(
                    [
                        ("Allow partial ready", yes_no("allow_partial_ready")),
                        ("Exclude blocked", yes_no("exclude_blocked")),
                        ("Exclude QC hold", yes_no("exclude_qc_hold")),
                        ("Include after replenishment", yes_no("include_after_replenishment")),
                        ("Block hazard mismatch", yes_no("block_hazard_mismatch")),
                        ("Enforce dedicated handling", yes_no("enforce_dedicated_handling")),
                    ],
                    "Hard Rules",
                ),
            )
        )
        blocks.append(
            self._html_section(
                "Grouping Preferences",
                self._html_table(
                    [
                        ("Temperature class", yes_no("group_by_temp_class")),
                        ("Carrier", yes_no("group_by_carrier")),
                        ("Route", yes_no("group_by_route")),
                        ("Shipping method", yes_no("group_by_shipping_method")),
                        ("Order type", yes_no("group_by_order_type")),
                        ("Packaging", yes_no("group_by_packaging")),
                        ("Customer SLA", yes_no("group_by_customer_sla")),
                    ],
                    "Grouping Preferences",
                ),
            )
        )
        return "".join(blocks)

    def _build_changed_rule_summary(self, alternate_values):
        # Show only the fields that would differ under an alternate policy.
        self.ensure_one()
        if not alternate_values:
            return _("No policy changes were suggested.")

        labels = {
            "allow_partial_ready": "Allow partial ready",
            "exclude_blocked": "Exclude blocked",
            "exclude_qc_hold": "Exclude QC hold",
            "include_after_replenishment": "Include after replenishment",
            "dispatch_window_tolerance_hours": "Dispatch tolerance",
            "max_wave_orders": "Max orders per wave",
            "max_wave_lines": "Max lines per wave",
            "max_picker_minutes": "Max picker minutes",
            "max_picker_count": "Max picker count",
            "auto_generate_type": "Suggestion type",
            "ai_json_config": "Optimization weights",
        }
        changed = []
        for key, value in alternate_values.items():
            if key == "ai_json_config":
                changed.append("- Optimization weights: shift toward SLA over travel")
                continue
            current_value = getattr(self, key, None)
            if current_value == value:
                continue
            if isinstance(value, bool):
                value = _("Yes") if value else _("No")
                current_value = _("Yes") if current_value else _("No")
            elif key == "dispatch_window_tolerance_hours":
                value = "%sh" % value
                current_value = "%sh" % current_value
            changed.append("- %s: %s -> %s" % (labels.get(key, key.replace("_", " ").title()), current_value, value))
        if not changed:
            return _("No policy changes were suggested.")
        return "\n".join(changed)

    def _build_alternate_effect_summary(self, prompt, label, alternate_values, base_suggestions, alternate_suggestions, impacted_count=0):
        # Compare the current and alternate plans in plain language.
        self.ensure_one()
        base_wave_count = len(base_suggestions)
        alt_wave_count = len(alternate_suggestions)
        base_avg_minutes = self._average_metric(base_suggestions, "estimated_pick_minutes")
        alt_avg_minutes = self._average_metric(alternate_suggestions, "estimated_pick_minutes")
        base_avg_travel = self._average_metric(base_suggestions, "travel_efficiency_score")
        alt_avg_travel = self._average_metric(alternate_suggestions, "travel_efficiency_score")
        if alt_wave_count > base_wave_count:
            wave_effect = "creates more, smaller waves"
        elif alt_wave_count < base_wave_count:
            wave_effect = "creates fewer, larger waves"
        else:
            wave_effect = "keeps the same number of waves"
        if alt_avg_minutes < base_avg_minutes:
            minutes_effect = "reduces average work per wave"
        elif alt_avg_minutes > base_avg_minutes:
            minutes_effect = "increases average work per wave"
        else:
            minutes_effect = "keeps average work per wave about the same"
        if alt_avg_travel > base_avg_travel:
            travel_effect = "improves travel efficiency"
        elif alt_avg_travel < base_avg_travel:
            travel_effect = "reduces travel efficiency"
        else:
            travel_effect = "keeps travel efficiency about the same"
        if (
            alt_wave_count == base_wave_count
            and alt_avg_minutes == base_avg_minutes
            and alt_avg_travel == base_avg_travel
        ):
            reason_note = (
                "Why no change: the alternate policy still hits the same hard constraints and score bands, "
                "so the same pickings group together."
            )
        else:
            reason_note = (
                "Why it changed: the alternate policy shifted one or more thresholds enough to reshape clustering."
            )
        if (
            alt_wave_count == base_wave_count
            and alt_avg_minutes == base_avg_minutes
            and alt_avg_travel == base_avg_travel
        ):
            headline = "No major change for the current picking set."
        else:
            headline = "This alternate would change the wave plan."
        bullet_items = [
            headline,
            reason_note,
            "It %s." % wave_effect,
            "It %s." % minutes_effect,
            "It %s." % travel_effect,
            "%s picking(s) would be affected." % impacted_count,
        ]
        bullet_html = "".join(
            "<li style='margin:0 0 6px 0;'>%s</li>" % escape(item)
            for item in bullet_items
        )
        comparison_rows = self._html_table(
            [
                ("Current wave count", str(base_wave_count)),
                ("Alternate wave count", str(alt_wave_count)),
                ("Current avg minutes", "%.2f" % base_avg_minutes),
                ("Alternate avg minutes", "%.2f" % alt_avg_minutes),
                ("Current travel score", "%.2f" % base_avg_travel),
                ("Alternate travel score", "%.2f" % alt_avg_travel),
            ],
            "Comparison",
        )
        change_items = self._build_changed_rule_summary(alternate_values).split("\n")
        change_html = "".join(
            "<li style='margin:0 0 6px 0;'>%s</li>" % escape(item.lstrip("- ").strip())
            for item in change_items
            if item.strip()
        )
        return (
            "<div style='font-family:Segoe UI, sans-serif;color:#111827;'>"
            "<div style='font-size:15px;font-weight:700;margin-bottom:8px;'>Request: %s</div>"
            "<div style='font-size:12px;font-weight:700;letter-spacing:0.02em;color:#334155;margin-bottom:6px;text-transform:uppercase;'>What this means</div>"
            "<ul style='margin:0 0 14px 18px;padding:0;'>%s</ul>"
            "<div style='font-size:12px;font-weight:700;letter-spacing:0.02em;color:#334155;margin-bottom:6px;text-transform:uppercase;'>Main changes</div>"
            "<ul style='margin:0 0 14px 18px;padding:0;'>%s</ul>"
            "%s"
            "</div>"
        ) % (escape(prompt), bullet_html, change_html, comparison_rows)

    def _format_numbered_answer_html(self, prompt, body, heading="Answer"):
        self.ensure_one()
        prompt_text = (prompt or "").strip()
        raw_text = (body or "").strip()
        if not raw_text:
            return ""
        lines = []
        for chunk in re.split(r"[\r\n]+", raw_text):
            chunk = chunk.strip()
            if not chunk:
                continue
            cleaned = re.sub(r"^\s*(?:[-*]|\d+[.)])\s*", "", chunk).strip()
            if cleaned:
                lines.append(cleaned)
        if len(lines) <= 1:
            text = raw_text.replace("**", "").strip()
            sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
            lines = sentences or [text]
        numbered = "".join(
            "<li style='margin:0 0 8px 0;line-height:1.45;'>%s</li>" % escape(item)
            for item in lines
        )
        parts = [
            "<div style='font-family:Segoe UI, sans-serif;color:#111827;width:100%;'>",
        ]
        if prompt_text:
            parts.append(
                "<div style='font-size:14px;font-weight:700;margin-bottom:10px;'>%s</div>"
                % escape(prompt_text)
            )
        parts.append(
            "<div style='font-size:12px;font-weight:700;letter-spacing:0.02em;color:#334155;margin-bottom:6px;text-transform:uppercase;'>%s</div>"
            % escape(heading)
        )
        parts.append(
            "<ol style='margin:0 0 0 20px;padding:0;'>%s</ol>" % numbered
        )
        parts.append("</div>")
        return "".join(parts)

    def _build_alternate_intent_summary(self, prompt, intent_type, label, alternate_values, base_suggestions, alternate_suggestions, impacted_count=0):
        # Use the simulated deltas to explain the operational impact of the
        # requested policy change.
        self.ensure_one()
        prompt_text = (prompt or "").strip()
        current_wave_count = len(base_suggestions)
        alternate_wave_count = len(alternate_suggestions)
        current_avg_minutes = self._average_metric(base_suggestions, "estimated_pick_minutes")
        alternate_avg_minutes = self._average_metric(alternate_suggestions, "estimated_pick_minutes")
        current_travel = self._average_metric(base_suggestions, "travel_efficiency_score")
        alternate_travel = self._average_metric(alternate_suggestions, "travel_efficiency_score")
        change_summary = self._build_changed_rule_summary(alternate_values)
        heading = "Comparison" if intent_type == "compare_options" else "Answer"
        context = {
            "prompt": prompt_text,
            "intent_type": intent_type,
            "label": label or "Alternate",
            "policy_name": self.name,
            "current_rules": self._build_policy_rule_summary(),
            "changed_rules": change_summary,
            "current_suggestions": self._build_suggestion_preview_html(base_suggestions, title_prefix="Current Wave"),
            "alternate_suggestions": self._build_suggestion_preview_html(alternate_suggestions, title_prefix="Alternate Wave"),
            "current_wave_count": current_wave_count,
            "alternate_wave_count": alternate_wave_count,
            "wave_count_delta": alternate_wave_count - current_wave_count,
            "current_avg_minutes": current_avg_minutes,
            "alternate_avg_minutes": alternate_avg_minutes,
            "avg_minutes_delta": alternate_avg_minutes - current_avg_minutes,
            "current_travel_score": current_travel,
            "alternate_travel_score": alternate_travel,
            "travel_score_delta": alternate_travel - current_travel,
            "impacted_count": impacted_count,
        }
        if self._is_ai_configured():
            try:
                system_prompt = """
You are a warehouse planning copilot.
Use only the provided simulation data.
Explain the operational impact of the user's request in plain language.
This is not a generic template and it must not sound repetitive.
Focus on SLA, lateness risk, workload, efficiency, what changes for the warehouse, and why the result differs.
Mention the exact wave counts, average minutes, travel score, and impacted pickings when they are available.
If the request is a comparison, emphasize the tradeoff between the current and alternate policy.
Return 3 to 5 short numbered points.
""".strip()
                summary = self._call_ai_provider(system_prompt, json.dumps(context, indent=2), temperature=0.35)
                if summary:
                    return self._format_numbered_answer_html(prompt_text, summary, heading=heading)
            except Exception as error:
                _logger.warning("Alternate intent summary AI fallback used for policy %s: %s", self.display_name, error)

        deltas = []
        if intent_type == "compare_options":
            deltas.append("This comparison keeps the same pickings under two policy variants.")
        else:
            deltas.append("This alternate is evaluated against the current wave plan.")
        deltas.append(
            "Current waves: %s, alternate waves: %s, change %+d."
            % (current_wave_count, alternate_wave_count, alternate_wave_count - current_wave_count)
        )
        deltas.append(
            "Average minutes: %.2f vs %.2f, change %+0.2f."
            % (current_avg_minutes, alternate_avg_minutes, alternate_avg_minutes - current_avg_minutes)
        )
        deltas.append(
            "Travel score: %.2f vs %.2f, change %+0.2f."
            % (current_travel, alternate_travel, alternate_travel - current_travel)
        )
        if impacted_count:
            deltas.append("%s picking(s) would be affected." % impacted_count)
        else:
            deltas.append("No pickings move under the current data set.")
        if current_wave_count == alternate_wave_count and current_avg_minutes == alternate_avg_minutes and current_travel == alternate_travel:
            deltas.append("The two plans look similar because the current data does not cross enough thresholds to separate them.")
        else:
            deltas.append("The difference comes from the alternate policy shifting thresholds that affect clustering and execution load.")
        return self._format_numbered_answer_html(prompt_text, " ".join(deltas), heading=heading)

    def _build_alternate_picking_impacts(self, base_suggestions, alternate_suggestions, pickings, alternate_policy):
        # Identify which pickings move, drop out, or enter under the alternate
        # policy.
        self.ensure_one()
        base_map = self._map_picking_to_group(base_suggestions)
        alternate_map = self._map_picking_to_group(alternate_suggestions)
        alternate_payloads = {
            payload["id"]: payload
            for payload in (picking._get_wave_candidate_payload(alternate_policy) for picking in pickings)
        }
        impacted = []
        for picking in pickings:
            base_group = base_map.get(picking.id)
            alt_group = alternate_map.get(picking.id)
            change_type = None
            reason = None
            payload = alternate_payloads.get(picking.id, {})
            if base_group and not alt_group:
                change_type = "excluded"
                reason = self._build_exclusion_reason(payload, alternate_policy)
            elif not base_group and alt_group:
                change_type = "included"
                reason = _("This picking becomes eligible under the alternate policy.")
            elif base_group and alt_group and base_group != alt_group:
                change_type = "moved"
                reason = _("This picking would move to a different suggested wave under the alternate rules.")
            if change_type:
                impacted.append(
                    {
                        "picking_id": picking.id,
                        "change_type": change_type,
                        "base_group": base_group or "-",
                        "alternate_group": alt_group or "-",
                        "reason": reason or "",
                    }
                )
        return impacted

    def _build_suggestion_preview_html(self, suggestions, title_prefix="Wave"):
        # Render a compact preview card for the simulated suggestions.
        self.ensure_one()
        if not suggestions:
            return (
                "<div style='font-family:Segoe UI, sans-serif;color:#64748b;'>"
                "No suggestions were produced for this policy."
                "</div>"
            )
        blocks = []
        for index, suggestion in enumerate(suggestions, start=1):
            metrics = suggestion.get("metrics") or {}
            pickings = suggestion.get("pickings") or []
            picking_names = ", ".join(payload.get("name", "-") for payload in pickings[:6])
            if len(pickings) > 6:
                picking_names += ", ..."
            rows = [
                ("Pickings", str(metrics.get("total_pickings", len(pickings)))),
                ("Estimated lines", str(metrics.get("total_lines", 0))),
                ("Estimated minutes", "%.2f" % metrics.get("estimated_pick_minutes", 0.0)),
                ("Ready %", "%.2f" % metrics.get("avg_stock_ready_pct", 0.0)),
                ("Zones", metrics.get("zone_summary") or "-"),
                ("SLA risk", str(metrics.get("sla_risk_level", "-")).title()),
                ("Included orders", picking_names or "-"),
            ]
            blocks.append(
                "<div style='margin-bottom:16px;'>"
                "<div style='font-size:13px;font-weight:700;color:#111827;margin-bottom:6px;'>%s %02d</div>"
                "%s"
                "</div>"
                % (escape(title_prefix), index, self._html_table(rows, "%s %02d" % (title_prefix, index)))
            )
        return "<div style='font-family:Segoe UI, sans-serif;'>%s</div>" % "".join(blocks)

    def _suggestions_are_equivalent(self, base_suggestions, alternate_suggestions):
        # Detect whether the alternate policy actually changes the wave layout.
        self.ensure_one()

        def signature(items):
            rows = []
            for suggestion in items or []:
                pick_ids = tuple(sorted(payload.get("id") for payload in (suggestion.get("pickings") or [])))
                metrics = suggestion.get("metrics") or {}
                rows.append(
                    (
                        pick_ids,
                        round(metrics.get("estimated_pick_minutes", 0.0), 2),
                        round(metrics.get("avg_stock_ready_pct", 0.0), 2),
                        metrics.get("sla_risk_level"),
                        metrics.get("zone_summary"),
                    )
                )
            return sorted(rows)

        return signature(base_suggestions) == signature(alternate_suggestions)

    def _build_no_alternate_change_html(self, prompt, label):
        # Friendly fallback when the alternate request does not change anything.
        self.ensure_one()
        return (
            "<div style='font-family:Segoe UI, sans-serif;color:#92400e;'>"
            "<div style='font-size:13px;font-weight:700;margin-bottom:8px;'>No alternate grouping change</div>"
            "<div style='margin-bottom:8px;'>The request <strong>%s</strong> was understood as <strong>%s</strong>, "
            "but with the current eligible pickings the grouping result stays the same.</div>"
            "<div>Try using more varied pickings or a stronger request such as smaller limits, tighter readiness, "
            "or stricter carrier / temperature grouping.</div>"
            "</div>"
        ) % (escape(prompt), escape(label))

    def _map_picking_to_group(self, suggestions):
        # Create a quick lookup of which wave label each picking landed in.
        mapping = {}
        for index, suggestion in enumerate(suggestions, start=1):
            label = "Wave %02d" % index
            for payload in suggestion.get("pickings", []):
                mapping[payload["id"]] = label
        return mapping

    def _build_exclusion_reason(self, payload, alternate_policy):
        # Explain the strongest matching exclusion reason first.
        if not payload:
            return _("This picking is not eligible under the alternate policy.")
        if alternate_policy.exclude_qc_hold and payload.get("qc_hold"):
            return _("Excluded because the picking is on QC / approval hold.")
        if payload.get("replenishment_readiness_state") == "blocked":
            return _("Excluded because the picking is blocked by replenishment readiness.")
        if payload.get("replenishment_readiness_state") == "risk":
            return _("Excluded because the picking is at risk due to fragmented or incomplete replenishment stock.")
        if payload.get("replenishment_pending") and not alternate_policy.include_after_replenishment:
            return _("Excluded because stock replenishment is still pending.")
        if alternate_policy.exclude_blocked and payload.get("blocked"):
            return _("Excluded because the picking is blocked by readiness rules.")
        if payload.get("readiness_pct", 0.0) < alternate_policy.min_stock_ready_pct and not alternate_policy.allow_partial_ready:
            return _("Excluded because readiness is below the allowed threshold.")
        return _("Excluded by the alternate grouping and eligibility rules.")

    def _average_metric(self, suggestions, key):
        # Tiny helper for the summary builders.
        if not suggestions:
            return 0.0
        return round(sum(item["metrics"].get(key, 0.0) for item in suggestions) / len(suggestions), 2)

    def _log_policy_action(self, action_type, detail=None):
        # Centralized audit helper for policy lifecycle events.
        self.ensure_one()
        self.env["wms.wave.audit.log"].create_audit_entry(
            {
                "policy_id": self.id,
                "action_type": action_type,
                "detail": detail or "",
                "reference_name": self.name,
            }
        )

    def _mark_recompute_needed(self, reason):
        # Append the reason and keep the recompute flag sticky until cleared.
        for record in self:
            existing = record.recompute_reason_summary or ""
            reasons = [line.lstrip("- ").strip() for line in existing.split("\n") if line.strip()]
            is_new_reason = reason not in reasons
            if is_new_reason:
                reasons.append(reason)
            record.write(
                {
                    "recompute_needed": True,
                    "recompute_reason_summary": "\n".join("- %s" % item for item in reasons),
                }
            )
            if is_new_reason:
                detail = _("Recompute required because: %s") % reason
                if len(reasons) > 1:
                    detail += " " + _("Current pending reasons: %s") % ", ".join(reasons)
                record._log_policy_action("modified", detail=detail)

    def _clear_recompute_flag(self):
        # Reset the recompute marker after the policy has been refreshed.
        self.write({"recompute_needed": False, "recompute_reason_summary": False})

    @api.model
    def _cron_auto_generate_suggestions_for_type(self, suggestion_type):
        # Shared scheduled job for both wave and batch generation.
        policies = self.search(
            [
                ("auto_generate_enabled", "=", True),
                ("approval_status", "=", "approved"),
                ("active", "=", True),
                ("auto_generate_type", "=", suggestion_type),
            ]
        )
        for policy in policies:
            try:
                policy.generate_suggestions(suggestion_type=suggestion_type)
            except Exception:
                _logger.exception("Automatic %s generation failed for policy %s", suggestion_type, policy.display_name)

    @api.model
    def cron_auto_generate_suggestions(self):
        # Cron entry point for wave suggestions.
        self._cron_auto_generate_suggestions_for_type("wave")

    @api.model
    def cron_auto_generate_batch_suggestions(self):
        # Cron entry point for batch suggestions.
        self._cron_auto_generate_suggestions_for_type("batch")
