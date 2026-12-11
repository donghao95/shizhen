from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr


class ProviderConfig(BaseModel):
    mode: Literal["stub", "command", "local"] = "local"
    command: str = ""


ImageWarmAhead = Annotated[int, Field(strict=True, ge=0, le=30)]
ImageWarmBehind = Annotated[int, Field(strict=True, ge=0, le=10)]
ImageWarmConcurrency = Annotated[int, Field(strict=True, ge=1, le=8)]
ImageWarmKeepSeconds = Annotated[int, Field(strict=True, ge=15, le=600)]
ScreenshotMaxEdge = Annotated[int, Field(strict=True, ge=320, le=3840)]
ScreenshotWebpQuality = Annotated[int, Field(strict=True, ge=1, le=100)]
LiveHoverDelay = Annotated[int, Field(strict=True, ge=0, le=2000)]
QueueWorkers = Annotated[int, Field(strict=True, ge=1, le=8)]
LiveDurationSeconds = Annotated[int, Field(strict=True, ge=1, le=10)]

BulkPageSize = Annotated[int, Field(strict=True, ge=1, le=100)]
PlayerSeekSeconds = Annotated[int, Field(strict=True, ge=1, le=60)]
LiveWidth = Annotated[int, Field(strict=True, ge=160, le=1280)]
LiveCrf = Annotated[int, Field(strict=True, ge=18, le=40)]
WhisperModel = Literal["tiny", "base", "small", "medium", "large-v3"]


class AppSettings(BaseModel):
    # Local ownership proof, persisted by SettingsStore and never exposed via API.
    _trash_claim: str | None = PrivateAttr(default=None)
    source_dir: str = ""
    archive_dir: str = ""
    trash_dir: str = ""
    trash_retention_days: int = Field(default=30, ge=1, le=3650)
    screenshot_count: int = Field(default=4, ge=1, le=12)
    bulk_page_size: BulkPageSize = 10
    player_seek_seconds: PlayerSeekSeconds = 5
    live_width: LiveWidth = 480
    live_crf: LiveCrf = 28
    live_hover_enabled: bool = True
    live_muted: bool = False
    local_whisper_model: WhisperModel = "small"
    image_warm_ahead: ImageWarmAhead = 10
    image_warm_behind: ImageWarmBehind = 1
    image_warm_concurrency: ImageWarmConcurrency = 4
    image_warm_keep_seconds: ImageWarmKeepSeconds = 120
    screenshot_max_edge: ScreenshotMaxEdge = 1280
    screenshot_webp_quality: ScreenshotWebpQuality = 80
    live_hover_delay_ms: LiveHoverDelay = 150
    queue_workers: QueueWorkers = 3
    live_duration_seconds: LiveDurationSeconds = 2
    auto_generate_previews: bool = True
    live_preview: bool = True
    include_subdirs: bool = True
    hardware_accel: bool = True
    auto_generate_subtitles: bool = False
    auto_translate_subtitles: bool = False
    overwrite_archive: bool = True
    subtitle_generator: ProviderConfig = Field(default_factory=ProviderConfig)
    subtitle_translator: ProviderConfig = Field(default_factory=ProviderConfig)
    # 快捷键：动作 -> KeyboardEvent.code
    hotkeys: dict[str, str] = Field(default_factory=dict)


