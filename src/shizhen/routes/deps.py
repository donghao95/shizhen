"""Route-level shared dependencies."""
from __future__ import annotations

from fastapi import Request

from ..service import ShizhenService


def get_service(request: Request) -> ShizhenService:
    return request.app.state.service
