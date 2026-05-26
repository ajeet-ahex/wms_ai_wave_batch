from odoo import fields, models


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # Temperature is one of the primary hard constraints for wave grouping.
    x_wave_temp_class = fields.Selection(
        [
            ("ambient", "Ambient"),
            ("chilled", "Chilled"),
            ("frozen", "Frozen"),
            ("hazmat", "Hazmat"),
        ],
        string="Temp Class",
        help="Temperature classification used for warehouse handling and wave grouping.",
    )
    # Size class feeds the packing and batch-splitting heuristics.
    x_wave_size_type = fields.Selection(
        [
            ("small", "Small"),
            ("medium", "Medium"),
            ("large", "Large"),
            ("oversized", "Oversized"),
            ("bulk", "Bulk"),
        ],
        string="Size Type",
        help="Size classification used for warehouse handling and wave grouping.",
    )
