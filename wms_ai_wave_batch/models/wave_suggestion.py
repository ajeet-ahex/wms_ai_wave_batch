import json
import logging
import math

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services.wave_explainer import WaveExplanationBuilder
from ..services.wave_engine import PolicySimulationEngine
from ..services.wms_fastapi_bridge import WmsFastAPIBridgeClient

_logger = logging.getLogger(__name__)


class WmsWaveSuggestion(models.Model):
    # Suggestion records are the main output of the clustering engine. They
    # store the metrics, explanation text, and downstream execution links.
    _name = "wms.wave.suggestion"
    _description = "WMS Wave Suggestion"
    _inherit = ["mail.thread", "mail.activity.mixin", "wms.ai.copilot.mixin"]
    _order = "create_date desc, id desc"

    name = fields.Char(required=True, default=lambda self: _("New"))
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company, index=True)
    warehouse_id = fields.Many2one("stock.warehouse", required=True, index=True)
    policy_id = fields.Many2one("wms.wave.policy", required=True, ondelete="restrict", index=True)
    suggestion_type = fields.Selection([("wave", "Wave"), ("batch", "Batch")], required=True, default="wave")
    execution_output_mode = fields.Selection(related="policy_id.execution_output_mode", readonly=True)
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("recommended", "Recommended"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("created", "Created"),
        ],
        default="draft",
        tracking=True,
    )
    total_pickings = fields.Integer(readonly=True)
    total_lines = fields.Integer(readonly=True)
    avg_priority_score = fields.Float(readonly=True)
    avg_stock_ready_pct = fields.Float(readonly=True)
    estimated_pick_minutes = fields.Float(readonly=True)
    baseline_single_pick_minutes = fields.Float(readonly=True)
    efficiency_benefit_pct = fields.Float(readonly=True)
    estimated_travel_score = fields.Float(string="Travel Efficiency Score", readonly=True)
    recommended_picker_count = fields.Integer(readonly=True)
    sla_risk_level = fields.Selection([("low", "Low"), ("medium", "Medium"), ("high", "High")], readonly=True)
    ai_summary = fields.Text(readonly=True)
    efficiency_benefit_summary = fields.Text(readonly=True)
    risk_summary = fields.Text(readonly=True)
    zone_summary = fields.Char(readonly=True)
    policy_snapshot_json = fields.Text(readonly=True)
    simulation_summary = fields.Text(readonly=True)
    alternate_request = fields.Char(
        string="Alternate Request",
        help="Example: Show me a safer wave, faster wave, smaller batch for one picker, or SLA instead of travel.",
    )
    constraint_summary = fields.Text(compute="_compute_constraint_summary", readonly=True)
    approved_by = fields.Many2one("res.users", readonly=True)
    approval_time = fields.Datetime(readonly=True)
    created_batch_id = fields.Many2one("stock.picking.batch", readonly=True)
    created_wave_id = fields.Many2one("wms.wave.execution", readonly=True)
    created_task_set_id = fields.Many2one("wms.wave.task.set", readonly=True)
    recompute_needed = fields.Boolean(related="policy_id.recompute_needed", readonly=True)
    recompute_reason_summary = fields.Text(related="policy_id.recompute_reason_summary", readonly=True)
    mode_behavior_summary = fields.Text(compute="_compute_mode_behavior_summary", readonly=True)
    can_split = fields.Boolean(compute="_compute_can_split", readonly=True)
    line_ids = fields.One2many("wms.wave.suggestion.line", "suggestion_id", string="Pickings")
    audit_log_ids = fields.One2many("wms.wave.audit.log", "suggestion_id", string="Audit Logs")

    @api.depends("policy_snapshot_json", "policy_id")
    def _compute_constraint_summary(self):
        # Show the active hard constraints as a bullet list for quick review.
        for record in self:
            constraints = []
            if record.policy_snapshot_json:
                try:
                    snapshot = json.loads(record.policy_snapshot_json)
                    constraints = snapshot.get("constraints") or []
                except json.JSONDecodeError:
                    constraints = []
            if not constraints and record.policy_id:
                constraints = record.policy_id._default_constraints()
            record.constraint_summary = "\n".join("- %s" % item for item in constraints)

    @api.depends(
        "suggestion_type",
        "policy_id.max_wave_orders",
        "policy_id.max_wave_lines",
        "policy_id.max_zone_count",
        "policy_id.max_picker_count",
        "policy_id.dispatch_window_tolerance_hours",
        "recommended_picker_count",
        "total_pickings",
        "total_lines",
        "zone_summary",
    )
    def _compute_mode_behavior_summary(self):
        # Explain how the same policy behaves differently in wave versus batch
        # mode so the UI can surface that distinction directly.
        for record in self:
            if record.suggestion_type == "batch":
                batch_max_orders = min(record.policy_id.max_wave_orders, 3) if record.policy_id.max_wave_orders else 3
                batch_max_lines = min(record.policy_id.max_wave_lines, 30) if record.policy_id.max_wave_lines else 30
                batch_max_zones = min(record.policy_id.max_zone_count, 2) if record.policy_id.max_zone_count else 2
                batch_max_pickers = min(record.policy_id.max_picker_count, 1) if record.policy_id.max_picker_count else 1
                lines = [
                    "This is a batch suggestion, so it is meant to be a smaller execution group for a picker.",
                    "Batch mode uses tighter defaults than wave mode, even under the same policy.",
                    "Effective batch limits for this policy: %s orders, %s lines, %s zones, %s picker(s)." % (
                        batch_max_orders,
                        batch_max_lines,
                        batch_max_zones,
                        batch_max_pickers,
                    ),
                    "This batch currently contains %s picking(s), %s estimated line(s), and recommends %s picker(s)." % (
                        record.total_pickings,
                        record.total_lines,
                        record.recommended_picker_count,
                    ),
                ]
            else:
                lines = [
                    "This is a wave suggestion, so it is meant for broader release planning in a time bucket.",
                    "Wave mode uses the full policy limits and gives more importance to release timing and SLA grouping.",
                    "Wave limits for this policy: %s orders, %s lines, %s zones, %s picker(s)." % (
                        record.policy_id.max_wave_orders or "unlimited",
                        record.policy_id.max_wave_lines or "unlimited",
                        record.policy_id.max_zone_count or "unlimited",
                        record.policy_id.max_picker_count or "unlimited",
                    ),
                    "This wave currently contains %s picking(s), %s estimated line(s), and recommends %s picker(s)." % (
                        record.total_pickings,
                        record.total_lines,
                        record.recommended_picker_count,
                    ),
                ]
            record.mode_behavior_summary = "\n".join("- %s" % line for line in lines)

    @api.depends("state", "line_ids.selected")
    def _compute_can_split(self):
        # Splitting only makes sense when at least two selected pickings remain
        # and the suggestion is still editable.
        for record in self:
            selected_count = len(record.line_ids.filtered("selected"))
            record.can_split = record.state not in ("rejected", "created") and selected_count >= 2

    def write(self, vals):
        # Track user-facing header changes so suggestion edits are auditable.
        audit_fields = {"name", "company_id", "warehouse_id", "policy_id", "suggestion_type", "alternate_request"}
        tracked = bool(audit_fields & set(vals))
        before_records = {}
        if tracked and not self.env.context.get("wms_wave_skip_audit_log"):
            for record in self:
                before_records[record.id] = {
                    "name": record.name,
                    "company_id": record.company_id.id if record.company_id else False,
                    "warehouse_id": record.warehouse_id.id if record.warehouse_id else False,
                    "policy_id": record.policy_id.id if record.policy_id else False,
                    "suggestion_type": record.suggestion_type,
                    "alternate_request": record.alternate_request,
                }
        result = super().write(vals)
        if tracked and not self.env.context.get("wms_wave_skip_audit_log"):
            for record in self:
                detail_parts = []
                before = before_records.get(record.id) or {}
                if "name" in vals and vals["name"] != before.get("name"):
                    detail_parts.append(_("Name set to %s") % record.name)
                if "company_id" in vals and vals["company_id"] != before.get("company_id"):
                    detail_parts.append(_("Company set to %s") % (record.company_id.display_name if record.company_id else _("n/a")))
                if "warehouse_id" in vals and vals["warehouse_id"] != before.get("warehouse_id"):
                    detail_parts.append(_("Warehouse set to %s") % (record.warehouse_id.display_name if record.warehouse_id else _("n/a")))
                if "policy_id" in vals and vals["policy_id"] != before.get("policy_id"):
                    detail_parts.append(_("Policy set to %s") % (record.policy_id.display_name if record.policy_id else _("n/a")))
                if "suggestion_type" in vals and vals["suggestion_type"] != before.get("suggestion_type"):
                    selection = dict(record._fields["suggestion_type"].selection or [])
                    detail_parts.append(_("Type set to %s") % selection.get(record.suggestion_type, record.suggestion_type))
                if "alternate_request" in vals and (vals.get("alternate_request") or "") != (before.get("alternate_request") or ""):
                    detail_parts.append(_("Alternate request updated"))
                if detail_parts:
                    record._log_action("modified", detail="; ".join(detail_parts))
        return result

    def unlink(self):
        # Preserve a deletion trail before the suggestion is removed.
        audit_model = self.env["wms.wave.audit.log"]
        deletion_logs = [
            {
                "policy_id": record.policy_id.id,
                "suggestion_id": False,
                "action_type": "deleted",
                "detail": _("Deleted %(type)s suggestion %(name)s.") % {
                    "type": record.suggestion_type,
                    "name": record.name,
                },
                "reference_name": record.name,
            }
            for record in self
        ]
        result = super().unlink()
        if deletion_logs and not self.env.context.get("wms_wave_skip_audit_log"):
            audit_model.create_audit_entry(deletion_logs)
        return result

    @api.model
    def create_from_engine_payload(self, policy, payload, suggestion_type, sequence):
        # Convert the engine payload into a persistent suggestion record plus
        # its one2many line records and audit entry.
        explainer = WaveExplanationBuilder(policy)
        metrics = payload["metrics"]
        cluster = payload["pickings"]
        cluster = [item for item in cluster if policy._is_payload_allowed_for_policy(item)]
        if not cluster:
            return self.browse()
        seed_payload = cluster[0]
        suggestion = self.create(
            {
                "name": "%s-%s-%02d" % (policy.warehouse_id.code or "WH", suggestion_type.upper(), sequence),
                "company_id": policy.company_id.id,
                "warehouse_id": policy.warehouse_id.id,
                "policy_id": policy.id,
                "suggestion_type": suggestion_type,
                "state": "recommended",
                "total_pickings": metrics["total_pickings"],
                "total_lines": metrics["total_lines"],
                "avg_priority_score": metrics["avg_priority_score"],
                "avg_stock_ready_pct": metrics["avg_stock_ready_pct"],
                "estimated_pick_minutes": metrics["estimated_pick_minutes"],
                "baseline_single_pick_minutes": metrics["baseline_single_pick_minutes"],
                "efficiency_benefit_pct": metrics["efficiency_benefit_pct"],
                "estimated_travel_score": metrics["travel_efficiency_score"],
                "recommended_picker_count": metrics["recommended_picker_count"],
                "sla_risk_level": metrics["sla_risk_level"],
                "zone_summary": metrics["zone_summary"],
                "ai_summary": explainer.build_summary(metrics, cluster),
                "efficiency_benefit_summary": explainer.build_efficiency_benefit(metrics),
                "risk_summary": explainer.build_risk_summary(metrics, cluster),
                "policy_snapshot_json": json.dumps(policy._default_policy_json(), indent=2),
            }
        )
        for payload_line in cluster:
            self.env["wms.wave.suggestion.line"].create(
                {
                    "suggestion_id": suggestion.id,
                    "picking_id": payload_line["id"],
                    "priority_score": payload_line["priority_score"],
                    "readiness_pct": payload_line["readiness_pct"],
                    "zone_score": payload_line.get("compatibility_score", 100.0),
                    "dispatch_deadline": payload_line["dispatch_deadline"],
                        "estimated_pick_minutes": payload_line["estimated_pick_minutes"],
                        "inclusion_reason": explainer.build_line_reason(payload_line, seed_payload=seed_payload),
                        "compatibility_breakdown": explainer.build_compatibility_breakdown(payload_line, seed_payload=seed_payload),
                        "selected": True,
                    }
            )
        suggestion._log_action("suggested", detail=suggestion.ai_summary)
        return suggestion

    def _build_fallback_ai_summary(self):
        # Deterministic fallback used when the AI bridge or provider is down.
        self.ensure_one()
        names = ", ".join(self.line_ids.filtered("selected").mapped("picking_id.name")[:6])
        return (
            "This %s keeps %s selected pickings anchored on Agent 1 priority %.1f, "
            "balances the workload across %s, and estimates completion in %.1f minutes. "
            "Included pickings: %s"
        ) % (
            self.suggestion_type,
            self.total_pickings,
            self.avg_priority_score,
            self.zone_summary or "mixed zones",
            self.estimated_pick_minutes,
            names or "n/a",
        )

    def _generate_ai_explanation_text(self):
        # Prefer the FastAPI bridge first, then local AI, then the fallback
        # summary so the suggestion form always has a readable explanation.
        self.ensure_one()
        fallback = self._build_fallback_ai_summary()
        answer = fallback
        bridge_client = WmsFastAPIBridgeClient(self.env)
        if bridge_client.is_configured():
            try:
                bridged = bridge_client.explain_suggestion(self)
                if bridged:
                    return bridged
            except Exception as error:
                _logger.warning("WMS FastAPI bridge explanation failed for suggestion %s: %s", self.display_name, error)
        if self._is_ai_configured():
            try:
                system_prompt = """
You are an explainable warehouse copilot.
Explain why this wave or batch was suggested.
Mention priority anchor, zone efficiency, readiness, and SLA risk.
Do not claim the suggestion is approved unless the data says so.
""".strip()
                payload = {
                    "suggestion": self.name,
                    "type": self.suggestion_type,
                    "state": self.state,
                    "avg_priority": self.avg_priority_score,
                    "avg_readiness": self.avg_stock_ready_pct,
                    "zone_summary": self.zone_summary,
                    "estimated_pick_minutes": self.estimated_pick_minutes,
                    "sla_risk_level": self.sla_risk_level,
                    "pickings": [
                        {
                            "name": line.picking_id.name,
                            "priority_score": line.priority_score,
                            "readiness_pct": line.readiness_pct,
                            "reason": line.inclusion_reason,
                        }
                        for line in self.line_ids.filtered("selected")
                    ],
                }
                answer = self._call_ai_provider(system_prompt, json.dumps(payload, indent=2), temperature=0.2)
            except Exception:
                answer = fallback
        return answer

    def action_refresh_explanation(self):
        # Recompute the AI explanation and show it in a wizard popup.
        wizard_model = self.env["wms.wave.explanation.wizard"]
        action = None
        for record in self:
            answer = record._generate_ai_explanation_text()
            record.write({"ai_summary": answer})
            record._log_action("explained", detail=answer)
            wizard = wizard_model.create({"suggestion_id": record.id, "explanation": answer})
            action = {
                "type": "ir.actions.act_window",
                "name": _("AI Explanation"),
                "res_model": "wms.wave.explanation.wizard",
                "view_mode": "form",
                "res_id": wizard.id,
                "target": "new",
            }
        return action or True

    def action_view_suggestion(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "wms.wave.suggestion",
            "view_mode": "form",
            "res_id": self.id,
            "target": "current",
        }

    def action_open_policy(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": self.policy_id.display_name,
            "res_model": "wms.wave.policy",
            "view_mode": "form",
            "res_id": self.policy_id.id,
            "target": "current",
        }

    def action_edit_suggestion(self):
        return self.action_view_suggestion()

    def action_approve(self):
        # Approval requires at least one selected line and may create the final
        # execution artifact depending on policy configuration.
        for record in self:
            if not record.line_ids.filtered("selected"):
                raise UserError(_("Select at least one picking before approval."))
            record.write({"state": "approved", "approved_by": self.env.user.id, "approval_time": fields.Datetime.now()})
            record._log_action("approved", detail="Supervisor approved the suggestion.")
            if record.policy_id.auto_create_execution_on_approval:
                record.action_create_execution()
        return True

    def action_reject(self):
        self.write({"state": "rejected"})
        for record in self:
            record._log_action("rejected", detail="Supervisor rejected the suggestion.")
        return True

    def action_apply_edits(self):
        # Manual edits recompute the summary metrics from the selected pickings.
        for record in self:
            selected_lines = record.line_ids.filtered("selected")
            excluded_lines = record.line_ids.filtered(lambda line: not line.selected)
            if not selected_lines:
                raise UserError(_("Keep at least one picking selected before applying edits."))
            excluded_lines.write({"exclusion_risk": _("Excluded by supervisor during manual edit.")})
            record._recompute_from_selected_lines()
            detail = _("Supervisor edited the suggestion.")
            if excluded_lines:
                detail += " " + _("Excluded pickings: %s") % ", ".join(excluded_lines.mapped("picking_id.name"))
            if record.state == "approved" and not (record.created_batch_id or record.created_wave_id or record.created_task_set_id):
                record.write({"state": "recommended", "approved_by": False, "approval_time": False})
                detail += " " + _("Approval was reset because the suggestion changed.")
            record._log_action("modified", detail=detail)
        return True

    def action_split_suggestion(self):
        # Split the current suggestion into smaller suggestions based on the
        # selected pickings and priority ranking.
        for record in self:
            if record.state in ("rejected", "created"):
                raise UserError(_("Only active suggestions can be split."))
            selected_lines = record.line_ids.filtered("selected").sorted(lambda line: (-line.priority_score, line.id))
            if len(selected_lines) < 2:
                raise UserError(_("Select at least two included pickings before splitting this suggestion."))
            split_index = math.ceil(len(selected_lines) / 2.0)
            keep_lines = selected_lines[:split_index]
            move_lines = selected_lines[split_index:]
            new_name = "%s-SPLIT" % record.name
            sibling_count = self.search_count([("name", "=like", "%s%%" % new_name)])
            if sibling_count:
                new_name = "%s-%02d" % (new_name, sibling_count + 1)
            new_suggestion = self.create(
                {
                    "name": new_name,
                    "company_id": record.company_id.id,
                    "warehouse_id": record.warehouse_id.id,
                    "policy_id": record.policy_id.id,
                    "suggestion_type": record.suggestion_type,
                    "state": "recommended",
                    "policy_snapshot_json": record.policy_snapshot_json,
                }
            )
            for line in move_lines:
                self.env["wms.wave.suggestion.line"].create(
                    {
                        "suggestion_id": new_suggestion.id,
                        "picking_id": line.picking_id.id,
                        "priority_score": line.priority_score,
                        "readiness_pct": line.readiness_pct,
                        "zone_score": line.zone_score,
                        "dispatch_deadline": line.dispatch_deadline,
                        "estimated_pick_minutes": line.estimated_pick_minutes,
                        "inclusion_reason": line.inclusion_reason,
                        "compatibility_breakdown": line.compatibility_breakdown,
                        "selected": True,
                    }
                )
            moved_picking_names = ", ".join(move_lines.mapped("picking_id.name"))
            move_lines.unlink()
            keep_lines.write({"selected": True})
            record._recompute_from_selected_lines()
            new_suggestion._recompute_from_selected_lines()
            if record.state == "approved" and not (record.created_batch_id or record.created_wave_id or record.created_task_set_id):
                record.write({"state": "recommended", "approved_by": False, "approval_time": False})
            record._log_action(
                "modified",
                detail=_("Suggestion split. Moved pickings to %(new)s: %(pickings)s") % {
                    "new": new_suggestion.name,
                    "pickings": moved_picking_names,
                },
            )
            new_suggestion._log_action(
                "suggested",
                detail=_("Created by splitting suggestion %(old)s.") % {"old": record.name},
            )
        return True

    def action_create_batch(self):
        for record in self:
            if record.state != "approved":
                raise UserError(_("Approve the suggestion before creating a batch."))
            selected_pickings = record.line_ids.filtered("selected").mapped("picking_id")
            if not selected_pickings:
                raise UserError(_("No pickings are selected for execution."))
            unbatched_pickings = selected_pickings.filtered(lambda picking: not picking.batch_id)
            skipped_pickings = selected_pickings - unbatched_pickings
            if not unbatched_pickings:
                skipped_names = ", ".join(skipped_pickings.mapped("name")[:10])
                record._log_action("modified", detail="Batch creation skipped because every selected picking is already assigned to a batch.")
                record.message_post(
                    body=_("No new batch was created because all selected pickings are already assigned to batches: %s") % (skipped_names or _("n/a"))
                )
                continue
            batch = self.env["stock.picking.batch"].create(
                {
                    "name": record.name,
                    "picking_ids": [(6, 0, unbatched_pickings.ids)],
                    "user_id": self.env.user.id,
                    "x_wms_ai_suggestion_id": record.id,
                }
            )
            record.write({"state": "created", "created_batch_id": batch.id})
            if skipped_pickings:
                skipped_names = ", ".join(skipped_pickings.mapped("name")[:10])
                record.message_post(
                    body=_("Already batched pickings were left in their existing batches and not moved again: %s") % (skipped_names or _("n/a"))
                )
            unbatched_pickings.message_post(body=_("Added to AI %s suggestion batch %s") % (record.suggestion_type, batch.name))
            record._log_action("created", detail="Created stock picking batch %s." % batch.display_name)
        return True

    def action_create_wave(self):
        for record in self:
            if record.state != "approved":
                raise UserError(_("Approve the suggestion before creating a wave."))
            selected_lines = record.line_ids.filtered("selected")
            if not selected_lines:
                raise UserError(_("No pickings are selected for execution."))
            if record.created_wave_id:
                continue
            wave = self.env["wms.wave.execution"].create(
                {
                    "name": "%s-WAVE" % record.name,
                    "suggestion_id": record.id,
                    "policy_id": record.policy_id.id,
                    "warehouse_id": record.warehouse_id.id,
                    "company_id": record.company_id.id,
                    "state": "planned",
                    "line_ids": [
                        (0, 0, {"sequence": index * 10, "picking_id": line.picking_id.id})
                        for index, line in enumerate(selected_lines, start=1)
                    ],
                }
            )
            record.write({"state": "created", "created_wave_id": wave.id})
            record._log_action("created", detail="Created custom wave %s." % wave.display_name)
        return True

    def action_create_task_set(self):
        for record in self:
            if record.state != "approved":
                raise UserError(_("Approve the suggestion before creating a task set."))
            selected_lines = record.line_ids.filtered("selected")
            if not selected_lines:
                raise UserError(_("No pickings are selected for execution."))
            if record.created_task_set_id:
                continue
            task_set = self.env["wms.wave.task.set"].create(
                {
                    "name": "%s-TASKS" % record.name,
                    "suggestion_id": record.id,
                    "policy_id": record.policy_id.id,
                    "warehouse_id": record.warehouse_id.id,
                    "company_id": record.company_id.id,
                    "state": "planned",
                    "task_ids": [
                        (
                            0,
                            0,
                            {
                                "sequence": index * 10,
                                "name": "%s - %s" % (record.name, line.picking_id.name),
                                "picking_id": line.picking_id.id,
                                "zone": line.picking_id.x_wave_primary_zone or record.zone_summary or "",
                                "estimated_pick_minutes": line.estimated_pick_minutes,
                            },
                        )
                        for index, line in enumerate(selected_lines, start=1)
                    ],
                }
            )
            record.write({"state": "created", "created_task_set_id": task_set.id})
            record._log_action("created", detail="Created planned task set %s." % task_set.display_name)
        return True

    def action_create_execution(self):
        for record in self:
            mode = record.policy_id.execution_output_mode
            if mode == "wave":
                record.action_create_wave()
            elif mode == "task_set":
                record.action_create_task_set()
            else:
                record.action_create_batch()
        return True

    def action_open_created_batch(self):
        self.ensure_one()
        if not self.created_batch_id:
            raise UserError(_("No batch has been created for this suggestion yet."))
        return {
            "type": "ir.actions.act_window",
            "res_model": "stock.picking.batch",
            "view_mode": "form",
            "res_id": self.created_batch_id.id,
            "target": "current",
        }

    def action_open_created_wave(self):
        self.ensure_one()
        if not self.created_wave_id:
            raise UserError(_("No custom wave has been created for this suggestion yet."))
        return {
            "type": "ir.actions.act_window",
            "res_model": "wms.wave.execution",
            "view_mode": "form",
            "res_id": self.created_wave_id.id,
            "target": "current",
        }

    def action_open_created_task_set(self):
        self.ensure_one()
        if not self.created_task_set_id:
            raise UserError(_("No task set has been created for this suggestion yet."))
        return {
            "type": "ir.actions.act_window",
            "res_model": "wms.wave.task.set",
            "view_mode": "form",
            "res_id": self.created_task_set_id.id,
            "target": "current",
        }

    def action_recompute_suggestion(self):
        self.ensure_one()
        if self.suggestion_type == "batch":
            return self.policy_id.action_recompute_batch_suggestions()
        return self.policy_id.action_recompute_wave_suggestions()

    def action_simulate_tighter_wave(self):
        for record in self:
            remaining = record.line_ids.filtered("selected")
            if not remaining:
                continue
            smaller_size = max(record.policy_id.max_wave_orders - 5, 5)
            message = _(
                "What-if: lowering max wave orders from %(old)s to %(new)s would likely split this suggestion "
                "from %(current)s pickings into about %(future)s groups."
            ) % {
                "old": record.policy_id.max_wave_orders,
                "new": smaller_size,
                "current": len(remaining),
                "future": max(1, round(len(remaining) / smaller_size)),
            }
            record.write({"simulation_summary": message})
            record._log_action("simulated", detail=message)
        return True

    def action_simulate_requested_alternate(self):
        for record in self:
            prompt = (record.alternate_request or "").strip()
            if not prompt:
                raise UserError(_("Enter an alternate request first, for example 'Show me a safer wave'."))
            interpretation = record._interpret_alternate_request(prompt)
            if interpretation.get("mode") == "analysis":
                detail = interpretation.get("summary") or record._build_alternate_analysis_summary(prompt)
                record.write({"simulation_summary": detail})
                record._log_action("simulated", detail=detail)
                continue

            alternate_values = interpretation.get("policy_values") or {}
            label = interpretation.get("label") or "Alternate"
            if not alternate_values:
                alternate_values, label = record._build_alternate_policy_values(prompt, interpretation.get("intent_type"))
            alternate = record.policy_id.copy(
                {
                    "name": "%s (%s)" % (record.policy_id.name, label),
                    "approval_status": "draft",
                    "active": False,
                    **alternate_values,
                }
            )
            try:
                comparison_data = None
                bridge_client = WmsFastAPIBridgeClient(self.env)
                if bridge_client.is_configured():
                    try:
                        bridge_response = bridge_client.request_json(
                            "/api/wms/wave-suggestions/simulate",
                            {
                                "warehouse_id": record.policy_id.warehouse_id.id,
                                "policy": bridge_client._serialize_policy(record.policy_id),
                                "suggestion_type": record.suggestion_type,
                                "eligible_pickings": [
                                    bridge_client._serialize_picking(record.policy_id, picking)
                                    for picking in record.policy_id._get_eligible_pickings()
                                ],
                                "alternate_policy": bridge_client._serialize_policy(alternate),
                            },
                        )
                        if bridge_response and bridge_response.get("summary"):
                            comparison_data = bridge_response["summary"]
                    except Exception as error:
                        _logger.warning("WMS FastAPI bridge simulation failed for suggestion %s: %s", record.display_name, error)
                if not comparison_data:
                    comparison_data = PolicySimulationEngine(self.env, record.policy_id).compare(alternate)
                detail = record._build_alternate_simulation_summary(prompt, label, alternate_values, comparison_data)
                ai_summary = interpretation.get("summary")
                if ai_summary:
                    detail = "%s\n\n%s" % (ai_summary.strip(), detail)
                record.write({"simulation_summary": detail})
                record._log_action("simulated", detail=detail)
            finally:
                alternate.unlink()
        return True

    def action_open_alternate_request_wizard(self):
        self.ensure_one()
        view = self.env.ref("wms_ai_wave_batch.view_wms_wave_alternate_request_wizard")
        return {
            "type": "ir.actions.act_window",
            "name": _("Ask AI For Alternate Wave"),
            "res_model": "wms.wave.alternate.request.wizard",
            "view_mode": "form",
            "view_id": view.id,
            "target": "new",
            "context": {
                "default_suggestion_id": self.id,
                "default_prompt": self.alternate_request or "",
            },
        }

    def _interpret_alternate_request(self, prompt):
        self.ensure_one()
        fallback = {
            "mode": "policy_change",
            "intent_type": "generate_alternate",
            "label": "Alternate",
            "summary": "",
            "policy_values": {},
        }
        if not self._is_ai_configured():
            return fallback

        context = {
            "prompt": prompt,
            "suggestion": {
                "name": self.name,
                "type": self.suggestion_type,
                "state": self.state,
                "total_pickings": self.total_pickings,
                "total_lines": self.total_lines,
                "avg_priority_score": self.avg_priority_score,
                "avg_stock_ready_pct": self.avg_stock_ready_pct,
                "estimated_pick_minutes": self.estimated_pick_minutes,
                "baseline_single_pick_minutes": self.baseline_single_pick_minutes,
                "efficiency_benefit_pct": self.efficiency_benefit_pct,
                "estimated_travel_score": self.estimated_travel_score,
                "recommended_picker_count": self.recommended_picker_count,
                "sla_risk_level": self.sla_risk_level,
                "zone_summary": self.zone_summary,
            },
            "policy": {
                "name": self.policy_id.name,
                "mode": self.policy_id.policy_mode,
                "strategy_type": self.policy_id.strategy_type,
                "max_wave_orders": self.policy_id.max_wave_orders,
                "max_wave_lines": self.policy_id.max_wave_lines,
                "max_picker_minutes": self.policy_id.max_picker_minutes,
                "max_picker_count": self.policy_id.max_picker_count,
                "min_stock_ready_pct": self.policy_id.min_stock_ready_pct,
                "allow_partial_ready": self.policy_id.allow_partial_ready,
                "exclude_blocked": self.policy_id.exclude_blocked,
                "exclude_qc_hold": self.policy_id.exclude_qc_hold,
                "include_after_replenishment": self.policy_id.include_after_replenishment,
                "dispatch_window_tolerance_hours": self.policy_id.dispatch_window_tolerance_hours,
                "max_zone_count": self.policy_id.max_zone_count,
                "group_by_temp_class": self.policy_id.group_by_temp_class,
                "group_by_carrier": self.policy_id.group_by_carrier,
                "group_by_route": self.policy_id.group_by_route,
                "group_by_shipping_method": self.policy_id.group_by_shipping_method,
                "group_by_order_type": self.policy_id.group_by_order_type,
                "group_by_packaging": self.policy_id.group_by_packaging,
                "group_by_customer_sla": self.policy_id.group_by_customer_sla,
            },
        }
        system_prompt = """
You are a warehouse planning copilot.
Classify the supervisor's request based on intent, not wording.
Return JSON only with these keys:
{
  "intent_type": "explain_impact" or "compare_options" or "generate_alternate",
  "mode": "analysis" or "policy_change",
  "label": "short title",
  "summary": "clear, concise response",
  "policy_values": {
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
  }
}
Rules:
- If the user is asking what happens, why, what the downside is, or what the impact is, use intent_type=explain_impact and mode=analysis.
- If the user is asking to compare two options, trade them off, or understand differences, use intent_type=compare_options and mode=analysis.
- If the user is asking to create, adjust, optimize, make safer, faster, smaller, tighter, or more SLA-focused, use intent_type=generate_alternate and mode=policy_change.
- If the request is ambiguous, infer the most likely intent from the full sentence and context.
- Use only supported policy fields.
- Do not invent unsupported warehouse fields.
- Keep the summary focused on the user's actual question.
""".strip()
        try:
            response = self._call_ai_provider(system_prompt, json.dumps(context, indent=2), temperature=0.2)
            parsed = self._extract_json_object(response)
            if not isinstance(parsed, dict):
                raise ValueError("Alternate request interpreter returned a non-object JSON payload.")
            intent_type = (parsed.get("intent_type") or "generate_alternate").strip().lower()
            if intent_type not in ("explain_impact", "compare_options", "generate_alternate"):
                intent_type = "generate_alternate"
            mode = (parsed.get("mode") or "policy_change").strip().lower()
            if intent_type in ("explain_impact", "compare_options"):
                mode = "analysis"
            elif intent_type == "generate_alternate":
                mode = "policy_change"
            if mode not in ("analysis", "policy_change"):
                mode = "policy_change"
            policy_values = self._sanitize_alternate_policy_values(parsed.get("policy_values") or {})
            label = (parsed.get("label") or "Alternate").strip() or "Alternate"
            summary = (parsed.get("summary") or "").strip()
            if intent_type == "compare_options" and not summary:
                summary = self._build_alternate_comparison_summary(prompt)
            elif intent_type == "explain_impact" and not summary:
                summary = self._build_alternate_analysis_summary(prompt)
            return {
                "mode": mode,
                "intent_type": intent_type,
                "label": label,
                "summary": summary,
                "policy_values": policy_values,
            }
        except Exception as error:
            _logger.warning("Alternate request interpretation fallback used: %s", error)
            return fallback

    def _sanitize_alternate_policy_values(self, values):
        if not isinstance(values, dict):
            return {}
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
        sanitized = {}
        for key in allowed:
            if key in values:
                sanitized[key] = values[key]
        if "ai_json_config" in sanitized and not isinstance(sanitized["ai_json_config"], str):
            sanitized["ai_json_config"] = json.dumps(sanitized["ai_json_config"], indent=2)
        return sanitized

    def _build_alternate_analysis_summary(self, prompt):
        self.ensure_one()
        prompt_text = (prompt or "").strip()
        context = {
            "prompt": prompt_text,
            "suggestion": {
                "name": self.name,
                "type": self.suggestion_type,
                "total_pickings": self.total_pickings,
                "total_lines": self.total_lines,
                "avg_priority_score": self.avg_priority_score,
                "avg_stock_ready_pct": self.avg_stock_ready_pct,
                "estimated_pick_minutes": self.estimated_pick_minutes,
                "baseline_single_pick_minutes": self.baseline_single_pick_minutes,
                "efficiency_benefit_pct": self.efficiency_benefit_pct,
                "estimated_travel_score": self.estimated_travel_score,
                "recommended_picker_count": self.recommended_picker_count,
                "sla_risk_level": self.sla_risk_level,
                "zone_summary": self.zone_summary,
                "risk_summary": self.risk_summary,
            },
            "policy": {
                "name": self.policy_id.name,
                "strategy_type": self.policy_id.strategy_type,
                "max_wave_orders": self.policy_id.max_wave_orders,
                "max_wave_lines": self.policy_id.max_wave_lines,
                "max_picker_minutes": self.policy_id.max_picker_minutes,
                "max_picker_count": self.policy_id.max_picker_count,
                "min_stock_ready_pct": self.policy_id.min_stock_ready_pct,
                "dispatch_window_tolerance_hours": self.policy_id.dispatch_window_tolerance_hours,
                "group_by_customer_sla": self.policy_id.group_by_customer_sla,
                "group_by_carrier": self.policy_id.group_by_carrier,
                "group_by_route": self.policy_id.group_by_route,
                "group_by_shipping_method": self.policy_id.group_by_shipping_method,
                "group_by_packaging": self.policy_id.group_by_packaging,
                "group_by_order_type": self.policy_id.group_by_order_type,
                "group_by_temp_class": self.policy_id.group_by_temp_class,
            },
        }
        if self._is_ai_configured():
            try:
                system_prompt = """
You are a warehouse planning copilot.
Answer the user's question directly in plain text.
This is an explanation request, not a policy simulation.
Use the provided wave/batch context to explain the real downside, risk, or operational impact.
If the user asks about not prioritizing SLA, discuss late shipments, on-time performance, service level risk, and urgency handling.
Do not repeat a generic template unless the question truly warrants it.
Keep the answer concise but specific.
""".strip()
                return self._call_ai_provider(system_prompt, json.dumps(context, indent=2), temperature=0.25)
            except Exception as error:
                _logger.warning("Alternate analysis AI fallback used: %s", error)
        if self.sla_risk_level == "high":
            risk_note = _(
                "This wave already carries high SLA risk, so ignoring SLA would likely increase late deliveries."
            )
        elif self.sla_risk_level == "medium":
            risk_note = _(
                "This wave has moderate SLA pressure, so deprioritizing SLA can make lateness more likely."
            )
        else:
            risk_note = _(
                "Ignoring SLA can still cause later dispatch, weaker customer promise adherence, and less predictable planning."
            )
        detail = _(
            "%(risk)s Current grouping balances priority, zone efficiency, readiness, and travel. "
            "If SLA is not prioritized, urgent orders can be pushed behind less time-sensitive work, "
            "which raises the chance of late shipments and weaker on-time delivery performance."
        ) % {"risk": risk_note}
        if prompt_text:
            detail = _("Question: %(prompt)s\n%(detail)s") % {"prompt": prompt_text, "detail": detail}
        return detail

    def _build_alternate_comparison_summary(self, prompt):
        # Explain the current plan versus the implied alternate grouping rule.
        self.ensure_one()
        prompt_text = (prompt or "").strip()
        context = {
            "prompt": prompt_text,
            "suggestion": {
                "name": self.name,
                "type": self.suggestion_type,
                "total_pickings": self.total_pickings,
                "total_lines": self.total_lines,
                "avg_priority_score": self.avg_priority_score,
                "avg_stock_ready_pct": self.avg_stock_ready_pct,
                "estimated_pick_minutes": self.estimated_pick_minutes,
                "baseline_single_pick_minutes": self.baseline_single_pick_minutes,
                "efficiency_benefit_pct": self.efficiency_benefit_pct,
                "estimated_travel_score": self.estimated_travel_score,
                "recommended_picker_count": self.recommended_picker_count,
                "sla_risk_level": self.sla_risk_level,
                "zone_summary": self.zone_summary,
                "risk_summary": self.risk_summary,
            },
            "policy": {
                "name": self.policy_id.name,
                "strategy_type": self.policy_id.strategy_type,
                "max_wave_orders": self.policy_id.max_wave_orders,
                "max_wave_lines": self.policy_id.max_wave_lines,
                "max_picker_minutes": self.policy_id.max_picker_minutes,
                "max_picker_count": self.policy_id.max_picker_count,
                "min_stock_ready_pct": self.policy_id.min_stock_ready_pct,
                "dispatch_window_tolerance_hours": self.policy_id.dispatch_window_tolerance_hours,
                "group_by_customer_sla": self.policy_id.group_by_customer_sla,
                "group_by_carrier": self.policy_id.group_by_carrier,
                "group_by_route": self.policy_id.group_by_route,
                "group_by_shipping_method": self.policy_id.group_by_shipping_method,
                "group_by_packaging": self.policy_id.group_by_packaging,
                "group_by_order_type": self.policy_id.group_by_order_type,
                "group_by_temp_class": self.policy_id.group_by_temp_class,
            },
        }
        if self._is_ai_configured():
            try:
                system_prompt = """
You are a warehouse planning copilot.
Compare the current batching approach with the implied alternative in the user's question.
Return a concise, practical comparison in plain text.
Focus on tradeoffs, operational differences, and the business impact.
If the question is about SLA, compare SLA-first grouping with non-SLA grouping.
Keep the answer specific and avoid repeating a generic template.
""".strip()
                return self._call_ai_provider(system_prompt, json.dumps(context, indent=2), temperature=0.25)
            except Exception as error:
                _logger.warning("Alternate comparison AI fallback used: %s", error)
        detail = _(
            "The comparison depends on whether SLA is prioritized. "
            "SLA-first grouping usually protects delivery timing but may create smaller or less travel-efficient waves. "
            "Non-SLA grouping can improve packing or travel efficiency, but it increases the risk of late shipments for urgent orders."
        )
        if prompt_text:
            detail = _("Question: %(prompt)s\n%(detail)s") % {"prompt": prompt_text, "detail": detail}
        return detail

    def _build_alternate_policy_values(self, prompt, intent_type=None):
        # Interpret the user's request into a proposed alternate policy shape.
        self.ensure_one()
        prompt_text = (prompt or "").strip()
        context = {
            "prompt": prompt_text,
            "intent_type": intent_type or "generate_alternate",
            "current_policy": {
                "name": self.policy_id.name,
                "strategy_type": self.policy_id.strategy_type,
                "max_wave_orders": self.policy_id.max_wave_orders,
                "max_wave_lines": self.policy_id.max_wave_lines,
                "max_picker_minutes": self.policy_id.max_picker_minutes,
                "max_picker_count": self.policy_id.max_picker_count,
                "min_stock_ready_pct": self.policy_id.min_stock_ready_pct,
                "allow_partial_ready": self.policy_id.allow_partial_ready,
                "exclude_blocked": self.policy_id.exclude_blocked,
                "exclude_qc_hold": self.policy_id.exclude_qc_hold,
                "include_after_replenishment": self.policy_id.include_after_replenishment,
                "dispatch_window_tolerance_hours": self.policy_id.dispatch_window_tolerance_hours,
            },
            "suggestion": {
                "total_pickings": self.total_pickings,
                "total_lines": self.total_lines,
                "avg_priority_score": self.avg_priority_score,
                "avg_stock_ready_pct": self.avg_stock_ready_pct,
                "estimated_pick_minutes": self.estimated_pick_minutes,
                "baseline_single_pick_minutes": self.baseline_single_pick_minutes,
                "efficiency_benefit_pct": self.efficiency_benefit_pct,
                "estimated_travel_score": self.estimated_travel_score,
                "recommended_picker_count": self.recommended_picker_count,
                "sla_risk_level": self.sla_risk_level,
                "zone_summary": self.zone_summary,
            },
        }
        bridge_client = WmsFastAPIBridgeClient(self.env)
        if bridge_client.is_configured():
            try:
                response = bridge_client.build_policy_from_prompt(self.policy_id, prompt_text)
                if response:
                    policy = response.get("policy") or {}
                    label = policy.get("policy_name") or response.get("label") or "Alternate"
                    values = {
                        "allow_partial_ready": policy.get("allow_partial_ready", self.policy_id.allow_partial_ready),
                        "exclude_blocked": policy.get("exclude_blocked", self.policy_id.exclude_blocked),
                        "exclude_qc_hold": policy.get("exclude_qc_hold", self.policy_id.exclude_qc_hold),
                        "include_after_replenishment": policy.get("include_after_replenishment", self.policy_id.include_after_replenishment),
                        "dispatch_window_tolerance_hours": policy.get("dispatch_window_tolerance_hours", self.policy_id.dispatch_window_tolerance_hours),
                        "max_wave_orders": policy.get("max_wave_orders", self.policy_id.max_wave_orders),
                        "max_wave_lines": policy.get("max_wave_lines", self.policy_id.max_wave_lines),
                        "max_picker_minutes": policy.get("max_picker_minutes", self.policy_id.max_picker_minutes),
                        "max_picker_count": policy.get("max_picker_count", self.policy_id.max_picker_count),
                        "auto_generate_type": "batch" if policy.get("wave_strategy") == "fast_lane" and self.suggestion_type == "batch" else self.policy_id.auto_generate_type,
                        "ai_json_config": policy.get("ai_json_config") or self.policy_id.ai_json_config,
                    }
                    return values, label
            except Exception as error:
                _logger.warning("WMS FastAPI bridge alternate policy failed for suggestion %s: %s", self.display_name, error)
        if self._is_ai_configured():
            try:
                system_prompt = """
You are a warehouse planning copilot.
Generate an alternate policy proposal from the user's intent and the current policy context.
Return JSON only with these keys:
{
  "label": "short title",
  "policy_values": {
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
  }
}
Rules:
- Use the user's intent, not keywords, to decide the alternate.
- If the intent is about being safer or more SLA-focused, keep urgent orders protected and make grouping tighter.
- If the intent is about speed, loosen non-critical constraints where appropriate.
- If the intent is about smaller or one-picker batches, reduce batch size and picker count.
- Use only supported policy fields.
- Do not invent unsupported warehouse fields.
- Keep the label short and the policy changes practical.
""".strip()
                response = self._call_ai_provider(system_prompt, json.dumps(context, indent=2), temperature=0.2)
                parsed = self._extract_json_object(response)
                if isinstance(parsed, dict):
                    label = (parsed.get("label") or "Alternate").strip() or "Alternate"
                    values = self._sanitize_alternate_policy_values(parsed.get("policy_values") or {})
                    return values, label
            except Exception as error:
                _logger.warning("Alternate policy generation AI fallback used: %s", error)
        return {}, "Alternate"

    def _build_alternate_simulation_summary(self, prompt, label, alternate_values, comparison_data):
        # Summarize the effect of the alternate policy in business terms.
        self.ensure_one()
        base_waves = comparison_data["base_wave_count"]
        alt_waves = comparison_data["alternate_wave_count"]
        base_minutes = comparison_data["base_avg_minutes"]
        alt_minutes = comparison_data["alternate_avg_minutes"]
        base_travel = comparison_data["base_avg_travel"]
        alt_travel = comparison_data["alternate_avg_travel"]

        if alt_waves > base_waves:
            wave_effect = "creates more, smaller waves"
        elif alt_waves < base_waves:
            wave_effect = "creates fewer, larger waves"
        else:
            wave_effect = "keeps the same number of waves"

        if alt_minutes < base_minutes:
            time_effect = "reduces the average work per wave"
        elif alt_minutes > base_minutes:
            time_effect = "increases the average work per wave"
        else:
            time_effect = "keeps the average work per wave about the same"

        if alt_travel > base_travel:
            travel_effect = "improves travel efficiency"
        elif alt_travel < base_travel:
            travel_effect = "reduces travel efficiency"
        else:
            travel_effect = "keeps travel efficiency about the same"

        if (
            alt_waves == base_waves
            and alt_minutes == base_minutes
            and alt_travel == base_travel
        ):
            reason_note = (
                "Why no change: the alternate request did not cross any hard constraint or scoring threshold, "
                "so the same pickings stayed in the same clusters."
            )
        else:
            reason_note = (
                "Why it changed: the alternate request adjusted policy limits enough to alter one or more clusters."
            )

        change_lines = []
        labels = {
            "allow_partial_ready": "Partial-ready pickings allowed",
            "exclude_blocked": "Blocked pickings excluded",
            "exclude_qc_hold": "QC-hold pickings excluded",
            "include_after_replenishment": "Pending replenishment allowed",
            "dispatch_window_tolerance_hours": "Dispatch cutoff tolerance (hours)",
            "max_wave_orders": "Max orders per wave",
            "max_wave_lines": "Max lines per wave",
            "max_picker_minutes": "Max picker minutes",
            "max_picker_count": "Max picker count",
            "auto_generate_type": "Suggestion type",
            "ai_json_config": "Optimization weights updated for alternate request",
        }
        for key, value in alternate_values.items():
            label_text = labels.get(key, key.replace("_", " ").title())
            if key == "ai_json_config":
                change_lines.append("- %s" % label_text)
            else:
                change_lines.append("- %s: %s" % (label_text, value))

        lines = [
            "Alternate request: %s" % label,
            "You asked: %s" % prompt,
            "",
            reason_note,
            "",
            "What this alternate does:",
            "- %s" % wave_effect.capitalize(),
            "- %s" % time_effect.capitalize(),
            "- %s" % travel_effect.capitalize(),
            "",
            "Comparison:",
            "- Current policy: %s wave(s), average %.2f minutes per wave, travel score %.2f." % (base_waves, base_minutes, base_travel),
            "- Alternate policy: %s wave(s), average %.2f minutes per wave, travel score %.2f." % (alt_waves, alt_minutes, alt_travel),
            "",
            "Policy changes applied:",
        ]
        lines.extend(change_lines or ["- No direct policy changes were applied."])
        return "\n".join(lines)

    def _recompute_from_selected_lines(self):
        # Recalculate the header metrics after the user changes which pickings
        # remain selected.
        for record in self:
            selected_lines = record.line_ids.filtered("selected")
            if not selected_lines:
                continue
            payloads = [line.picking_id._get_wave_candidate_payload(record.policy_id) for line in selected_lines]
            total_lines = sum(payload["line_count"] for payload in payloads)
            avg_priority = sum(payload["priority_score"] for payload in payloads) / len(payloads)
            avg_readiness = sum(payload["readiness_pct"] for payload in payloads) / len(payloads)
            zone_union = set().union(*(payload["zone_codes"] for payload in payloads)) if payloads else set()
            all_deadlines = [payload["dispatch_deadline_hours"] for payload in payloads if payload["dispatch_deadline_hours"] is not None]
            zone_switch_penalty = max(len(zone_union) - 1, 0) * record.policy_id.avg_zone_switch_penalty
            estimated_pick_minutes = (
                record.policy_id.base_pick_overhead_minutes
                + (total_lines * record.policy_id.avg_seconds_per_line / 60.0)
                + zone_switch_penalty
            )
            if any(payload["readiness_pct"] < 100.0 for payload in payloads):
                estimated_pick_minutes += record.policy_id.partial_stock_penalty_minutes
            single_pick_minutes = sum(payload["estimated_pick_minutes"] for payload in payloads)
            picker_capacity = max(record.policy_id.max_picker_minutes, 1.0)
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
            metrics = {
                "total_pickings": len(payloads),
                "total_lines": total_lines,
                "avg_priority_score": round(avg_priority, 2),
                "avg_stock_ready_pct": round(avg_readiness, 2),
                "estimated_pick_minutes": round(estimated_pick_minutes, 2),
                "baseline_single_pick_minutes": round(single_pick_minutes, 2),
                "efficiency_benefit_pct": efficiency_benefit_pct,
                "travel_efficiency_score": round(travel_efficiency_score, 2),
                "recommended_picker_count": picker_count,
                "sla_risk_level": sla_risk,
                "zone_summary": ", ".join(sorted(zone_union)) if zone_union else "Mixed / Unclassified",
            }
            explainer = WaveExplanationBuilder(record.policy_id)
            record.write(
                {
                    "total_pickings": metrics["total_pickings"],
                    "total_lines": metrics["total_lines"],
                    "avg_priority_score": metrics["avg_priority_score"],
                    "avg_stock_ready_pct": metrics["avg_stock_ready_pct"],
                    "estimated_pick_minutes": metrics["estimated_pick_minutes"],
                    "baseline_single_pick_minutes": metrics["baseline_single_pick_minutes"],
                    "efficiency_benefit_pct": metrics["efficiency_benefit_pct"],
                    "estimated_travel_score": metrics["travel_efficiency_score"],
                    "recommended_picker_count": metrics["recommended_picker_count"],
                    "sla_risk_level": metrics["sla_risk_level"],
                    "zone_summary": metrics["zone_summary"],
                    "ai_summary": explainer.build_summary(metrics, payloads),
                    "efficiency_benefit_summary": explainer.build_efficiency_benefit(metrics),
                    "risk_summary": explainer.build_risk_summary(metrics, payloads),
                }
            )

    def _log_action(self, action_type, detail=None):
        # Centralized audit helper used by create, update, approve, explain, and
        # simulation flows.
        self.ensure_one()
        self.env["wms.wave.audit.log"].create_audit_entry(
            {
                "suggestion_id": self.id,
                "policy_id": self.policy_id.id,
                "action_type": action_type,
                "detail": detail or "",
                "reference_name": self.name,
            }
        )

