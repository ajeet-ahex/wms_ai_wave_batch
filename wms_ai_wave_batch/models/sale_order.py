from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # This custom carrier selector is used by the wave logic when a sales order
    # does not yet have a fully populated delivery carrier record.
    x_wave_carrier_type = fields.Selection(
        [
            ("bluedart", "BlueDart"),
            ("delhivery", "Delhivery"),
            ("fedex", "FedEx"),
            ("dtdc", "DTDC"),
            ("localcold", "LocalCold"),
            ("safecarrier", "SafeCarrier"),
        ],
        string="Carrier Type",
        help="Select the carrier used for this quotation.",
        copy=False,
    )

    def write(self, vals):
        # Let the base sale order update happen first; the recompute marker is
        # only needed once the new values are safely stored.
        result = super().write(vals)
        # These fields influence downstream wave grouping, timing, and carrier
        # compatibility, so changes to any of them should trigger a refresh.
        tracked_fields = {"x_wave_carrier_type", "carrier_id", "commitment_date"}
        if tracked_fields & set(vals):
            # Recompute the policies linked to any stock pickings spawned from
            # this order. If no related pickings exist yet, there is nothing to
            # mark.
            related_pickings = self.mapped("order_line.move_ids.picking_id")
            policies = related_pickings._get_wave_policies_for_recompute() if related_pickings else self.env["wms.wave.policy"]
            if policies:
                # Translate the changed sales fields into human-readable reasons
                # so the audit log explains why the policy needs recomputation.
                reasons = []
                if "x_wave_carrier_type" in vals or "carrier_id" in vals:
                    reasons.append("quotation carrier changed")
                if "commitment_date" in vals:
                    reasons.append("quotation dispatch time changed")
                for reason in reasons:
                    policies._mark_recompute_needed(reason)
        return result
