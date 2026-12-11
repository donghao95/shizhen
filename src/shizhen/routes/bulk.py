"""Bulk cleanup endpoints: preview, selection, paging, execute."""
from __future__ import annotations

from fastapi import APIRouter, Request

from ..models import (
    BulkCleanupExecuteRequest,
    BulkCleanupExecuteResult,
    BulkCleanupPreviewPage,
    BulkCleanupPreviewRequest,
    BulkCleanupSelectionRequest,
)
from .deps import get_service

router = APIRouter(prefix="/api/bulk-cleanup")


@router.post("/preview", response_model=BulkCleanupPreviewPage)
def bulk_cleanup_preview(payload: BulkCleanupPreviewRequest, request: Request) -> BulkCleanupPreviewPage:
    service = get_service(request)
    return service.preview_bulk_cleanup(payload.rule, payload.page, payload.page_size)


@router.post("/selection", response_model=BulkCleanupPreviewPage)
def bulk_cleanup_selection(payload: BulkCleanupSelectionRequest, request: Request) -> BulkCleanupPreviewPage:
    service = get_service(request)
    return service.update_bulk_cleanup_selection(
        payload.rule,
        payload.selected_video_ids,
        payload.page,
        payload.page_size,
    )


@router.post("/page", response_model=BulkCleanupPreviewPage)
def bulk_cleanup_page(payload: BulkCleanupPreviewRequest, request: Request) -> BulkCleanupPreviewPage:
    service = get_service(request)
    return service.preview_bulk_cleanup(payload.rule, payload.page, payload.page_size)


@router.post("/select-all", response_model=BulkCleanupPreviewPage)
def bulk_cleanup_select_all(payload: BulkCleanupPreviewRequest, request: Request) -> BulkCleanupPreviewPage:
    service = get_service(request)
    return service.select_all_bulk_cleanup_selection(payload.rule, payload.page, payload.page_size)


@router.post("/clear-all", response_model=BulkCleanupPreviewPage)
def bulk_cleanup_clear_all(payload: BulkCleanupPreviewRequest, request: Request) -> BulkCleanupPreviewPage:
    service = get_service(request)
    return service.clear_all_bulk_cleanup_selection(payload.rule, payload.page, payload.page_size)


@router.post("/delete", response_model=BulkCleanupExecuteResult)
def bulk_cleanup_delete(payload: BulkCleanupExecuteRequest, request: Request) -> BulkCleanupExecuteResult:
    service = get_service(request)
    return service.execute_bulk_cleanup(payload.rule, payload.selected_video_ids, wait=payload.wait)
