import json

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services.wave_engine import WaveSuggestionEngine


class WmsWavePolicyAlternateWizard(models.TransientModel):
    _name = "wms.wave.policy.alternate.wizard"
    _description = "Wave Policy Alternate Wizard"

    # The wizard compares the current policy against an alternate policy derived
    # from a prompt and shows what would change operationally.
    policy_id = fields.Many2one("wms.wave.policy", required=True, ondelete="cascade")
    prompt = fields.Char(
        required=True,
        string="Ask AI",
        help="Example: Show me a safer wave, faster wave, smaller batch for one picker, or optimize for SLA instead of travel.",
    )
    current_rules_summary = fields.Html(readonly=True, sanitize=False)
    suggested_rules_summary = fields.Html(readonly=True, sanitize=False)
    understood_changes_summary = fields.Html(readonly=True, sanitize=False)
    unsupported_feedback_summary = fields.Html(readonly=True, sanitize=False)
    expected_effect_summary = fields.Html(readonly=True, sanitize=False)
    current_suggestions_summary = fields.Html(readonly=True, sanitize=False)
    alternate_suggestions_summary = fields.Html(readonly=True, sanitize=False)
    scope_note = fields.Html(readonly=True, sanitize=False)
    affected_picking_ids = fields.One2many(
        "wms.wave.policy.alternate.wizard.line",
        "wizard_id",
        string="Affected Pickings",
        readonly=True,
    )

    @staticmethod
    def _default_policy_mode_from_context(context):
        # Use the caller's default mode when available, but fall back to wave.
        mode = (context or {}).get("default_policy_mode") or "wave"
        return mode if mode in ("wave", "batch") else "wave"

    @api.model
    def default_get(self, fields_list):
        # Prefer the explicit policy passed in the context; otherwise pick a
        # suitable approved policy for the current mode.
        values = super().default_get(fields_list)
        policy = self.env["wms.wave.policy"].browse(values.get("policy_id")) if values.get("policy_id") else False
        if policy:
            values.setdefault("scope_note", self._build_scope_note(policy.policy_mode))
            return values
        policy_mode = self._default_policy_mode_from_context(self.env.context)
        domain = [("policy_mode", "=", policy_mode), ("approval_status", "=", "approved")]
        policy = self.env["wms.wave.policy"].search(domain, limit=1, order="sequence desc, id desc")
        if not policy:
            policy = self.env["wms.wave.policy"].search([("policy_mode", "=", policy_mode)], limit=1, order="sequence desc, id desc")
        if policy:
            values["policy_id"] = policy.id
            values.setdefault("scope_note", self._build_scope_note(policy.policy_mode))
        return values

    def _build_scope_note(self, mode=None):
        # Keep the note short and contextual so the user knows whether they are
        # editing a wave or batch policy.
        mode = mode or self._default_policy_mode_from_context(self.env.context)
        if mode == "batch":
            return (
                "<div style='font-family:Segoe UI, sans-serif;color:#475569;'>"
                "<div style='font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.02em;color:#334155;'>Scope</div>"
                "<div>This compares an approved batch policy against an alternate grouping rule.</div>"
                "</div>"
            )
        return (
            "<div style='font-family:Segoe UI, sans-serif;color:#475569;'>"
            "<div style='font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.02em;color:#334155;'>Scope</div>"
            "<div>This compares an approved wave policy against an alternate grouping rule.</div>"
            "</div>"
        )

    def action_generate(self):
        # Build an alternate policy, run a side-by-side simulation, and then
        # discard the temporary copy so no draft record is left behind.
        self.ensure_one()
        prompt = (self.prompt or "").strip()
        if not prompt:
            raise UserError(_("Enter a request before asking for an alternate wave."))

        policy = self.policy_id
        if not policy:
            raise UserError(_("Select a policy before asking for an alternate wave."))
        interpretation = policy._build_alternate_policy_values(prompt)
        alternate_values = interpretation["values"]
        label = interpretation["label"]
        intent_type = interpretation.get("intent_type") or "generate_alternate"
        alternate = policy.copy(
            {
                "name": "%s (%s)" % (policy.name, label),
                "approval_status": "draft",
                "active": False,
                **alternate_values,
            }
        )
        try:
            # Compare both policies against the exact same pickings so the
            # resulting delta isolates the effect of the alternate rules.
            pickings = policy._get_eligible_pickings()
            if not pickings:
                raise UserError(_("No eligible pickings were found for this policy."))
            base_engine = WaveSuggestionEngine(self.env, policy)
            alternate_engine = WaveSuggestionEngine(self.env, alternate)
            base_suggestions = base_engine.generate(pickings=pickings)
            alternate_suggestions = alternate_engine.generate(pickings=pickings)
            line_vals = policy._build_alternate_picking_impacts(base_suggestions, alternate_suggestions, pickings, alternate)
            self.write(
                {
                    "expected_effect_summary": policy._build_alternate_intent_summary(
                        prompt,
                        intent_type,
                        label,
                        alternate_values,
                        base_suggestions,
                        alternate_suggestions,
                        impacted_count=len(line_vals),
                    ),
                }
            )
        finally:
            # Remove the temporary alternate policy no matter how the comparison
            # ended so the wizard remains side-effect free.
            alternate.unlink()
        return {
            "type": "ir.actions.act_window",
            "name": _("Policy What-If Simulation"),
            "res_model": "wms.wave.policy.alternate.wizard",
            "view_mode": "form",
            "res_id": self.id,
            "target": "new",
        }


class WmsWavePolicyAlternateWizardLine(models.TransientModel):
    _name = "wms.wave.policy.alternate.wizard.line"
    _description = "Wave Policy Alternate Wizard Line"
    _order = "change_type, picking_id"

    wizard_id = fields.Many2one("wms.wave.policy.alternate.wizard", required=True, ondelete="cascade")
    picking_id = fields.Many2one("stock.picking", required=True, ondelete="cascade")
    change_type = fields.Selection(
        [
            ("excluded", "Excluded"),
            ("moved", "Moved"),
            ("included", "Included"),
            ("unchanged", "Unchanged"),
        ],
        required=True,
        readonly=True,
    )
    base_group = fields.Char(readonly=True)
    alternate_group = fields.Char(readonly=True)
    reason = fields.Text(readonly=True)
