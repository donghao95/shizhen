"""Durable per-source manifest (preview files, media metadata, flags)."""
from __future__ import annotations

import threading
from collections.abc import Callable

from ..manifest import ManifestStore
from ..models import ManifestEntry, VideoEntry
from .cache_paths import CachePaths
from .media_meta import apply_media_meta, copy_media_meta


class ManifestLedger:
    """Owns the ManifestStore + in-memory entries for the current source dir.

    All mutations serialize on the shared service lock so parallel preview
    workers and rapid user actions cannot lose entries; saves notify after
    the durable write completes.
    """

    def __init__(
        self,
        *,
        lock: threading.RLock,
        cache_paths: CachePaths,
        notify: Callable[[], None],
    ) -> None:
        self._lock = lock
        self._cache_paths = cache_paths
        self._notify = notify
        self._store: ManifestStore | None = None
        self.entries: dict[str, ManifestEntry] = {}

    @property
    def store(self) -> ManifestStore | None:
        return self._store

    def rebind(self, store: ManifestStore | None, entries: dict[str, ManifestEntry]) -> None:
        """Swap the backing store + entries (used after a scan)."""
        with self._lock:
            self._store = store
            self.entries = entries

    def reload(self) -> None:
        """(Re)load the manifest for the current source_dir; clears if unset."""
        manifest_path = self._cache_paths.manifest_path()
        if manifest_path is None:
            self.rebind(None, {})
            return
        store = ManifestStore(manifest_path)
        self.rebind(store, store.load())

    def entry_for(self, video: VideoEntry) -> ManifestEntry:
        """Get or create the manifest entry for a video (under lock)."""
        with self._lock:
            entry = self.entries.get(video.video_id)
            if entry is None:
                entry = ManifestEntry(video_path=str(video.path))
                self.entries[video.video_id] = entry
            return entry

    def save(self) -> None:
        with self._lock:
            store = self._store
            if store is None:
                return
            store.save(self.entries)
        self._notify()

    def apply_media_meta(self, video: VideoEntry, meta: dict, *, save: bool = True) -> None:
        """Write probe results onto the video entry + manifest, then save.

        save=False 供批量探测复用：逐条应用、由调用方最后统一落盘一次（P1-14）。
        """
        if not meta:
            return
        with self._lock:
            apply_media_meta(video, meta)
            entry = self.entry_for(video)
            copy_media_meta(video, entry)
            if save:
                self.save()