class SettingsUpdate(BaseModel):
    # 拒绝未知字段：拼错 key 会直接 422，而不是静默忽略后「保存成功」
    model_config = ConfigDict(extra="forbid")

    source_dir: str | None = None
    archive_dir: str | None = None
    trash_dir: str | None = None
    trash_retention_days: int | None = Field(default=None, ge=1, le=3650)
    screenshot_count: int | None = Field(default=None, ge=1, le=12)
    bulk_page_size: BulkPageSize | None = None
    player_seek_seconds: PlayerSeekSeconds | None = None
    live_width: LiveWidth | None = None
    live_crf: LiveCrf | None = None
    live_hover_enabled: bool | None = None
    live_muted: bool | None = None
    local_whisper_model: WhisperModel | None = None
    image_warm_ahead: ImageWarmAhead | None = None
    image_warm_behind: ImageWarmBehind | None = None
    image_warm_concurrency: ImageWarmConcurrency | None = None
    image_warm_keep_seconds: ImageWarmKeepSeconds | None = None
    screenshot_max_edge: ScreenshotMaxEdge | None = None
    screenshot_webp_quality: ScreenshotWebpQuality | None = None
    live_hover_delay_ms: LiveHoverDelay | None = None
    queue_workers: QueueWorkers | None = None
    live_duration_seconds: LiveDurationSeconds | None = None
    auto_generate_previews: bool | None = None
    live_preview: bool | None = None
    include_subdirs: bool | None = None
    hardware_accel: bool | None = None
    auto_generate_subtitles: bool | None = None
    auto_translate_subtitles: bool | None = None
    overwrite_archive: bool | None = None
    subtitle_generator: ProviderConfig | None = None
    subtitle_translator: ProviderConfig | None = None
    hotkeys: dict[str, str] | None = None


class FolderPermissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_dir: str = Field(default="", max_length=4096)
    archive_dir: str = Field(default="", max_length=4096)
    trash_dir: str = Field(default="", max_length=4096)


class FolderEntry(BaseModel):
    name: str
    path: str


class FolderVideoItem(BaseModel):
    name: str
    rel_path: str
    size_bytes: int


class FolderListing(BaseModel):
    path: str
    parent: str | None = None
    entries: list[FolderEntry] = Field(default_factory=list)
    video_count: int = 0
    video_size_bytes: int = 0
    subdir_count: int = 0
    sample_video_names: list[str] = Field(default_factory=list)
    videos: list[FolderVideoItem] = Field(default_factory=list)
    videos_truncated: bool = False
    has_shizhen_cache: bool = False
    is_current_source: bool = False
    is_current_archive: bool = False
    stats_truncated: bool = False


class BulkCleanupRule(BaseModel):
    enable_size: bool = False
    max_size_bytes: int | None = Field(default=None, ge=1)
    enable_duration: bool = False
    max_duration_seconds: float | None = Field(default=None, gt=0)
    match_mode: Literal["any", "all"] = "any"


class BulkCleanupPreviewRequest(BaseModel):
    rule: BulkCleanupRule
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class BulkCleanupCandidate(BaseModel):
    video_id: str
    name: str
    source_path: str
    size_bytes: int
    duration_seconds: float
    matched_size: bool
    matched_duration: bool
    selected: bool


class BulkCleanupPreviewPage(BaseModel):
    rule: BulkCleanupRule
    total_candidates: int = 0
    selected_candidates: int = 0
    total_size_bytes: int = 0
    selected_size_bytes: int = 0
    total_duration_seconds: float = 0.0
    selected_duration_seconds: float = 0.0
    page: int = 1
    page_size: int = 20
    total_pages: int = 0
    items: list[BulkCleanupCandidate] = Field(default_factory=list)


class BulkCleanupProgress(BaseModel):
    active: bool = False
    total_count: int = 0
    processed_count: int = 0
    deleted_count: int = 0
    failed_count: int = 0
    current_video_name: str = ""
    updated_at: float = 0.0


class BulkCleanupSelectionRequest(BaseModel):
    rule: BulkCleanupRule
    selected_video_ids: list[str] = Field(default_factory=list)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class BulkCleanupExecuteRequest(BaseModel):
    rule: BulkCleanupRule
    selected_video_ids: list[str] = Field(default_factory=list)
    # API callers that need the final result (for example a maintenance script)
    # can keep the historical synchronous contract. The browser explicitly
    # opts into background execution so the UI remains responsive for large
    # selections.
    wait: bool = True


