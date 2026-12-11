"""媒体探测字段的唯一清单：VideoEntry / ManifestEntry / probe / ledger / views 共用。

新增探测字段只改这里，不要再在各个模块手抄字段名清单。
"""
from __future__ import annotations

# 字段清单（含 duration，共 10 个）。ManifestEntry 里 duration 叫 cached_duration_seconds，
# 换名规则见 _ENTRY_FIELD_NAMES。
MEDIA_META_FIELDS: tuple[str, ...] = (
    "duration_seconds",
    "width",
    "height",
    "video_codec",
    "audio_codec",
    "fps",
    "container",
    "bitrate_bps",
    "audio_sample_rate",
    "audio_channels",
)

_MEDIA_META_CASTS: dict[str, tuple[type, object]] = {
    "duration_seconds": (float, 0.0),
    "width": (int, 0),
    "height": (int, 0),
    "video_codec": (str, ""),
    "audio_codec": (str, ""),
    "fps": (float, 0.0),
    "container": (str, ""),
    "bitrate_bps": (int, 0),
    "audio_sample_rate": (int, 0),
    "audio_channels": (int, 0),
}

# video.* 与 manifest entry.* 之间只有 duration 字段名不同
_ENTRY_FIELD_NAMES = {"duration_seconds": "cached_duration_seconds"}


def empty_media_meta() -> dict:
    """全默认探测结果（探测失败/无流时用）。"""
    return {key: default for key, (_, default) in _MEDIA_META_CASTS.items()}


def apply_media_meta(target, meta: dict) -> None:
    """把探测 dict 按统一类型收敛后写到 target（VideoEntry / ManifestEntry 均可）。"""
    for key, (cast, default) in _MEDIA_META_CASTS.items():
        setattr(target, key, cast(meta.get(key) or default))


def media_meta_dict(source) -> dict:
    """VideoEntry（或字段名一致的对象）→ 探测结果 dict。"""
    return {key: getattr(source, key) for key in MEDIA_META_FIELDS}


def copy_media_meta(source, target) -> None:
    """video.* → manifest entry.*（duration 落在 cached_duration_seconds）。"""
    for key in MEDIA_META_FIELDS:
        setattr(target, _ENTRY_FIELD_NAMES.get(key, key), getattr(source, key))


def media_meta_from_entry(entry) -> dict:
    """ManifestEntry → VideoEntry 构造参数；entry=None 时只给必填的 duration 默认。"""
    if entry is None:
        return {"duration_seconds": 0.0}
    values = {key: getattr(entry, key) for key in MEDIA_META_FIELDS if key != "duration_seconds"}
    values["duration_seconds"] = float(entry.cached_duration_seconds or 0.0)
    return values


def merged_media_meta(video, entry) -> dict:
    """视图合并：video 内存值优先，为 0/空回落 manifest entry（不含 duration）。"""
    merged: dict = {}
    for key, (_, default) in _MEDIA_META_CASTS.items():
        if key == "duration_seconds":
            continue
        merged[key] = getattr(video, key, default) or getattr(entry, key, default) or default
    return merged


def has_media_meta(video) -> bool:
    return video.duration_seconds > 0 and video.width > 0
