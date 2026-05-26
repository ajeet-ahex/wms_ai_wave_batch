from odoo import fields, models


class StockPickingBatch(models.Model):
    _inherit = "stock.picking.batch"

    # Links a batch back to the suggestion that produced it when the batch was
    # created by the AI workflow.
    x_wms_ai_suggestion_id = fields.Many2one(
        "wms.wave.suggestion",
        string="AI Suggestion",
        readonly=True,
        ondelete="set null",
        index=True,
    )
    x_wms_ai_created = fields.Boolean(
        string="Created by WMS AI",
        compute="_compute_x_wms_ai_created",
        search="_search_x_wms_ai_created",
        store=False,
    )

    def _compute_x_wms_ai_created(self):
        # Derive the boolean from suggestion records so the flag remains
        # accurate even if the batch is re-linked later.
        ai_batch_ids = set(
            self.env["wms.wave.suggestion"].search([("created_batch_id", "in", self.ids)]).mapped("created_batch_id").ids
        )
        for batch in self:
            batch.x_wms_ai_created = batch.id in ai_batch_ids

    def _search_x_wms_ai_created(self, operator, value):
        # Keep the field searchable without persisting a duplicate boolean.
        if operator not in ("=", "!="):
            return [("id", operator, value)]
        suggested_batches = self.env["wms.wave.suggestion"].search([("created_batch_id", "!=", False)]).mapped("created_batch_id").ids
        domain = [("id", "in", suggested_batches)] if value else [("id", "not in", suggested_batches)]
        if operator == "!=":
            domain = [("id", "not in", suggested_batches)] if value else [("id", "in", suggested_batches)]
        return domain
