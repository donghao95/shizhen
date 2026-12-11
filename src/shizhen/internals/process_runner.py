"""Cancellable subprocess execution.

All ffmpeg/ffprobe-style commands funnel through :class:`ProcessRunner` so
that ``request_stop_all()`` (service shutdown, queue stop) can terminate
every in-flight encode, including live previews and playback remuxes that
run on API threadpool threads (fixes P2-8).
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable

from ..logging_utils import get_logger
from .constants import FFMPEG_ENCODE_TIMEOUT_SECONDS, QueueStopRequested


def child_environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name != "TRIM_API_TOKEN"}


def media_input_options() -> list[str]:
    if os.environ.get("SHIZHEN_FNOS_STORE") != "1":
        return []
    # The store handles local movie containers. Block playlist and concat
    # demuxers, which can issue additional reads outside the selected video.
    return ["-protocol_whitelist", "file,pipe", "-format_whitelist",
            "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts"]


class ProcessRunner:
    """Runs external commands with stop-event + deadline enforcement.

    Each ``run()`` registers its process under a unique key; a shared
    stop-requested predicate is checked up front, and every registered
    stop event can be set through :meth:`request_stop_all`.
    """

    def __init__(
        self,
        *,
        lock: threading.RLock,
        stop_requested: Callable[[], bool] | None = None,
        logger=None,
    ) -> None:
        self._lock = lock
        self._stop_requested = stop_requested or (lambda: False)
        self._logger = logger or get_logger("process")
        self._active: dict[str, tuple[subprocess.Popen[str], threading.Event]] = {}

    def set_stop_check(self, predicate: Callable[[], bool]) -> None:
        """依赖环（runner 先于 queue 构建）下，队列建好后补挂停止判定。"""
        self._stop_requested = predicate

    def request_stop_all(self) -> None:
        with self._lock:
            for _process, stop_event in self._active.values():
                stop_event.set()

    def _terminate(self, process: subprocess.Popen[str]) -> None:
        if os.name == "posix":
            # Each job owns its session/group. Terminating just the shell
            # leaves whisper / translation children running after cancellation.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def run(
        self,
        args: list[str],
        *,
        timeout: float | None = FFMPEG_ENCODE_TIMEOUT_SECONDS,
        key: str | None = None,
        check_stop: bool = True,
        shell: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command; raise QueueStopRequested on stop, RuntimeError on timeout.

        ``shell=True`` 时只取 ``args[0]`` 作为命令串（与 Popen 语义一致），
        供字幕命令模板复用同一条超时/取消通道。
        """
        if check_stop and self._stop_requested():
            raise QueueStopRequested("queue stopped by user")

        env = child_environment()
        if not shell and args and args[0] == "ffmpeg":
            args = [args[0], *media_input_options(), *args[1:]]
        process = subprocess.Popen(
            args,
            env=env,
            shell=shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            start_new_session=os.name == "posix",
        )
        registry_key = key or uuid.uuid4().hex
        stop_event = threading.Event()
        with self._lock:
            self._active[registry_key] = (process, stop_event)
            # 封住 Popen 到注册之间的窗口：若 stop 恰好在此间发生，
            # 复查一次，否则子进程会跑满整个 timeout 才被超时机制杀掉
            if check_stop and self._stop_requested():
                stop_event.set()

        # 持续排空管道，避免 ffmpeg stderr 堵满 PIPE 导致子进程卡死
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        def _drain(stream, chunks: list[str]) -> None:
            try:
                for line in stream:
                    chunks.append(line)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        readers = [
            threading.Thread(target=_drain, args=(process.stdout, stdout_chunks), daemon=True),
            threading.Thread(target=_drain, args=(process.stderr, stderr_chunks), daemon=True),
        ]
        for reader in readers:
            reader.start()

        deadline = time.monotonic() + timeout if timeout else None
        try:
            while True:
                if stop_event.is_set():
                    self._terminate(process)
                    for reader in readers:
                        reader.join(timeout=1)
                    raise QueueStopRequested("queue stopped by user")
                if deadline is not None and time.monotonic() >= deadline:
                    self._terminate(process)
                    for reader in readers:
                        reader.join(timeout=1)
                    raise RuntimeError(
                        f"command timed out after {timeout}s: {args[0] if args else '?'}"
                    )
                try:
                    process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            for reader in readers:
                reader.join(timeout=2)
            return subprocess.CompletedProcess(
                args,
                process.returncode,
                "".join(stdout_chunks),
                "".join(stderr_chunks),
            )
        finally:
            # Also reap background children of a shell that exited normally.
            if os.name == "posix":
                self._terminate(process)
            with self._lock:
                self._active.pop(registry_key, None)
