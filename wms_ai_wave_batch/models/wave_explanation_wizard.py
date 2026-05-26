from odoo import _, fields, models


class WmsWaveExplanationWizard(models.TransientModel):
    _name = "wms.wave.explanation.wizard"
    _description = "Wave Explanation Wizard"

    # Read-only dialog used to present a generated explanation back to the user.
    suggestion_id = fields.Many2one("wms.wave.suggestion", required=True, ondelete="cascade", readonly=True)
    explanation = fields.Text(readonly=True)

    def action_close(self):
        # Simple close action because the wizard is informational only.
        return {"type": "ir.actions.act_window_close"}
