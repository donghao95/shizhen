"""Trash bin endpoints: summary, per-date detail, purge, restore, undo."""
from __future__ import annotations

from fastapi import APIRouter, Request

from ..models import (
    TrashDateDetail,
    TrashPurgeRequest,
    TrashPurgeResult,
    TrashRestoreRequest,
    TrashRestoreResult,
    TrashSummary,
    TrashUndoLatestResult,
)
from .deps import get_service

router = APIRouter(prefix="/api/trash")


@router.get("", response_model=TrashSummary)
def trash_summary(request: Request) -> TrashSummary:
    return TrashSummary(**get_service(request).get_trash_summary())


@router.get("/{date}", response_model=TrashDateDetail)
def trash_date_detail(date: str, request: Request) -> TrashDateDetail:
    return TrashDateDetail(**get_service(request).get_trash_date(date))


@router.post("/purge", response_model=TrashPurgeResult)
def trash_purge(payload: TrashPurgeRequest, request: Request) -> TrashPurgeResult:
    return TrashPurgeResult(**get_service(request).purge_trash(payload.scope))


@router.post("/restore", response_model=TrashRestoreResult)
def trash_restore(payload: TrashRestoreRequest, request: Request) -> TrashRestoreResult:
    return TrashRestoreResult(**get_service(request).restore_trash(payload.date, payload.names))


@router.post("/undo-latest", response_model=TrashUndoLatestResult)
def trash_undo_latest(request: Request) -> TrashUndoLatestResult:
    return TrashUndoLatestResult(**get_service(request).undo_last_action())
