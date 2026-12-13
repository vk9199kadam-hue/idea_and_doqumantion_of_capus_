"""Pydantic response models for health endpoints."""

from datetime import datetime
from typing import Literal
from pydantic import BaseModel

ComponentState = Literal["up", "down"]


class DependencyStatus(BaseModel):
    """Health status of core infrastructure dependencies."""

    postgres: ComponentState
    redis: ComponentState


class LiveResponse(BaseModel):
    """Liveness response schema."""

    status: Literal["ok"]
    service: str
    version: str
    timestamp: datetime


class ReadyResponse(BaseModel):
    """Readiness response schema."""

    status: Literal["ready", "not_ready"]
    service: str
    version: str
    timestamp: datetime
    components: DependencyStatus


class HealthResponse(BaseModel):
    """Overall health summary response schema."""

    status: Literal["healthy", "degraded"]
    service: str
    version: str
    timestamp: datetime
    components: DependencyStatus
