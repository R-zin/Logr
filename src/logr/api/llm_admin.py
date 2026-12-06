"""Phase 10.1: ``GET /api/admin/llm``, the AI provider's settings and costs for
the admin page. Admins only; never the API key."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from logr import accounts, llmextract

from .deps import AdminDep, StoreDep

router = APIRouter(prefix="/api/admin")


class LLMSettingsOut(BaseModel):
    provider: str
    base_url: str
    host: str | None
    model: str
    fallback_model: str | None
    json_mode: str
    api_key: str  # "set" or "not set", never the key
    budget_usd: float
    user_daily: int
    max_input_tokens: int
    max_output_tokens: int
    price_in_per_m: float | None
    price_out_per_m: float | None
    cost_from_response: bool


class LLMMonthOut(BaseModel):
    start: str
    spent_usd: float
    budget_usd: float | None
    paused: bool  # an ordinary request would be refused now
    stopped_this_month: bool  # the budget stopped extraction this month (the admins were told)


class LLMDayOut(BaseModel):
    day: str
    requests: int
    cached: int
    failed: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class LLMModelOut(BaseModel):
    model: str
    requests: int
    cost_usd: float


class LLMFormatOut(BaseModel):
    base_url: str
    model: str
    json_mode: str
    recorded_at: str


class LLMStatusOut(BaseModel):
    configured: bool
    settings: LLMSettingsOut | None
    month: LLMMonthOut
    days: list[LLMDayOut]
    models: list[LLMModelOut]
    formats: list[LLMFormatOut]


@router.get("/llm", response_model=LLMStatusOut)
def llm_status(request: Request, store: StoreDep, _: AdminDep) -> LLMStatusOut:
    return LLMStatusOut.model_validate(llmextract.summary(store.db, request.app.state.llm, accounts.utcnow()))
