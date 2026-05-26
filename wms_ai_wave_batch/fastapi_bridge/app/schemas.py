from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


SuggestionType = Literal["wave", "batch"]


class PickingPayload(BaseModel):
    # Flattened picking snapshot consumed by the bridge and returned in
    # suggestion responses.
    picking_id: int = Field(..., description="Odoo stock.picking ID or external reference ID")
    name: str
    priority_score: float = 0.0
    stock_ready_pct: float = 0.0
    zone_footprint: List[str] = Field(default_factory=list)
    aisle_footprint: List[str] = Field(default_factory=list)
    bin_footprint: List[str] = Field(default_factory=list)
    dispatch_deadline_hours: Optional[float] = None
    line_count: int = 0
    sku_count: int = 0
    carrier: Optional[str] = None
    route_key: Optional[str] = None
    shipping_method: Optional[str] = None
    order_type: Optional[str] = None
    temp_class: Optional[str] = None
    packaging_profile: Optional[str] = None
    customer_sla_class: Optional[str] = None
    hazard_category: Optional[str] = None
    dedicated_handling_required: bool = False
    qc_hold: bool = False
    replenishment_pending: bool = False
    blocked: bool = False
    weight: float = 0.0
    volume: float = 0.0
    oversized: bool = False
    estimated_pick_minutes: float = 0.0


class WavePolicyInput(BaseModel):
    # Bridge-side copy of the policy settings required by the clustering engine.
    warehouse_id: int
    policy_name: str = "Wave Policy"
    wave_strategy: Literal["urgency", "proximity", "hybrid", "carrier", "fast_lane"] = "hybrid"
    max_wave_orders: int = 20
    max_wave_lines: int = 120
    max_wave_weight: float = 0.0
    max_wave_volume: float = 0.0
    min_stock_ready_pct: float = 90.0
    allow_partial_ready: bool = False
    exclude_blocked: bool = True
    group_by_carrier: bool = True
    group_by_route: bool = False
    group_by_temp_class: bool = True
    group_by_zone_preference: bool = True
    group_by_shipping_method: bool = False
    group_by_order_type: bool = False
    group_by_packaging: bool = False
    group_by_customer_sla: bool = False
    block_hazard_mismatch: bool = True
    enforce_dedicated_handling: bool = True
    exclude_qc_hold: bool = True
    include_after_replenishment: bool = False
    dispatch_window_tolerance_hours: float = 4.0
    max_zone_count: int = 3
    max_picker_minutes: float = 35.0
    max_picker_count: int = 4
    priority_weight: float = 20.0
    zone_proximity_weight: float = 20.0
    dispatch_window_weight: float = 20.0
    carrier_route_weight: float = 10.0
    sku_affinity_weight: float = 10.0
    complexity_weight: float = 10.0
    stock_readiness_weight: float = 10.0
    avg_seconds_per_line: float = 90.0
    avg_zone_switch_penalty: float = 4.0
    base_pick_overhead_minutes: float = 5.0
    partial_stock_penalty_minutes: float = 8.0
    ai_json_config: Optional[Dict[str, Any]] = None


class WaveSuggestionRequest(BaseModel):
    # Request wrapper for generating suggestions from eligible pickings.
    warehouse_id: int
    policy: WavePolicyInput
    suggestion_type: SuggestionType = "wave"
    eligible_pickings: List[PickingPayload] = Field(default_factory=list)


class WaveSuggestionLine(BaseModel):
    # Per-picking explanation line included in each clustered suggestion.
    picking_id: int
    name: str
    priority_score: float
    readiness_pct: float
    zone_score: float
    dispatch_deadline_hours: Optional[float]
    estimated_pick_minutes: float
    inclusion_reason: str
    compatibility_breakdown: str
    selected: bool = True


class WaveSuggestionMetrics(BaseModel):
    # Operational metrics surfaced in the UI and used by the explanation layer.
    total_pickings: int
    total_lines: int
    total_weight: float
    total_volume: float
    avg_priority_score: float
    avg_stock_ready_pct: float
    estimated_pick_minutes: float
    baseline_single_pick_minutes: float
    minutes_saved: float
    efficiency_benefit_pct: float
    recommended_picker_count: int
    travel_efficiency_score: float
    sla_risk_level: Literal["low", "medium", "high"]
    zone_summary: str
    seed_picking_name: Optional[str] = None
    seed_priority_score: float = 0.0


class WaveSuggestionItem(BaseModel):
    # A single generated wave or batch suggestion.
    suggestion_id: str
    suggestion_type: SuggestionType
    pickings: List[int]
    avg_priority_score: float
    avg_stock_ready_pct: float
    estimated_pick_minutes: float
    recommended_picker_count: int
    sla_risk_level: Literal["low", "medium", "high"]
    travel_efficiency_score: float
    explanation_summary: str
    metrics: WaveSuggestionMetrics
    lines: List[WaveSuggestionLine]


class WaveSuggestionResponse(BaseModel):
    # Top-level response envelope returned by the generate endpoint.
    status: Literal["success", "error"] = "success"
    warehouse_id: int
    policy_name: str
    suggestion_type: SuggestionType
    suggestions: List[WaveSuggestionItem] = Field(default_factory=list)


class WaveExplainRequest(BaseModel):
    # Request wrapper for explanation generation.
    warehouse_id: int
    policy: WavePolicyInput
    suggestion_type: SuggestionType = "wave"
    suggestion: WaveSuggestionItem


class WaveExplainResponse(BaseModel):
    # Response payload for the explanation endpoint.
    status: Literal["success", "error"] = "success"
    explanation: str
    risks: List[str] = Field(default_factory=list)
    benefits: List[str] = Field(default_factory=list)
    suggested_picker_count: int = 1


class WaveSimulationRequest(BaseModel):
    # Request wrapper for base-vs-alternate policy comparisons.
    warehouse_id: int
    policy: WavePolicyInput
    suggestion_type: SuggestionType = "wave"
    eligible_pickings: List[PickingPayload] = Field(default_factory=list)
    alternate_policy: Optional[WavePolicyInput] = None


class PolicyFromPromptRequest(BaseModel):
    # Natural-language policy builder request.
    warehouse_id: int
    prompt_text: str
    base_policy: Optional[WavePolicyInput] = None


class PolicyFromPromptResponse(BaseModel):
    # Parsed policy proposal plus a summary of what the prompt changed.
    status: Literal["success", "error"] = "success"
    policy: WavePolicyInput
    understood_changes: List[str] = Field(default_factory=list)
    unsupported_clauses: List[str] = Field(default_factory=list)


class SimulationSummary(BaseModel):
    # Compact comparison metrics returned by the simulation endpoint.
    eligible_pickings: int
    base_wave_count: int
    alternate_wave_count: int
    base_avg_size: float
    alternate_avg_size: float
    base_avg_minutes: float
    alternate_avg_minutes: float
    base_avg_travel: float
    alternate_avg_travel: float
    wave_count_delta: int
    minutes_delta: float
    travel_delta: float
    sla_risk_delta: str
    delayed_orders_estimate: int


class WaveSimulationResponse(BaseModel):
    # Full comparison response containing a numeric summary and narrative.
    status: Literal["success", "error"] = "success"
    summary: SimulationSummary
    narrative: str


class HealthResponse(BaseModel):
    # Health-check payload used by uptime probes and diagnostics.
    status: str
    app_name: str
    version: str
    api_key_configured: bool
    openrouter_configured: bool
    timestamp: datetime
