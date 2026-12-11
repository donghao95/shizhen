"""SSE state broadcasting: revision counting + subscriber fan-out."""
from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable

from ..logging_utils import get_logger


class StateBroadcaster:
    """Fans out serialized DashboardState payloads to SSE subscribers.

    ``build_payload`` 会做磁盘 I/O（逐张预览 stat、读字幕）。过去它在 notify()
    调用线程里同步构建，而队列/扫描的进度 tick 都在持有全局锁的状态下调用
    notify —— 等于每个进度 tick 都在锁内做磁盘 I/O，串行化所有 worker 并阻塞
    API。现在 notify() 只递增 revision 并唤醒独立的构建线程：payload 在
    不持任何锁的线程里构建，密集 tick 由构建节奏自然合并。
    """

    def __init__(
        self,
        *,
        lock: threading.RLock,
        build_payload: Callable[[], str],
    ) -> None:
        self._lock = lock
        self._build_payload = build_payload
        self._subscribers: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]] = {}
        self._counter = 0
        # Changes whenever the service process boots. Clients use it to reset
        # revision ordering after a restart instead of rejecting all new events.
        self.epoch = uuid.uuid4().hex
        self.revision = 0
        self._kick = threading.Event()
        self._closing = threading.Event()
        self._builder = threading.Thread(target=self._builder_loop, name="sse-payload-builder", daemon=True)
        self._builder.start()

    def close(self) -> None:
        self._closing.set()
        self._kick.set()
        self._builder.join(timeout=2)

    def subscribe(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str]) -> int:
        with self._lock:
            self._counter += 1
            subscriber_id = self._counter
            self._subscribers[subscriber_id] = (loop, queue)
            return subscriber_id

    def unsubscribe(self, subscriber_id: int) -> None:
        with self._lock:
            self._subscribers.pop(subscriber_id, None)

    @staticmethod
    def _push(queue: asyncio.Queue[str], payload: str) -> None:
        # Coalesce: drop stale pending payloads, keep only the latest.
        while not queue.empty():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    def notify(self) -> None:
        with self._lock:
            self.revision += 1
            has_subscribers = bool(self._subscribers)
        if has_subscribers:
            self._kick.set()

    def _builder_loop(self) -> None:
        while not self._closing.is_set():
            if not self._kick.wait(timeout=0.5):
                continue
            self._kick.clear()
            with self._lock:
                subscribers = list(self._subscribers.values())
            if not subscribers:
                continue
            try:
                # 构建期间的新 notify 只会再次 set(kick)，构建完成后按最新状态重画
                payload = self._build_payload()
                for loop, queue in subscribers:
                    loop.call_soon_threadsafe(self._push, queue, payload)
            except Exception:
                # 构建/扇出抛错不能让唯一的构建线程死掉——否则 SSE 永久静默
                get_logger("events").exception("sse payload build failed")
