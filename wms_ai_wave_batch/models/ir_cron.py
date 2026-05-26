from odoo import _, api, models


class IrCron(models.Model):
    _inherit = "ir.cron"

    def _is_wms_wave_cron(self):
        # Identify only the scheduled actions managed by this addon so we do not
        # create noise for unrelated cron records.
        self.ensure_one()
        haystack = " ".join(
            part
            for part in [
                self.name or "",
                self.code or "",
            ]
            if part
        ).lower()
        return "wms_ai_wave_batch" in haystack or "cron_auto_generate_suggestions" in haystack or "cron_auto_generate_batch_suggestions" in haystack

    def _build_wms_wave_cron_detail(self, vals, before=None):
        # Convert the raw write payload into a compact audit sentence. This is
        # easier to read in chatter than the raw field dictionary.
        self.ensure_one()
        before = before or {}
        labels = {
            "name": "Name",
            "active": "Active",
            "code": "Code",
            "interval_number": "Interval",
            "interval_type": "Interval Type",
            "numbercall": "Number of Calls",
            "nextcall": "Next Call",
            "user_id": "Run as User",
        }
        bool_fields = {"active"}
        many2one_fields = {"user_id"}
        parts = []
        for field, label in labels.items():
            if field not in vals:
                continue
            value = vals[field]
            previous = before.get(field)
            if field in bool_fields:
                if bool(previous) == bool(value):
                    continue
                parts.append("%s set to %s" % (label, _("enabled") if value else _("disabled")))
            elif field in many2one_fields:
                previous_id = previous or False
                if previous_id == value:
                    continue
                display_name = self.env[self._fields[field].comodel_name].browse(value).display_name if value else _("n/a")
                parts.append("%s set to %s" % (label, display_name))
            else:
                if previous == value:
                    continue
                parts.append("%s set to %s" % (label, value))
        return "; ".join(parts)

    def write(self, vals):
        # Record the previous state before the write so the audit trail can show
        # what actually changed, not just which fields were touched.
        tracked_fields = {"name", "active", "code", "interval_number", "interval_type", "numbercall", "nextcall", "user_id"}
        tracked = bool(tracked_fields & set(vals))
        watched = self.filtered(lambda cron: cron._is_wms_wave_cron())
        before_records = (
            {
                record.id: {
                    "name": record.name,
                    "active": record.active,
                    "code": record.code,
                    "interval_number": record.interval_number,
                    "interval_type": record.interval_type,
                    "numbercall": record.numbercall,
                    "nextcall": record.nextcall,
                    "user_id": record.user_id.id if record.user_id else False,
                }
                for record in watched
            }
            if tracked
            else {}
        )
        result = super().write(vals)
        if tracked and watched and not self.env.context.get("wms_wave_skip_audit_log"):
            # Log one entry per affected cron so maintenance changes remain
            # traceable even when they happen in bulk.
            for record in watched:
                detail = record._build_wms_wave_cron_detail(vals, before_records.get(record.id))
                if detail:
                    self.env["wms.wave.audit.log"].create_audit_entry(
                        {
                            "action_type": "modified",
                            "detail": detail,
                            "reference_name": record.name,
                        }
                    )
        return result

    @api.model_create_multi
    def create(self, vals_list):
        # Newly created cron jobs should also appear in the audit stream when
        # they belong to this addon.
        records = super().create(vals_list)
        watched = records.filtered(lambda cron: cron._is_wms_wave_cron())
        if watched and not self.env.context.get("wms_wave_skip_audit_log"):
            self.env["wms.wave.audit.log"].create_audit_entry(
                [
                    {
                        "action_type": "created",
                        "detail": _("Created scheduled action %(name)s.") % {"name": record.name},
                        "reference_name": record.name,
                    }
                    for record in watched
                ]
            )
        return records

    def unlink(self):
        # Capture deletion messages before calling super() because the records
        # will no longer exist once the unlink completes.
        watched = self.filtered(lambda cron: cron._is_wms_wave_cron())
        audit_entries = [
            {
                "action_type": "deleted",
                "detail": _("Deleted scheduled action %(name)s.") % {"name": record.name},
                "reference_name": record.name,
            }
            for record in watched
        ]
        result = super().unlink()
        if audit_entries and not self.env.context.get("wms_wave_skip_audit_log"):
            self.env["wms.wave.audit.log"].create_audit_entry(audit_entries)
        return result
