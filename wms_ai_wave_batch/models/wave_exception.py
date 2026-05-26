from odoo import _, api, fields, models


class WmsWaveException(models.Model):
    _name = "wms.wave.exception"
    _description = "WMS Wave Exception"
    _order = "detected_at desc, id desc"

    # Exceptions are tied to a specific picking and explain why the policy or
    # engine excluded it from the wave.
    picking_id = fields.Many2one("stock.picking", string="Picking / Order", required=True, index=True, ondelete="cascade")
    exception_type = fields.Selection(
        [
            ("blocked", "Blocked"),
            ("low_readiness", "Low Readiness"),
            ("qc_hold", "QC Hold"),
            ("replenishment_pending", "Pending Replenishment"),
            ("replenishment_blocked", "Replenishment Blocked"),
            ("fragmented_stock", "Fragmented Stock"),
        ],
        required=True,
        index=True,
    )
    reason = fields.Text(required=True)
    severity = fields.Selection(
        [("low", "Low"), ("medium", "Medium"), ("high", "High")],
        default="medium",
        required=True,
        index=True,
    )
    status = fields.Selection(
        [("open", "Open"), ("reviewed", "Reviewed"), ("resolved", "Resolved"), ("waived", "Waived")],
        default="open",
        required=True,
        index=True,
    )
    detected_at = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True, index=True)
    resolved_by = fields.Many2one("res.users", readonly=True)
    resolved_at = fields.Datetime(readonly=True)

    _sql_constraints = [
        (
            "wms_wave_exception_unique_open",
            "unique(picking_id, exception_type, status)",
            "Only one open exception of the same type can exist per picking and status.",
        )
    ]

    def action_mark_reviewed(self):
        # Mark as seen by an operator, but keep it unresolved.
        self.write({"status": "reviewed", "resolved_by": False, "resolved_at": False})
        return True

    def action_mark_resolved(self):
        # Resolution captures both the user and the timestamp for auditability.
        self.write(
            {
                "status": "resolved",
                "resolved_by": self.env.user.id,
                "resolved_at": fields.Datetime.now(),
            }
        )
        return True

    def action_mark_waived(self):
        # Waived means the exception is intentionally ignored for release.
        self.write(
            {
                "status": "waived",
                "resolved_by": self.env.user.id,
                "resolved_at": fields.Datetime.now(),
            }
        )
        return True

    @api.model
    def create_or_update_exception(self, picking, exception_type, reason, severity="medium"):
        # Reuse an open/reviewed exception if one already exists for the same
        # picking and exception type.
        if not picking:
            return self.browse()
        existing = self.search(
            [
                ("picking_id", "=", picking.id),
                ("exception_type", "=", exception_type),
                ("status", "in", ["open", "reviewed"]),
            ],
            limit=1,
            order="id desc",
        )
        values = {
            "picking_id": picking.id,
            "exception_type": exception_type,
            "reason": reason,
            "severity": severity,
            "status": "open",
            "detected_at": fields.Datetime.now(),
            "resolved_by": False,
            "resolved_at": False,
        }
        if existing:
            existing.write(values)
            return existing
        return self.create(values)

    @api.model
    def build_exception_from_payload(self, policy, picking, payload):
        # Evaluate hard policy rules in order of severity so the most important
        # blocking reason wins.
        if not policy or not picking or not payload:
            return self.browse()
        exception_type = False
        reason = False
        severity = "medium"
        if payload.get("readiness_pct", 0.0) < policy.min_stock_ready_pct and (
            policy.policy_mode == "batch" or not policy.allow_partial_ready
        ):
            exception_type = "low_readiness"
            reason = _(
                "Readiness is %(actual).2f%%, below the policy minimum of %(required).2f%%."
            ) % {
                "actual": payload.get("readiness_pct", 0.0),
                "required": policy.min_stock_ready_pct,
            }
            severity = "high"
        elif policy.exclude_blocked and payload.get("blocked"):
            exception_type = "blocked"
            reason = _("This picking is blocked by the current policy readiness rules.")
            severity = "high"
        elif policy.exclude_qc_hold and payload.get("qc_hold"):
            exception_type = "qc_hold"
            reason = _("This picking is on QC / approval hold and is excluded by policy.")
            severity = "medium"
        elif payload.get("replenishment_readiness_state") == "blocked":
            exception_type = "replenishment_blocked"
            reason = _("This picking is blocked by replenishment readiness and should be replenished before wave release.")
            severity = "high"
        elif payload.get("replenishment_readiness_state") == "risk":
            exception_type = "fragmented_stock"
            reason = _("This picking is at risk because stock is fragmented across multiple bins and needs consolidation before wave release.")
            severity = "medium"
        elif payload.get("replenishment_pending") and not policy.include_after_replenishment:
            exception_type = "replenishment_pending"
            reason = _("This picking is waiting for replenishment and is excluded by policy.")
            severity = "medium"
        if not exception_type:
            return self.browse()
        return self.create_or_update_exception(picking, exception_type, reason, severity)
