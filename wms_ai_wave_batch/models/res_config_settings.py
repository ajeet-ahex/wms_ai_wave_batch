from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"
    # Feature flag that lets administrators switch the external FastAPI bridge
    # on or off without redeploying the addon.
    x_wms_fastapi_enabled = fields.Boolean(
        string="Enable WMS FastAPI Bridge",
        config_parameter="wms_ai_wave_batch.fastapi_enabled",
        default=False,
    )
    # Base URL for the optional external bridge service.
    x_wms_fastapi_url = fields.Char(string="WMS FastAPI URL", config_parameter="wms_ai_wave_batch.fastapi_url", placeholder="http://127.0.0.1:8000")
    # Shared secret passed to the bridge when API authentication is enabled.
    x_wms_fastapi_api_key = fields.Char(
        string="WMS FastAPI API Key",
        config_parameter="wms_ai_wave_batch.fastapi_api_key",
        password=True,
    )
    # Timeout for outbound bridge requests so suggestion generation fails fast.
    x_wms_fastapi_timeout = fields.Float(
        string="WMS FastAPI Timeout (sec)",
        config_parameter="wms_ai_wave_batch.fastapi_timeout",
        default=20.0,
    )
