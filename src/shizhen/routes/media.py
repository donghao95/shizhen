"""Per-item actions: delete/archive, preview/live/playback media, media probing."""
from __future__ import annotations

import time
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from ..logging_utils import get_logger
from ..models import DashboardState, LivePreviewResult, VideoActionRequest
from .deps import get_service

router = APIRouter(prefix="/api")
feed_router = APIRouter(prefix="/api")
logger = get_logger("api")
LiveSecondsQuery = Annotated[int | None, Query(ge=1, le=10)]
LiveWidthQuery = Annotated[int | None, Query(ge=160, le=1280)]
LiveCrfQuery = Annotated[int | None, Query(ge=18, le=40)]


@router.post("/action/delete", response_model=DashboardState)
def delete_current(
    request: Request,
    body: VideoActionRequest = Body(default=VideoActionRequest()),
) -> DashboardState:
    logger.info("api action delete")
    return get_service(request).delete_current(body.video_id, body.operation_id)


@router.post("/action/archive", response_model=DashboardState)
def archive_current(
    request: Request,
    body: VideoActionRequest = Body(default=VideoActionRequest()),
) -> DashboardState:
    # 归档/原地归档的判定与日志都在 service.archive_current 内，路由不读设置
    try:
        return get_service(request).archive_current(
            body.video_id, body.operation_id, protect_existing=body.source == "feed_swipe"
        )
    except RuntimeError as exc:
        if body.source == "feed_swipe" and str(exc).startswith("target already exists"):
            raise HTTPException(status_code=409, detail="归档目录已有同名文件，原片已保留") from exc
        raise


@router.post("/item/{video_id}/generate-preview", response_model=DashboardState)
def generate_preview(video_id: str, request: Request) -> DashboardState:
    service = get_service(request)
    service.generate_previews_for_video(video_id)
    return service.get_dashboard_state()


@router.post("/item/{video_id}/probe-meta")
def probe_meta(video_id: str, request: Request) -> dict:
    started = time.perf_counter()
    rid = (request.headers.get("x-req-id") or "").strip()[:24]
    logger.info("api probe-meta start id=%s rid=%s", video_id, rid or "-")
    meta = get_service(request).probe_media_meta(video_id)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if meta is None:
        logger.warning("api probe-meta not found id=%s rid=%s %sms", video_id, rid or "-", elapsed_ms)
        raise HTTPException(status_code=404, detail="video not found")
    logger.info(
        "api probe-meta done id=%s rid=%s %sms dur=%.2f %dx%d",
        video_id,
        rid or "-",
        elapsed_ms,
        float(meta.get("duration_seconds") or 0),
        int(meta.get("width") or 0),
        int(meta.get("height") or 0),
    )
    return meta


@router.post("/item/{video_id}/generate-original-subtitle", response_model=DashboardState)
def generate_original_subtitle(video_id: str, request: Request) -> DashboardState:
    service = get_service(request)
    service.generate_original_subtitle_for_video(video_id)
    return service.get_dashboard_state()


@router.get("/previews/{video_id}/{name}")
def preview_file(video_id: str, name: str, request: Request) -> FileResponse:
    try:
        path = get_service(request).preview_file(video_id, name)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    media_type = {".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".png": "image/png", ".mp4": "video/mp4"}.get(path.suffix.lower())
    # URL 带 ?v=mtime，内容变更会换 URL；允许浏览器长缓存，预热才有意义
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.post("/item/{video_id}/live-preview/{name}", response_model=LivePreviewResult)
def live_preview(video_id: str, name: str, request: Request, seconds: LiveSecondsQuery = None,
                 width: LiveWidthQuery = None, crf: LiveCrfQuery = None) -> LivePreviewResult:
    # Old pages POST and then GET without a query, ignoring the returned URL.
    if seconds is None and width is None and crf is None:
        seconds, width, crf = 2, 480, 28
    result = get_service(request).ensure_live_preview(video_id, name, seconds, width, crf)
    logger.debug("api live-preview id=%s name=%s ready=%s", video_id, name, result.ready)
    return result


@router.get("/item/{video_id}/live-media/{name}")
def live_media(video_id: str, name: str, request: Request, seconds: LiveSecondsQuery = None,
                 width: LiveWidthQuery = None, crf: LiveCrfQuery = None) -> FileResponse:
    """无扩展名 Live 媒体入口，避免网关/反代按后缀拦截。"""
    try:
        if seconds is None and width is None and crf is None:
            seconds, width, crf = 2, 480, 28
        path = get_service(request).live_media_path(video_id, name, seconds, width, crf)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type="video/mp4")


@router.get("/item/{video_id}/playback")
def playback_file(video_id: str, request: Request) -> FileResponse:
    path = get_service(request).playback_file(video_id)
    return FileResponse(path, media_type="video/mp4", filename=path.name)


@feed_router.get("/item/{video_id}/feed-manifest")
def feed_manifest(video_id: str, request: Request) -> dict:
    try:
        return get_service(request).feed_manifest(video_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="video not found") from exc
    except RuntimeError as exc:
        if str(exc) == "feed media probe busy":
            raise HTTPException(status_code=503, detail="media probe busy") from exc
        raise


@feed_router.get("/item/{video_id}/feed-media")
@feed_router.head("/item/{video_id}/feed-media")
def feed_media(video_id: str, request: Request, version: str) -> FileResponse:
    try:
        service = get_service(request)
        path, actual_version = service.feed_source(video_id)
        if actual_version != version:
            raise HTTPException(status_code=409, detail="video changed, please refresh")
        manifest = service.feed_manifest(video_id)
        if manifest["source_version"] != version:
            raise HTTPException(status_code=409, detail="video changed, please refresh")
        if manifest["mode"] != "direct":
            raise HTTPException(status_code=415, detail="media not directly playable")
        return FileResponse(
            path, media_type=manifest["mime_type"],
            headers={"Cache-Control": "private, no-store", "Content-Disposition": "inline"},
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="video not found") from exc


@feed_router.get("/item/{video_id}/feed-fragment")
async def feed_fragment(video_id: str, request: Request, version: str, start: float = 0, lightweight: bool = False) -> Response:
    try:
        data = await get_service(request).feed_fragment(video_id, version, start, request.is_disconnected, lightweight=lightweight)
        return Response(data, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="video not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409 if str(exc).startswith("video changed") else 400, detail=str(exc)) from exc
    except RuntimeError as exc:
        status = 503 if "busy" in str(exc) else 415
        raise HTTPException(status_code=status, detail="视频播放暂不可用，请稍后重试或查看截图") from exc


@feed_router.post("/feed-previews")
def feed_previews(request: Request, video_ids: list[str] = Body(..., embed=True)) -> list[dict]:
    try:
        return get_service(request).feed_warm_previews(video_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="最多预热附近四条视频") from exc


@feed_router.get("/item/{video_id}/feed-preview")
@feed_router.head("/item/{video_id}/feed-preview")
def feed_preview(video_id: str, request: Request, version: str) -> FileResponse:
    try:
        path = get_service(request).feed_preview_file(video_id, version)
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=86400, immutable"})
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="轻量片尚未就绪") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="原片已变化，请刷新") from exc
