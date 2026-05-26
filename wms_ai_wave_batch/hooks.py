from odoo import api, SUPERUSER_ID


def post_init_sync_role_groups(cr, registry):
    # Run once after installation so legacy users do not keep an outdated
    # supervisor role when they already belong to one of the newer admin groups.
    env = api.Environment(cr, SUPERUSER_ID, {})
    # Resolve the groups defensively: the hook should exit cleanly if XML IDs
    # are missing rather than breaking the installation flow.
    supervisor_group = env.ref("wms_ai_wave_batch.group_wms_ai_wave_supervisor", raise_if_not_found=False)
    admin_group = env.ref("wms_ai_wave_batch.group_wms_ai_wms_admin", raise_if_not_found=False)
    governance_group = env.ref("wms_ai_wave_batch.group_wms_ai_governance_admin", raise_if_not_found=False)
    if not supervisor_group or not admin_group or not governance_group:
        return

    # Find users that already have one of the newer higher-privilege groups.
    users = env["res.users"].search([
        "|",
        ("groups_id", "in", admin_group.id),
        ("groups_id", "in", governance_group.id),
    ])
    for user in users:
        # If the user still has the older supervisor group, strip it so the
        # role hierarchy remains consistent after installation.
        if supervisor_group in user.groups_id:
            user.write({"groups_id": [(3, supervisor_group.id)]})
