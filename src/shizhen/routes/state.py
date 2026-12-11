"""Dashboard state, settings, scan, navigation, jobs, operations."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..models import DashboardState, OperationRecord, SettingsUpdate, TrashUndoLatestResult, VideoView, VideoWindow
from .deps import get_service

router = APIRouter(prefix="/api")


@router.get("/state", response_model=DashboardState)
def state(request: Request) -> DashboardState:
    return get_service(request).get_dashboard_state()


@router.get("/videos", response_model=VideoWindow)
def video_window(request: Request, start: int = 0, count: int = 5) -> VideoWindow:
    return get_service(request).get_video_window(start, count)


@router.get("/videos/all", response_model=list[VideoView])
def all_videos(request: Request) -> list[VideoView]:
    service = get_service(request)
    return service.list_video_views(0, 1000000)


@router.get("/state/stream")
async def state_stream(request: Request) -> StreamingResponse:
    service = get_service(request)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1)
    subscriber_id = service.subscribe_state(loop, queue)

    async def event_generator():
        try:
            # get_dashboard_state 会读预览目录/做 stat，必须放线程池，避免阻塞事件循环
            initial_payload = await asyncio.to_thread(
                lambda: service.get_dashboard_state().model_dump_json()
            )
            yield f"event: state\ndata: {initial_payload}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keep-alive\n\n"
                    continue
                if await request.is_disconnected():
                    break
                yield f"event: state\ndata: {payload}\n\n"
        finally:
            service.unsubscribe_state(subscriber_id)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/settings", response_model=DashboardState)
def update_settings(update: SettingsUpdate, request: Request) -> DashboardState:
    service = get_service(request)
    service.update_settings(update)
    return service.get_dashboard_state()


@router.post("/scan", response_model=DashboardState)
def scan(request: Request) -> DashboardState:
    service = get_service(request)
    service.start_scan()
    return service.get_dashboard_state()


@router.post("/scan/stop", response_model=DashboardState)
def stop_scan(request: Request) -> DashboardState:
    service = get_service(request)
    service.request_scan_stop()
    return service.get_dashboard_state()


@router.post("/nav/previous", response_model=DashboardState)
def previous(request: Request) -> DashboardState:
    return get_service(request).previous_video()


@router.post("/nav/next", response_model=DashboardState)
def next_video(request: Request) -> DashboardState:
    return get_service(request).next_video()


@router.post("/jobs/start", response_model=DashboardState)
def start_jobs(request: Request) -> DashboardState:
    service = get_service(request)
    service.enqueue_missing_jobs()
    return service.get_dashboard_state()


@router.post("/jobs/stop", response_model=DashboardState)
def stop_jobs(request: Request) -> DashboardState:
    service = get_service(request)
    service.request_stop()
    return service.get_dashboard_state()


@router.get("/operations/{operation_id}", response_model=OperationRecord)
def operation_status(operation_id: str, request: Request) -> OperationRecord:
    record = get_service(request).get_operation(operation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="operation not found")
    return record


@router.post("/operations/{operation_id}/undo", response_model=TrashUndoLatestResult)
def undo_operation(operation_id: str, request: Request) -> TrashUndoLatestResult:
    try:
        return TrashUndoLatestResult(**get_service(request).undo_last_action(operation_id))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