class QueueWorkerStatusModel(BaseModel):
    worker_name: str
    current_video_id: str | None = None
    current_video_name: str = ""
    current_stage: str = ""
    current_detail: str = ""
    stage_step_index: int = 0
    stage_step_total: int = 0
    updated_at: float = 0.0


class QueueStatusModel(BaseModel):
    state: Literal["idle", "running", "stopping", "stopped"] = "idle"
    queued_videos: int = 0
    processed_videos: int = 0
    total_videos: int = 0
    current_video_id: str | None = None
    current_video_name: str = ""
    current_stage: str = ""
    current_detail: str = ""
    stage_step_index: int = 0
    stage_step_total: int = 0
    updated_at: float = 0.0
    last_error: str | None = None
    active_workers: list[QueueWorkerStatusModel] = Field(default_factory=list)


class ScanStatusModel(BaseModel):
    state: Literal["idle", "running", "stopping", "stopped"] = "idle"
    scanned_videos: int = 0
    total_videos: int = 0
    current_path: str = ""
    updated_at: float = 0.0
    last_error: str | None = None


class VideoView(BaseModel):
    video_id: str
    name: str
    source_path: str
    size_bytes: int
    duration_seconds: float
    index: int
    status: str = "pending"
    total: int
    preview_urls: list[str]
    preview_version: float = 0.0
    subtitle_preview: str
    subtitle_version: float = 0.0
    subtitle_source: str
    detected_language: str | None = None
    has_previews: bool = False
    has_original_subtitle: bool = False
    has_translated_subtitle: bool = False
    is_busy: bool = False
    # Media probe results (ffprobe); 0 / empty until probed.
    width: int = 0
    height: int = 0
    video_codec: str = ""
    audio_codec: str = ""
    fps: float = 0.0
    container: str = ""
    bitrate_bps: int = 0
    audio_sample_rate: int = 0
    audio_channels: int = 0


class OperationRecord(BaseModel):
    """Durable state for a user action bound to one video ID."""

    operation_id: str
    action: Literal["delete", "archive", "archive_in_place", "skip"]
    video_id: str
    status: Literal["pending", "running", "completed", "failed", "undone"]
    error: str | None = None
    source_path: str = ""
    target_path: str | None = None
    attempts: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0


class VideoActionRequest(BaseModel):
    video_id: str | None = None
    operation_id: str | None = None
    source: Literal["button", "feed_swipe"] = "button"


class FeatureFlags(BaseModel):
    feed: bool = False
    fnos_store: bool = False


class DashboardState(BaseModel):
    features: FeatureFlags = Field(default_factory=FeatureFlags)
    settings: AppSettings
    queue: QueueStatusModel
    scan: ScanStatusModel
    bulk_cleanup_progress: BulkCleanupProgress = Field(default_factory=BulkCleanupProgress)
    current_video: VideoView | None = None
    total_videos: int = 0
    remaining_videos: int = 0
    # 会话列表：待审查 / 已处理（archived+deleted+done）。列表总数不因处理而减少。
    pending_videos: int = 0
    processed_videos: int = 0
    recent_events: list[str] = Field(default_factory=list)
    # Changes whenever the service process boots. Clients use it to reset
    # revision ordering after a restart instead of rejecting all new events.
    state_epoch: str = ""
    state_revision: int = 0
    last_operation: OperationRecord | None = None
    # 服务端墓碑：最近删除/归档的 id，经 SSE/API 同步，避免各端列表刷新把已删条写回


class VideoWindow(BaseModel):
    start: int = 0
    count: int = 0
    total: int = 0
    items: list[VideoView] = Field(default_factory=list)


class BulkCleanupExecuteResult(BaseModel):
    requested_count: int
    deleted_count: int
    failed_count: int
    deleted_size_bytes: int
    failed_items: list[str] = Field(default_factory=list)
    state: DashboardState