class WmsWaveSuggestionLine(models.Model):
    # A single line inside a suggestion, representing one picking decision.
    _name = "wms.wave.suggestion.line"
    _description = "WMS Wave Suggestion Line"
    _order = "priority_score desc, id asc"

    suggestion_id = fields.Many2one("wms.wave.suggestion", required=True, ondelete="cascade", index=True)
    picking_id = fields.Many2one("stock.picking", required=True, ondelete="restrict", index=True)
    priority_score = fields.Float(readonly=True)
    readiness_pct = fields.Float(readonly=True)
    zone_score = fields.Float(string="Compatibility Score", readonly=True)
    dispatch_deadline = fields.Datetime(readonly=True)
    estimated_pick_minutes = fields.Float(readonly=True)
    inclusion_reason = fields.Text(readonly=True)
    compatibility_breakdown = fields.Text(readonly=True)
    exclusion_risk = fields.Text()
    selected = fields.Boolean(default=True)


class WmsWaveAuditLog(models.Model):
    # Lightweight audit stream for the policy and suggestion lifecycle.
    _name = "wms.wave.audit.log"
    _description = "WMS Wave Audit Log"
    _order = "create_date desc, id desc"

    create_date = fields.Datetime(readonly=True)
    create_uid = fields.Many2one("res.users", readonly=True)
    policy_id = fields.Many2one("wms.wave.policy", index=True, ondelete="cascade")
    suggestion_id = fields.Many2one("wms.wave.suggestion", index=True, ondelete="cascade")
    reference_name = fields.Char(readonly=True)
    action_type = fields.Selection(
        [
            ("generated", "Generated"),
            ("suggested", "Suggested"),
            ("modified", "Modified"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("created", "Created"),
            ("explained", "Explained"),
            ("simulated", "Simulated"),
            ("deleted", "Deleted"),
        ],
        required=True,
    )
    detail = fields.Text()

    @api.model
    def _should_skip_current_user(self):
        user = self.env.user
        name = (user.name or "").strip().lower()
        login = (user.login or "").strip().lower()
        return name == "odoobot" or login == "__system__"

    @api.model
    def create_audit_entry(self, values):
        # Skip synthetic system users so background noise does not clutter the
        # operational audit trail.
        if self._should_skip_current_user():
            return self.browse()
        return self.create(values)
