from odoo import _, api, fields, models
from odoo.exceptions import UserError


class StockPicking(models.Model):
    _inherit = "stock.picking"

    # Extra classification fields used by the wave engine to decide whether
    # pickings can be grouped together safely.
    x_wave_temp_class = fields.Selection(
        [
            ("ambient", "Ambient"),
            ("chilled", "Chilled"),
            ("frozen", "Frozen"),
            ("hazmat", "Hazmat"),
        ],
        string="Wave Temperature Class",
        default="ambient",
    )
    x_wave_shipping_method = fields.Selection(
        [
            ("standard", "Standard"),
            ("express", "Express"),
            ("same_day", "Same Day"),
            ("pickup", "Pickup"),
            ("inbound", "Inbound"),
            ("internal", "Internal"),
        ],
        string="Wave Shipping Method",
    )
    x_wave_order_type = fields.Selection(
        [
            ("b2c", "B2C"),
            ("b2b", "B2B"),
            ("marketplace", "Marketplace"),
            ("internal_transfer", "Internal Transfer"),
        ],
        string="Wave Order Type",
    )
    x_wave_packaging_profile = fields.Selection(
        [
            ("small_parcel", "Small Parcel"),
            ("carton", "Carton"),
            ("pallet", "Pallet"),
            ("bulk", "Bulk"),
            ("crate", "Crate"),
            ("heavy_duty", "Heavy Duty"),
            ("standard", "Standard"),
        ],
        string="Wave Packaging Profile",
    )
    x_wave_customer_sla_class = fields.Selection(
        [
            ("standard", "Standard"),
            ("priority", "Priority"),
            ("same_day", "Same Day"),
        ],
        string="Wave Customer SLA Class",
    )
    x_wave_hazard_category = fields.Selection(
        [
            ("none", "None"),
            ("hazmat", "Hazmat"),
        ],
        string="Wave Hazard Category",
        default="none",
    )
    x_wave_dedicated_handling_required = fields.Boolean(string="Dedicated Handling Required")
    x_wave_qc_hold = fields.Boolean(string="QC / Approval Hold")
    x_wave_replenishment_pending = fields.Boolean(
        string="Pending Replenishment",
        compute="_compute_wave_replenishment_pending",
        store=True,
        readonly=True,
    )
    x_wave_primary_zone = fields.Char(string="Primary Picking Zone", compute="_compute_wave_location_tags", store=True)
    x_wave_aisle_tags = fields.Char(string="Aisle Tags", compute="_compute_wave_location_tags", store=True)
    x_wave_route_key = fields.Char(string="Wave Route Key")
    x_wave_suggestion_line_ids = fields.One2many("wms.wave.suggestion.line", "picking_id", string="Wave Suggestions")

    @api.depends("move_ids.location_id", "move_ids.location_id.complete_name")
    def _compute_wave_location_tags(self):
        # Derive a primary zone and a compact aisle summary from the move
        # locations so they can participate in the compatibility score.
        for picking in self:
            locations = picking.move_ids.filtered(lambda move: move.state != "cancel").mapped("location_id")
            zone_names = []
            aisle_names = []
            for location in locations:
                parts = [part.strip() for part in (location.complete_name or location.display_name or "").split("/") if part.strip()]
                if len(parts) >= 2:
                    zone_names.append(parts[-2])
                if parts:
                    aisle_names.append(parts[-1])
            picking.x_wave_primary_zone = zone_names[0] if zone_names else False
            picking.x_wave_aisle_tags = ", ".join(sorted(set(aisle_names))[:6]) if aisle_names else False

    @api.depends("move_ids.state", "move_ids.product_uom_qty", "move_ids.quantity", "move_ids.location_id.usage")
    def _compute_wave_replenishment_pending(self):
        # Mark the picking when stock or replenishment conditions block release.
        for picking in self:
            pending = False
            replenishment_state = picking.x_replenishment_readiness_state if "x_replenishment_readiness_state" in picking._fields else False
            if replenishment_state in ("blocked", "risk"):
                pending = True
            available_by_product = picking._get_warehouse_available_by_product()
            for product_id, demand_qty in picking._get_warehouse_demand_by_product().items():
                available_qty = available_by_product.get(product_id, 0.0)
                if demand_qty > available_qty:
                    pending = True
                    break
            picking.x_wave_replenishment_pending = pending

    def _get_warehouse_available_by_product(self):
        # Read warehouse quants and calculate available stock per product.
        self.ensure_one()
        warehouse = self.picking_type_id.warehouse_id
        if not warehouse or not warehouse.lot_stock_id:
            return {}
        product_ids = self.move_ids.filtered(lambda move: move.state not in ("cancel", "done")).mapped("product_id").ids
        if not product_ids:
            return {}
        quant_data = self.env["stock.quant"].read_group(
            [
                ("company_id", "=", self.company_id.id),
                ("location_id", "child_of", warehouse.lot_stock_id.id),
                ("product_id", "in", product_ids),
            ],
            ["product_id", "quantity:sum", "reserved_quantity:sum"],
            ["product_id"],
        )
        available_by_product = {}
        for row in quant_data:
            product = row.get("product_id")
            if not product:
                continue
            available = float(row.get("quantity", 0.0)) - float(row.get("reserved_quantity", 0.0))
            available_by_product[product[0]] = max(available, 0.0)
        return available_by_product

    def _get_warehouse_demand_by_product(self):
        # Aggregate demand in the product's own UoM so readiness math stays
        # consistent.
        self.ensure_one()
        demand_by_product = {}
        for move in self.move_ids.filtered(lambda move: move.state not in ("cancel", "done")):
            if not move.product_id:
                continue
            demand_by_product[move.product_id.id] = demand_by_product.get(move.product_id.id, 0.0) + self._convert_move_qty_to_product_uom(move)
        return demand_by_product

    def _convert_move_qty_to_product_uom(self, move):
        # Normalize move quantities before adding them into readiness totals.
        self.ensure_one()
        if not move.product_id:
            return move.product_uom_qty or 0.0
        move_uom = move.product_uom or move.product_id.uom_id
        product_uom = move.product_id.uom_id
        quantity = move.product_uom_qty or 0.0
        if move_uom and product_uom and move_uom != product_uom:
            return move_uom._compute_quantity(quantity, product_uom, rounding_method="HALF-UP")
        return quantity

    def _get_warehouse_readiness_pct(self):
        # Readiness is the proportion of demanded quantity that is immediately
        # available in the warehouse.
        self.ensure_one()
        available_by_product = self._get_warehouse_available_by_product()
        demand_by_product = self._get_warehouse_demand_by_product()
        total_demand = sum(demand_by_product.values())
        total_available = sum(min(demand_qty, available_by_product.get(product_id, 0.0)) for product_id, demand_qty in demand_by_product.items())
        return min((total_available / total_demand) * 100.0, 100.0) if total_demand else 0.0

    def _get_wave_candidate_payload(self, policy):
        # Build the normalized payload consumed by the clustering engine.
        self.ensure_one()
        readiness = self._get_warehouse_readiness_pct()
        replenishment_state = self.x_replenishment_readiness_state if "x_replenishment_readiness_state" in self._fields else False
        locations = self.move_ids.filtered(lambda move: move.state != "cancel").mapped("location_id")
        zone_codes = set(filter(None, [self.x_wave_primary_zone] + [loc.display_name for loc in locations[:2]]))
        aisle_codes = set(filter(None, [item.strip() for item in (self.x_wave_aisle_tags or "").split(",") if item.strip()]))
        bin_codes = set(filter(None, locations.mapped("display_name")))
        location_paths = set(filter(None, locations.mapped("complete_name")))
        sku_ids = set(self.move_ids.filtered(lambda move: move.state != "cancel").mapped("product_id").ids)
        dispatch_deadline = self.x_ai_dispatch_cutoff or self.x_ai_sla_deadline or self.date_deadline or self.scheduled_date
        deadline_hours = None
        if dispatch_deadline:
            delta = fields.Datetime.to_datetime(dispatch_deadline) - fields.Datetime.now()
            deadline_hours = delta.total_seconds() / 3600.0
        line_count = len(self.move_ids.filtered(lambda move: move.state != "cancel"))
        total_weight = sum((move.product_id.weight or 0.0) * (move.product_uom_qty or 0.0) for move in self.move_ids if move.state != "cancel")
        total_volume = sum((move.product_id.volume or 0.0) * (move.product_uom_qty or 0.0) for move in self.move_ids if move.state != "cancel")
        special_penalty = 5.0 if self.x_wave_temp_class in ("frozen", "hazmat") else 0.0
        estimated_pick_minutes = policy.base_pick_overhead_minutes + (line_count * policy.avg_seconds_per_line / 60.0) + (len(zone_codes) * policy.avg_zone_switch_penalty) + special_penalty
        sale_order = self.sale_id if "sale_id" in self._fields else False
        carrier_choice = False
        if sale_order and "x_wave_carrier_type" in sale_order._fields:
            carrier_choice = sale_order.x_wave_carrier_type or False
            if carrier_choice:
                carrier = dict(sale_order._fields["x_wave_carrier_type"].selection).get(carrier_choice, carrier_choice)
            else:
                carrier = False
        else:
            carrier = False
        if not carrier and "carrier_id" in self._fields and self.carrier_id:
            carrier = self.carrier_id.display_name
        shipping_method = self.x_wave_shipping_method or carrier or self._infer_wave_shipping_method()
        order_type = self.x_wave_order_type or self._infer_wave_order_type()
        packaging_profile = self.x_wave_packaging_profile or self._infer_wave_packaging_profile()
        customer_sla_class = self.x_wave_customer_sla_class or self._infer_wave_customer_sla_class(deadline_hours)
        hazard_category = self.x_wave_hazard_category or ("hazmat" if self.x_wave_temp_class == "hazmat" else "none")
        return {
            "id": self.id,
            "name": self.name,
            "priority_score": self.x_ai_priority_score or 0.0,
            "readiness_pct": round(readiness, 2),
            "zone_codes": zone_codes,
            "aisle_codes": aisle_codes,
            "bin_codes": bin_codes,
            "location_paths": location_paths,
            "sku_ids": sku_ids,
            "dispatch_deadline_hours": deadline_hours,
            "dispatch_deadline": dispatch_deadline,
            "line_count": line_count,
            "sku_count": len(sku_ids),
            "carrier_key": carrier,
            "shipping_method": shipping_method,
            "route_key": self.x_wave_route_key or (self.origin or self.partner_id.zip or ""),
            "order_type": order_type,
            "packaging_profile": packaging_profile,
            "customer_sla_class": customer_sla_class,
            "hazard_category": hazard_category,
            "dedicated_handling_required": bool(self.x_wave_dedicated_handling_required),
            "qc_hold": bool(self.x_wave_qc_hold),
            "replenishment_readiness_state": replenishment_state,
            "replenishment_pending": bool(self.x_wave_replenishment_pending) or replenishment_state in ("blocked", "risk"),
            "temp_class": self.x_wave_temp_class,
            "estimated_pick_minutes": round(estimated_pick_minutes, 2),
            "weight": round(total_weight, 2),
            "volume": round(total_volume, 4),
            "oversized": bool(total_weight > 50 or total_volume > 1.0),
            "blocked": readiness < policy.min_stock_ready_pct or replenishment_state == "blocked",
            "picking_type_id": self.picking_type_id.id,
        }

    def _infer_wave_shipping_method(self):
        # Try carrier, delivery type, and picking type in that order.
        self.ensure_one()
        if "carrier_id" in self._fields and self.carrier_id:
            carrier_name = (self.carrier_id.display_name or "").lower()
            if "same" in carrier_name and "day" in carrier_name:
                return "same_day"
            if "express" in carrier_name or "priority" in carrier_name:
                return "express"
            if "pickup" in carrier_name or "collect" in carrier_name:
                return "pickup"
            return "standard"
        if "delivery_type" in self._fields and self.delivery_type:
            delivery_type = str(self.delivery_type).lower()
            if "same" in delivery_type and "day" in delivery_type:
                return "same_day"
            if "express" in delivery_type:
                return "express"
            if "pickup" in delivery_type or "collect" in delivery_type:
                return "pickup"
            return "standard"
        if self.picking_type_id.code == "incoming":
            return "inbound"
        if self.picking_type_id.code == "internal":
            return "internal"
        return "standard"

    def _infer_wave_order_type(self):
        # Infer B2B, B2C, or marketplace style from the available text clues.
        self.ensure_one()
        if self.picking_type_id.code == "internal":
            return "internal_transfer"
        tag_texts = self._collect_wave_order_type_labels()
        if any(any(keyword in text for keyword in ("marketplace", "amazon", "flipkart", "shopify", "etsy")) for text in tag_texts):
            return "marketplace"
        if any("b2b" in text or "wholesale" in text or "corporate" in text for text in tag_texts):
            return "b2b"
        if any("b2c" in text or "retail" in text or "consumer" in text for text in tag_texts):
            return "b2c"
        if self.partner_id.is_company:
            return "b2b"
        return "b2c"

    def _collect_wave_order_type_labels(self):
        # Gather all free-text hints that might describe the customer/order type.
        self.ensure_one()
        texts = {
            (self.origin or "").lower(),
            (self.partner_id.name or "").lower(),
        }
        sale_order = self.sale_id if "sale_id" in self._fields else False
        if sale_order:
            texts.update(
                {
                    (sale_order.origin or "").lower(),
                    (sale_order.client_order_ref or "").lower(),
                    (sale_order.name or "").lower(),
                }
            )
            if "tag_ids" in sale_order._fields:
                texts.update((tag.name or "").lower() for tag in sale_order.tag_ids)
        if "category_id" in self.partner_id._fields:
            texts.update((tag.name or "").lower() for tag in self.partner_id.category_id)
        return {text for text in texts if text}

    def _infer_wave_packaging_profile(self):
        # Convert package names into a compact packaging profile used by the
        # score and compatibility rules.
        self.ensure_one()
        package_names = []
        if "move_line_ids" in self._fields:
            package_names = self.move_line_ids.mapped("result_package_id.package_type_id.name")
        package_names = [(name or "").lower() for name in package_names if name]
        if any("small" in name or "parcel" in name or "envelope" in name or "satchel" in name for name in package_names):
            return "small_parcel"
        if any("carton" in name or "box" in name for name in package_names):
            return "carton"
        if any("pallet" in name for name in package_names):
            return "pallet"
        if any("bulk" in name for name in package_names):
            return "bulk"
        if any("crate" in name for name in package_names):
            return "crate"
        if self.weight_bulk >= 25 if "weight_bulk" in self._fields else False:
            return "heavy_duty"
        return "standard"

    def _infer_wave_customer_sla_class(self, deadline_hours=None):
        # Estimate the SLA class from timing pressure or priority score.
        self.ensure_one()
        if deadline_hours is not None:
            if deadline_hours <= 8.0:
                return "same_day"
            if deadline_hours <= 24.0:
                return "priority"
        priority_score = self.x_ai_priority_score or 0.0
        if priority_score >= 85.0:
            return "priority"
        return "standard"

    def action_open_wave_suggestions(self):
        # Open the suggestion list filtered to this picking.
        self.ensure_one()
        action = self.env["ir.actions.actions"]._for_xml_id("wms_ai_wave_batch.action_wms_wave_suggestion")
        action["domain"] = [("line_ids.picking_id", "=", self.id)]
        return action

    def action_generate_wave_from_record(self):
        # Generate a fresh set of wave suggestions for the current warehouse.
        pickings = self
        if not pickings:
            active_ids = self.env.context.get("active_ids") or []
            pickings = self.browse(active_ids)
        if not pickings:
            raise UserError(_("Select at least one picking before generating a wave."))
        warehouses = pickings.mapped("picking_type_id.warehouse_id").filtered(lambda warehouse: warehouse)
        if len(warehouses) > 1:
            raise UserError(_("Select pickings from a single warehouse before generating a wave."))
        warehouse = warehouses[:1] if warehouses else pickings[:1].picking_type_id.warehouse_id
        policy = self._get_wave_policy_for_warehouse(warehouse)
        if not policy:
            raise UserError(_("No approved wave policy exists for this warehouse."))
        created = policy.with_context(wave_warehouse_ids=[warehouse.id]).generate_suggestions("wave")
        action = self.env["ir.actions.actions"]._for_xml_id("wms_ai_wave_batch.action_wms_wave_only_suggestion")
        action["domain"] = [("id", "in", created.ids), ("suggestion_type", "=", "wave")]
        return action

    def _get_wave_policy_for_warehouse(self, warehouse):
        # Prefer a warehouse-specific approved policy, then fall back to a
        # company-wide approved policy for the same mode.
        policy_model = self.env["wms.wave.policy"]
        exact_policy = policy_model.search(
            [
                ("warehouse_id", "=", warehouse.id),
                ("approval_status", "=", "approved"),
                ("active", "=", True),
                ("policy_mode", "=", "wave"),
            ],
            order="sequence asc, id asc",
            limit=1,
        )
        if exact_policy:
            return exact_policy
        fallback_policy = policy_model.search(
            [
                ("company_id", "=", warehouse.company_id.id),
                ("approval_status", "=", "approved"),
                ("active", "=", True),
                ("policy_mode", "=", "wave"),
            ],
            order="sequence asc, id asc",
            limit=1,
        )
        return fallback_policy

    def _get_wave_policies_for_recompute(self):
        # Find all approved policies that could be affected by these pickings.
        warehouses = self.mapped("picking_type_id.warehouse_id").filtered(lambda warehouse: warehouse)
        if not warehouses:
            return self.env["wms.wave.policy"]
        return self.env["wms.wave.policy"].search(
            [
                ("warehouse_id", "in", warehouses.ids),
                ("approval_status", "=", "approved"),
                ("active", "=", True),
            ]
        )

    @api.model_create_multi
    def create(self, vals_list):
        # New pickings may immediately affect policy eligibility, so mark the
        # impacted policies for recomputation after create.
        records = super().create(vals_list)
        policies = records._get_wave_policies_for_recompute()
        if policies:
            policies._mark_recompute_needed("new pickings were created in this warehouse")
            if not self.env.context.get("wms_wave_skip_audit_log"):
                created_names = ", ".join(records.mapped("name")[:8])
                for policy in policies:
                    policy._log_policy_action(
                        "modified",
                        detail=_("Pickings created in this warehouse: %s. Recompute required.") % (created_names or _("n/a")),
                    )
        return records

    def write(self, vals):
        # Recompute policies when fields that affect grouping or dispatch change.
        result = super().write(vals)
        if {"x_ai_priority_score", "scheduled_date", "date_deadline", "state", "batch_id"} & set(vals):
            reasons = []
            if "x_ai_priority_score" in vals:
                reasons.append("picking priority scores changed")
            if {"scheduled_date", "date_deadline"} & set(vals):
                reasons.append("dispatch timing changed")
            if "state" in vals:
                reasons.append("picking state changed")
            if "batch_id" in vals:
                reasons.append("batch assignment changed")
            policies = self._get_wave_policies_for_recompute()
            for reason in reasons:
                policies._mark_recompute_needed(reason)
            if policies and not self.env.context.get("wms_wave_skip_audit_log"):
                detail_bits = []
                if "x_ai_priority_score" in vals:
                    detail_bits.append(_("Priority score changed"))
                if {"scheduled_date", "date_deadline"} & set(vals):
                    detail_bits.append(_("Dispatch timing changed"))
                if "state" in vals:
                    detail_bits.append(_("Picking state changed"))
                if "batch_id" in vals:
                    detail_bits.append(_("Batch assignment changed"))
                detail = "; ".join(detail_bits) or _("Picking values updated.")
                for policy in policies:
                    policy._log_policy_action("modified", detail=detail)
        return result


