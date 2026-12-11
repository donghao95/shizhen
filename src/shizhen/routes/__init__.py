"""API routers, one module per domain.

Routes resolve the service through ``request.app.state.service`` so the
router modules never depend on how the app was assembled.
"""
from __future__ import annotations

from .bulk import router as bulk_router
from .media import router as media_router
from .state import router as state_router
from .system import router as system_router
from .trash import router as trash_router

ALL_ROUTERS = (
    state_router,
    media_router,
    trash_router,
    bulk_router,
    system_router,
)
