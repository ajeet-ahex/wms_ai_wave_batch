from odoo import api, fields, models


class WmsAiUserRoleWizard(models.TransientModel):
    _name = "wms.ai.user.role.wizard"
    _description = "WMS AI User Role Wizard"

    # This wizard only edits a single target user at a time.
    user_id = fields.Many2one("res.users", required=True, readonly=True)
    # Mirrors the user role selector so admins can switch roles in one dialog.
    role = fields.Selection(
        [
            ("wms_warehouse_user", "Warehouse User"),
            ("wms_wave_supervisor", "Warehouse Supervisor"),
            ("wms_wms_admin", "WMS Admin"),
            ("wms_governance_admin", "AI Governance / System Admin"),
        ],
        required=True,
        default="wms_warehouse_user",
    )

    @api.model
    def default_get(self, fields_list):
        # Pre-fill the wizard from the selected user so administrators can see
        # the current state before making a change.
        values = super().default_get(fields_list)
        user = self.env["res.users"].browse(self.env.context.get("default_user_id"))
        if user:
            values["user_id"] = user.id
            if user._has_group("wms_ai_wave_batch.group_wms_ai_governance_admin"):
                values["role"] = "wms_governance_admin"
            elif user._has_group("wms_ai_wave_batch.group_wms_ai_wms_admin"):
                values["role"] = "wms_wms_admin"
            elif user._has_group("wms_ai_wave_batch.group_wms_ai_wave_supervisor"):
                values["role"] = "wms_wave_supervisor"
            elif user._has_group("wms_ai_wave_batch.group_wms_ai_warehouse_user"):
                values["role"] = "wms_warehouse_user"
        return values

    def action_apply_role(self):
        # Delegate the actual group mutation back to the user model helper.
        self.ensure_one()
        self.user_id._wms_apply_role(self.role)
        return {"type": "ir.actions.act_window_close"}
