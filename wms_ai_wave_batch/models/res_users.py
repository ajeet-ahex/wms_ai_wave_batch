from odoo import api, fields, models


class ResUsers(models.Model):
    _inherit = "res.users"

    # Extend the base role selector with the WMS-specific privilege levels used
    # by the addon views and security rules.
    role = fields.Selection(
        selection_add=[
            ("wms_warehouse_user", "Warehouse User"),
            ("wms_wave_supervisor", "Warehouse Supervisor"),
            ("wms_wms_admin", "WMS Admin"),
            ("wms_governance_admin", "AI Governance / System Admin"),
        ],
        ondelete={
            "wms_warehouse_user": "set null",
            "wms_wave_supervisor": "set null",
            "wms_wms_admin": "set null",
            "wms_governance_admin": "set null",
        },
    )

    def _wms_role_group_records(self):
        # Build lightweight group recordsets so we can add/remove group links in
        # a single assignment without mutating the underlying XML records.
        return {
            "wms_warehouse_user": self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_warehouse_user")),
            "wms_wave_supervisor": self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_wave_supervisor")),
            "wms_wms_admin": self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_wms_admin")),
            "wms_governance_admin": self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_governance_admin")),
        }

    def _wms_non_role_groups(self):
        # These groups are preserved while switching WMS-specific roles so the
        # user keeps their general access level.
        return (
            self.env["res.groups"].new(origin=self.env.ref("base.group_user"))
            + self.env["res.groups"].new(origin=self.env.ref("base.group_system"))
            + self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_warehouse_user"))
            + self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_wave_supervisor"))
            + self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_wms_admin"))
            + self.env["res.groups"].new(origin=self.env.ref("wms_ai_wave_batch.group_wms_ai_governance_admin"))
        )

    def _wms_role_to_group(self, role):
        # Map the role enum back to the corresponding security group XML ID.
        return {
            "wms_warehouse_user": self.env.ref("wms_ai_wave_batch.group_wms_ai_warehouse_user"),
            "wms_wave_supervisor": self.env.ref("wms_ai_wave_batch.group_wms_ai_wave_supervisor"),
            "wms_wms_admin": self.env.ref("wms_ai_wave_batch.group_wms_ai_wms_admin"),
            "wms_governance_admin": self.env.ref("wms_ai_wave_batch.group_wms_ai_governance_admin"),
        }.get(role)

    def _wms_apply_role(self, role):
        self.ensure_one()
        target_group = self._wms_role_to_group(role)
        if not target_group:
            return False
        # Remove the other WMS role groups, then attach the newly selected one.
        role_groups = self._wms_role_group_records()
        non_role_groups = self._wms_non_role_groups()
        self.group_ids = (self.group_ids - non_role_groups) + role_groups[role]
        return True

    @api.depends("group_ids")
    def _compute_role(self):
        # Keep the display role aligned with the actual security groups.
        super()._compute_role()
        for user in self:
            if user._has_group("wms_ai_wave_batch.group_wms_ai_governance_admin"):
                user.role = "wms_governance_admin"
            elif user._has_group("wms_ai_wave_batch.group_wms_ai_wms_admin"):
                user.role = "wms_wms_admin"
            elif user._has_group("wms_ai_wave_batch.group_wms_ai_wave_supervisor"):
                user.role = "wms_wave_supervisor"
            elif user._has_group("wms_ai_wave_batch.group_wms_ai_warehouse_user"):
                user.role = "wms_warehouse_user"

    @api.onchange("role")
    def _onchange_role(self):
        # When the role selector changes in the UI, immediately sync the group
        # membership so the preview reflects the eventual security state.
        for user in self:
            if user.role in ("group_user", "group_system"):
                super(ResUsers, user)._onchange_role()
            else:
                user._wms_apply_role(user.role)

    def action_open_wms_roles_wizard(self):
        # Open the dedicated role wizard instead of editing group_ids directly
        # from the user form.
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "WMS Roles",
            "res_model": "wms.ai.user.role.wizard",
            "view_mode": "form",
            "view_id": self.env.ref("wms_ai_wave_batch.view_wms_ai_user_role_wizard_form").id,
            "target": "new",
            "context": {"default_user_id": self.id},
        }
