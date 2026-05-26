from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .engine import WmsWaveEngine
from .schemas import (
    HealthResponse,
    PolicyFromPromptRequest,
    PolicyFromPromptResponse,
    WaveExplainRequest,
    WaveExplainResponse,
    WaveSimulationRequest,
    WaveSimulationResponse,
    WaveSuggestionRequest,
    WaveSuggestionResponse,
)


settings = get_settings()
# Create the app once so the bridge can be imported or executed without
# rebuilding the router stack.
app = FastAPI(title=settings.app_name, version=settings.app_version)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def verify_api_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    # Skip auth when no API key is configured, otherwise require the shared
    # header value.
    if not settings.api_key:
        return
    if x_api_key != settings.api_key:
        raise HTTPException(status_code=403, detail="Invalid API key")


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    # Lightweight health endpoint for uptime checks and bridge diagnostics.
    return HealthResponse(
        status="healthy",
        app_name=settings.app_name,
        version=settings.app_version,
        api_key_configured=bool(settings.api_key),
        openrouter_configured=bool(settings.openrouter_api_key),
        timestamp=datetime.utcnow(),
    )


@app.post("/api/wms/wave-suggestions/generate", response_model=WaveSuggestionResponse, dependencies=[Depends(verify_api_key)])
async def generate_wave_suggestions(payload: WaveSuggestionRequest) -> WaveSuggestionResponse:
    return WmsWaveEngine(settings).generate(payload)


@app.post("/api/wms/wave-suggestions/explain", response_model=WaveExplainResponse, dependencies=[Depends(verify_api_key)])
async def explain_wave_suggestion(payload: WaveExplainRequest) -> WaveExplainResponse:
    return WmsWaveEngine(settings).explain(payload)


@app.post("/api/wms/wave-suggestions/simulate", response_model=WaveSimulationResponse, dependencies=[Depends(verify_api_key)])
async def simulate_wave_suggestion(payload: WaveSimulationRequest) -> WaveSimulationResponse:
    return WmsWaveEngine(settings).simulate(payload)


@app.post("/api/wms/wave-policy/from-prompt", response_model=PolicyFromPromptResponse, dependencies=[Depends(verify_api_key)])
async def build_policy_from_prompt(payload: PolicyFromPromptRequest) -> PolicyFromPromptResponse:
    return WmsWaveEngine(settings).build_policy_from_prompt(payload)


@app.get("/")
async def root() -> dict:
    return {
        "message": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "health": "/health",
    }


def main() -> None:
    # Convenience entry point for local development.
    import uvicorn

    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)


if __name__ == "__main__":
    main()
