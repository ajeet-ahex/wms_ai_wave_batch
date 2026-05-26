from odoo import fields, models


class WmsAiPromptTemplate(models.Model):
    # Stores reusable prompt text snippets for the AI-backed policy and
    # explanation workflows.
    _name = "wms.ai.prompt.template"
    _description = "WMS AI Prompt Template"
    _order = "template_type, name"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    template_type = fields.Selection(
        [
            ("wave_policy", "Wave Policy Builder"),
            ("batch_policy", "Batch Policy Builder"),
            ("what_if", "What-If Simulation"),
            ("explanation", "AI Explanation"),
        ],
        required=True,
        default="wave_policy",
    )
    prompt_text = fields.Text(required=True)
    notes = fields.Text()