class TrashDateBucket(BaseModel):
    date: str
    file_count: int = 0
    total_bytes: int = 0


class TrashSummary(BaseModel):
    root: str = ""
    total_files: int = 0
    total_bytes: int = 0
    retention_days: int = 30
    dates: list[TrashDateBucket] = Field(default_factory=list)


class TrashEntry(BaseModel):
    name: str
    size_bytes: int = 0
    trashed_path: str = ""
    original_path: str | None = None
    trashed_at: str | None = None
    restorable: bool = False


class TrashDateDetail(BaseModel):
    date: str
    total_files: int = 0
    total_bytes: int = 0
    entries: list[TrashEntry] = Field(default_factory=list)


class TrashPurgeRequest(BaseModel):
    # "all" 全部 | "expired" 仅过保留期 | "YYYY-MM-DD" 指定日期
    scope: str = "all"


class DebugExportRequest(BaseModel):
    # 客户端今日缓冲导出文本；只上传客户端，服务端日志单独滚动清理
    client_text: str = ""
    client_count: int = 0
    # 导出时的页面上下文，便于事后回看
    session_id: str = ""
    user_agent: str = ""
    page_url: str = ""
    current_video_id: str = ""
    current_name: str = ""
    position: int = 0
    total_videos: int = 0
    preloaded_images: int = 0
    warm_blobs: int = 0
    viewport: str = ""


class DebugExportResult(BaseModel):
    ok: bool = True
    path: str = ""
    bytes: int = 0


class TrashPurgeResult(BaseModel):
    scope: str
    removed_files: int = 0
    removed_dirs: int = 0
    freed_bytes: int = 0


class TrashRestoreRequest(BaseModel):
    date: str
    # None（缺省）= 恢复该日期下全部文件；[] = 显式空选择，什么都不恢复
    names: list[str] | None = Field(default=None)


class TrashRestoreItem(BaseModel):
    name: str
    ok: bool = True
    restored_to: str | None = None
    error: str | None = None


class TrashUndoLatestResult(BaseModel):
    restored: bool = False
    operation_id: str | None = None
    restored_video: VideoView | None = None
    # delete | archive
    action: str | None = None
    name: str | None = None
    restored_to: str | None = None
    error: str | None = None
    state: DashboardState


class TrashRestoreResult(BaseModel):
    date: str
    requested: int = 0
    restored_files: int = 0
    failed_files: int = 0
    items: list[TrashRestoreItem] = Field(default_factory=list)


class LivePreviewResult(BaseModel):
    ready: bool = False
    url: str = ""
    error: str | None = None


@dataclass(slots=True)
class ManifestEntry:
    video_path: str
    cached_duration_seconds: float = 0.0
    original_subtitle: str | None = None
    translated_subtitle: str | None = None
    detected_language: str | None = None
    last_error: str | None = None
    archived: bool = False
    # Media probe cache (same lifetime as duration / screenshots).
    width: int = 0
    height: int = 0
    video_codec: str = ""
    audio_codec: str = ""
    fps: float = 0.0
    container: str = ""
    bitrate_bps: int = 0
    audio_sample_rate: int = 0
    audio_channels: int = 0


@dataclass(slots=True)
class VideoEntry:
    video_id: str
    path: Path
    size_bytes: int
    duration_seconds: float
    is_busy: bool = False
    # 审查状态：pending 待审查 / archived 已归档(搬走) / deleted 已删除(回收站) / done 已整理(原地标记)
    status: str = "pending"
    # 条目追踪：最后一次处理它的操作与时间（随 session.json 持久化，撤回后清空）
    last_operation_id: str = ""
    processed_at: float = 0.0
    width: int = 0
    height: int = 0
    video_codec: str = ""
    audio_codec: str = ""
    fps: float = 0.0
    container: str = ""
    bitrate_bps: int = 0
    audio_sample_rate: int = 0
    audio_channels: int = 0
