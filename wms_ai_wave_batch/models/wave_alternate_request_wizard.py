from odoo import _, api, fields, models
from odoo.exceptions import UserError


class WmsWaveAlternateRequestWizard(models.TransientModel):
    _name = "wms.wave.alternate.request.wizard"
    _description = "Wave Alternate Request Wizard"

    # The wizard operates on one suggestion and asks the engine to re-run it
    # with a different grouping request.
    suggestion_id = fields.Many2one("wms.wave.suggestion", required=True, ondelete="cascade")
    prompt = fields.Char(
        required=True,
        string="Ask AI",
        help="Example: Show me a safer wave, Show me a faster wave, or Show me a smaller batch for one picker.",
    )
    scope_note = fields.Html(readonly=True, sanitize=False)

    @api.model
    def default_get(self, fields_list):
        # Show a short scope note only when the wizard is opened from a specific
        # suggestion, so the user understands the comparison context.
        values = super().default_get(fields_list)
        suggestion_id = values.get("suggestion_id")
        if suggestion_id:
            values.setdefault(
                "scope_note",
                (
                    "<div style='font-family:Segoe UI, sans-serif;color:#475569;'>"
                    "<div style='font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.02em;color:#334155;'>Scope</div>"
                    "<div>This compares one wave suggestion against an alternate grouping rule.</div>"
                    "</div>"
                ),
            )
        return values

    def action_submit(self):
        # Persist the alternate request on the suggestion, then trigger the
        # downstream simulation flow that interprets the prompt.
        self.ensure_one()
        if not self.prompt.strip():
            raise UserError(_("Enter a request before asking for an alternate wave."))
        if not self.suggestion_id:
            raise UserError(_("Select a suggestion before asking for an alternate wave."))
        self.suggestion_id.write({"alternate_request": self.prompt.strip()})
        self.suggestion_id.action_simulate_requested_alternate()
        return {
            "type": "ir.actions.act_window",
            "res_model": "wms.wave.suggestion",
            "view_mode": "form",
            "res_id": self.suggestion_id.id,
            "target": "current",
        }
