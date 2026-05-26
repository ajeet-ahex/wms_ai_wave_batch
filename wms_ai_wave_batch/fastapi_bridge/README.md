# WMS AI Wave & Batch Bridge

Standalone FastAPI companion service for the `wms_ai_wave_batch` Odoo module.

## What this service does

- Generates wave and batch suggestions
- Explains why a suggestion was created
- Simulates alternate grouping policies
- Builds structured policy JSON from natural language prompts
- Exposes a clean HTTP API for future Odoo integration

## Endpoints

- `GET /health`
- `POST /api/wms/wave-suggestions/generate`
- `POST /api/wms/wave-suggestions/explain`
- `POST /api/wms/wave-suggestions/simulate`
- `POST /api/wms/wave-policy/from-prompt`

## Local run

```bash
cd odoo-19.0/custom_addons/wms_ai_wave_batch/fastapi_bridge
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## Notes

- This bridge does not change the Odoo module.
- It is designed as a sidecar service so you can integrate Odoo later without rewriting the warehouse logic.
- If `API_KEY` is empty, the service accepts requests without authentication.

