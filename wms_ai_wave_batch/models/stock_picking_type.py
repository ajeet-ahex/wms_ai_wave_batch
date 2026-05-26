from odoo import fields, models
from odoo.fields import Domain


class StockPickingType(models.Model):
    _inherit = "stock.picking.type"

    def _compute_picking_count(self):
        # Reuse the standard picking count computation, then refine the
        # outgoing counters so they exclude batches and focus on release-ready
        # pickings.
        super()._compute_picking_count()
        outgoing_types = self.filtered(lambda record: record.code == "outgoing")
        if not outgoing_types:
            return

        # Each entry maps a standard smart-button counter field to the domain
        # that defines which pickings should be counted.
        domains = {
            "count_picking_draft": [("state", "=", "draft")],
            "count_picking_ready": [("state", "=", "assigned")],
            "count_picking": [("state", "in", ("assigned", "waiting", "confirmed"))],
            "count_picking_waiting": [("state", "in", ("confirmed", "waiting"))],
            "count_picking_late": [
                ("state", "in", ("assigned", "waiting", "confirmed")),
                "|",
                ("scheduled_date", "<", fields.Date.today()),
                ("has_deadline_issue", "=", True),
            ],
            "count_picking_backorders": [
                ("backorder_id", "!=", False),
                ("state", "in", ("confirmed", "assigned", "waiting")),
            ],
        }

        for field_name, domain in domains.items():
            # `_read_group` is used here because it is much cheaper than loading
            # all pickings when we only need counts.
            grouped = self.env["stock.picking"]._read_group(
                Domain.AND(
                    [
                        domain,
                        [("state", "not in", ("done", "cancel"))],
                        [("picking_type_id", "in", outgoing_types.ids)],
                        [("batch_id", "=", False)],
                    ]
                ),
                ["picking_type_id"],
                ["__count"],
            )
            counts = {picking_type.id: count for picking_type, count in grouped}
            for record in outgoing_types:
                record[field_name] = counts.get(record.id, 0)

    def get_stock_picking_action_picking_type(self):
        # Outgoing pickings should open without AI-created batches mixed into
        # the default release view.
        action = super().get_stock_picking_action_picking_type()
        if self and self.code == "outgoing":
            action["domain"] = Domain.AND([action.get("domain") or [], [("batch_id", "=", False)]])
        return action
