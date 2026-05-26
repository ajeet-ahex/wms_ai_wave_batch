from odoo import _, fields, models


class WmsWaveExecution(models.Model):
    # Execution record created from an approved suggestion.
    _name = "wms.wave.execution"
    _description = "WMS Wave Execution"
    _order = "create_date desc, id desc"

    name = fields.Char(required=True, default=lambda self: _("New"))
    suggestion_id = fields.Many2one("wms.wave.suggestion", required=True, ondelete="cascade", index=True)
    policy_id = fields.Many2one("wms.wave.policy", required=True, ondelete="restrict", index=True)
    warehouse_id = fields.Many2one("stock.warehouse", required=True, ondelete="restrict", index=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    state = fields.Selection(
        [("draft", "Draft"), ("planned", "Planned"), ("released", "Released"), ("done", "Done")],
        default="planned",
        required=True,
    )
    line_ids = fields.One2many("wms.wave.execution.line", "execution_id", string="Wave Lines")
    picking_ids = fields.Many2many("stock.picking", compute="_compute_picking_ids", string="Pickings", store=False)
    total_pickings = fields.Integer(compute="_compute_totals", store=False)
    total_lines = fields.Integer(compute="_compute_totals", store=False)

    def _compute_picking_ids(self):
        # Derive the related pickings from the execution lines.
        for record in self:
            record.picking_ids = record.line_ids.mapped("picking_id")

    def _compute_totals(self):
        # Keep simple totals available for list and form views.
        for record in self:
            pickings = record.line_ids.mapped("picking_id")
            record.total_pickings = len(pickings)
            record.total_lines = sum(len(picking.move_ids.filtered(lambda move: move.state != "cancel")) for picking in pickings)

    def unlink(self):
        # Record the deletion before the execution disappears.
        audit_model = self.env["wms.wave.audit.log"]
        deletion_logs = [
            {
                "policy_id": record.policy_id.id,
                "suggestion_id": record.suggestion_id.id,
                "action_type": "deleted",
                "detail": _("Deleted custom wave %(name)s.") % {"name": record.name},
                "reference_name": record.name,
            }
            for record in self
        ]
        result = super().unlink()
        if deletion_logs:
            audit_model.create_audit_entry(deletion_logs)
        return result


class WmsWaveExecutionLine(models.Model):
    # One picking inside an execution plan.
    _name = "wms.wave.execution.line"
    _description = "WMS Wave Execution Line"
    _order = "sequence, id"

    execution_id = fields.Many2one("wms.wave.execution", required=True, ondelete="cascade", index=True)
    sequence = fields.Integer(default=10)
    picking_id = fields.Many2one("stock.picking", required=True, ondelete="restrict", index=True)
    priority_score = fields.Float(related="picking_id.x_ai_priority_score", string="Priority Score", readonly=True)
    readiness_pct = fields.Float(string="Readiness %", compute="_compute_metrics", store=False)
    estimated_pick_minutes = fields.Float(string="Estimated Minutes", compute="_compute_metrics", store=False)

    def _compute_metrics(self):
        # Reuse the picking payload so the metrics stay aligned with the policy
        # that generated the execution.
        for record in self:
            picking = record.picking_id
            if not picking:
                record.readiness_pct = 0.0
                record.estimated_pick_minutes = 0.0
                continue
            policy = record.execution_id.policy_id
            payload = picking._get_wave_candidate_payload(policy)
            record.readiness_pct = payload.get("readiness_pct", 0.0)
            record.estimated_pick_minutes = payload.get("estimated_pick_minutes", 0.0)


class WmsWaveTaskSet(models.Model):
    # Task set created from a wave when execution is translated into operational
    # work units.
    _name = "wms.wave.task.set"
    _description = "WMS Wave Task Set"
    _order = "create_date desc, id desc"

    name = fields.Char(required=True, default=lambda self: _("New"))
    suggestion_id = fields.Many2one("wms.wave.suggestion", required=True, ondelete="cascade", index=True)
    policy_id = fields.Many2one("wms.wave.policy", required=True, ondelete="restrict", index=True)
    warehouse_id = fields.Many2one("stock.warehouse", required=True, ondelete="restrict", index=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    state = fields.Selection(
        [("draft", "Draft"), ("planned", "Planned"), ("released", "Released"), ("done", "Done")],
        default="planned",
        required=True,
    )
    task_ids = fields.One2many("wms.wave.task", "task_set_id", string="Tasks")
    total_tasks = fields.Integer(compute="_compute_total_tasks", store=False)

    def _compute_total_tasks(self):
        # Count tasks for dashboards and simple list views.
        for record in self:
            record.total_tasks = len(record.task_ids)

    def unlink(self):
        # Keep deletion history for operational traceability.
        audit_model = self.env["wms.wave.audit.log"]
        deletion_logs = [
            {
                "policy_id": record.policy_id.id,
                "suggestion_id": record.suggestion_id.id,
                "action_type": "deleted",
                "detail": _("Deleted task set %(name)s.") % {"name": record.name},
                "reference_name": record.name,
            }
            for record in self
        ]
        result = super().unlink()
        if deletion_logs:
            audit_model.create_audit_entry(deletion_logs)
        return result


class WmsWaveTask(models.Model):
    # Individual operational task generated from a suggestion.
    _name = "wms.wave.task"
    _description = "WMS Wave Task"
    _order = "sequence, id"

    task_set_id = fields.Many2one("wms.wave.task.set", required=True, ondelete="cascade", index=True)
    sequence = fields.Integer(default=10)
    name = fields.Char(required=True)
    picking_id = fields.Many2one("stock.picking", required=True, ondelete="restrict", index=True)
    zone = fields.Char()
    estimated_pick_minutes = fields.Float()
    assigned_user_id = fields.Many2one("res.users", string="Assigned To")
    state = fields.Selection(
        [("planned", "Planned"), ("ready", "Ready"), ("done", "Done"), ("cancelled", "Cancelled")],
        default="planned",
        required=True,
    )