class StockMove(models.Model):
    _inherit = "stock.move"

    def _mark_wave_policy_recompute_from_moves(self, reason):
        # Bubble move-level changes up to the affected picking policies.
        policies = self.mapped("picking_id")._get_wave_policies_for_recompute()
        if policies:
            policies._mark_recompute_needed(reason)

    @api.model_create_multi
    def create(self, vals_list):
        # Move creation changes stock readiness and should trigger a refresh.
        records = super().create(vals_list)
        records._mark_wave_policy_recompute_from_moves("New move lines changed picking eligibility.")
        if not self.env.context.get("wms_wave_skip_audit_log"):
            pickings = records.mapped("picking_id")
            policies = pickings._get_wave_policies_for_recompute()
            if policies:
                move_names = ", ".join(records.mapped("name")[:8])
                for policy in policies:
                    policy._log_policy_action(
                        "modified",
                        detail=_("Move lines created for %s. Recompute required.") % (move_names or _("n/a")),
                    )
        return records

    def write(self, vals):
        # Track move mutations that can change readiness, reservation, or
        # assignment across pickings.
        result = super().write(vals)
        tracked_fields = {"quantity", "product_uom_qty", "state", "location_id", "picking_id"}
        if tracked_fields & set(vals):
            self._mark_wave_policy_recompute_from_moves("reservations, replenishment, or move quantities changed")
            if not self.env.context.get("wms_wave_skip_audit_log"):
                pickings = self.mapped("picking_id")
                policies = pickings._get_wave_policies_for_recompute()
                if policies:
                    detail_bits = []
                    if {"quantity", "product_uom_qty"} & set(vals):
                        detail_bits.append(_("Move quantity changed"))
                    if "state" in vals:
                        detail_bits.append(_("Move state changed"))
                    if "location_id" in vals:
                        detail_bits.append(_("Move location changed"))
                    if "picking_id" in vals:
                        detail_bits.append(_("Move reassigned to another picking"))
                    detail = "; ".join(detail_bits) or _("Move values updated.")
                    for policy in policies:
                        policy._log_policy_action("modified", detail=detail)
        return result
