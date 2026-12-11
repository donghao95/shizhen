"""Shared constants and exceptions (single source of truth)."""
from __future__ import annotations

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".m2ts"}
DEFAULT_MAX_CONCURRENT_WORKERS = 3
SKIP_DIR_NAMES = {
    ".shizhen",
    ".trash",
    "__pycache__",
    "$recycle.bin",
    "system volume information",
    "#recycle",
}
SCAN_PROGRESS_MIN_INTERVAL = 0.2
SCAN_PROGRESS_EVERY_N = 5
FOLDER_STATS_MAX_FILES = 4000
FOLDER_STATS_MAX_SECONDS = 1.2
FOLDER_VIDEO_LIST_MAX = 80
VAAPI_RENDER_NODE = "/dev/dri/renderD128"
FFPROBE_TIMEOUT_SECONDS = 15
FFMPEG_ENCODE_TIMEOUT_SECONDS = 180
# 字幕生成/翻译：CPU 上跑 whisper 可能很久，但必须有上限，否则 worker 永久卡住
SUBTITLE_TIMEOUT_SECONDS = 1800
# 删除/归档后服务端墓碑保留时长（秒），与客户端列表刷新竞态窗口对齐
# 媒体探测失败的冷却期：坏文件不值得每个状态构建都重试一次 ffprobe
MEDIA_PROBE_RETRY_COOLDOWN_SECONDS = 600.0
# 同时在跑的探测线程上限（防止坏库把线程/fork 数打上去）
MEDIA_PROBE_MAX_CONCURRENT = 2
# 单次列表接口最多返回的条数：防止 count=10^9 之类的请求把响应撑爆
VIDEO_WINDOW_MAX_COUNT = 200
# 回收站超期目录的周期清理间隔（秒）：启动清一次，之后每天清一次
TRASH_RETENTION_INTERVAL_SECONDS = 86400


class QueueStopRequested(RuntimeError):
    """Raised when the user stops an in-flight queue job."""
