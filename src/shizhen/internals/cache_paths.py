"""Derivation of the on-source cache layout (``<source>/.shizhen``)."""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from ..models import AppSettings


class CachePaths:
    """Resolves cache locations from the live source_dir setting.

    Returns ``None`` / raises exactly like the original CoreMixin helpers so
    behavior on an unconfigured source directory is unchanged.
    """

    def __init__(self, settings_provider: Callable[[], AppSettings]) -> None:
        self._settings = settings_provider

    def cache_root(self) -> Path | None:
        source = self._settings().source_dir
        if not source:
            return None
        return Path(source) / ".shizhen"

    def manifest_path(self) -> Path | None:
        root = self.cache_root()
        return None if root is None else self.checked(root / "manifest.json")

    def preview_dir(self, video_id: str) -> Path:
        self._validate_id(video_id)
        root = self._require_root()
        return self.checked(root / "previews" / video_id)

    def subtitle_dir(self, video_id: str) -> Path:
        self._validate_id(video_id)
        root = self._require_root()
        return self.checked(root / "subtitles" / video_id)

    def playback_dir(self) -> Path:
        return self.checked(self._require_root() / "playback")

    def playback_file(self, video_id: str) -> Path:
        self._validate_id(video_id)
        return self.checked(self.playback_dir() / f"{video_id}.mp4")

    @staticmethod
    def _validate_id(video_id: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{16}", video_id):
            raise RuntimeError("invalid video id")

    def checked(self, path: Path) -> Path:
        root = self._require_root()
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise RuntimeError("refused cache path outside cache root")
        return path

    def _require_root(self) -> Path:
        root = self.cache_root()
        if root is None:
            raise RuntimeError("source directory is not configured")
        if root.is_symlink():
            raise RuntimeError("refused symbolic link cache root")
        return root
