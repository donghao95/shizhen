"""VAAPI probing, live preview encoding, playback remux."""
from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from ..models import AppSettings, LivePreviewResult, VideoEntry
from .cache_paths import CachePaths
from .constants import FFMPEG_ENCODE_TIMEOUT_SECONDS, VAAPI_RENDER_NODE, QueueStopRequested
from .fsutil import ensure_free_space
from .previews import PreviewCache
from .process_runner import ProcessRunner, child_environment
from .videos import VideoIndex


def preview_positions(duration: float, count: int) -> list[float]:
    """Evenly spaced screenshot timestamps shared by preview + live generation."""
    if duration <= 0:
        return [0.0 for _ in range(count)]
    segment = duration / (count + 1)
    return [segment * (idx + 1) for idx in range(count)]


def live_path(cache_paths: CachePaths, video_id: str, shot_name: str, seconds: int = 2, width: int = 480, crf: int = 28) -> Path:
    stem = Path(shot_name).stem
    # v2：修正 TS 源上 -ss 前置导致的音画不同步；旧缓存名不同会自动重生成
    version = "v2" if (seconds, width, crf) == (2, 480, 28) else f"v2.{seconds}s.{width}w.{crf}q"
    return cache_paths.preview_dir(video_id) / f"{stem}.live.{version}.mp4"


def delete_live_files(preview_dir: Path) -> None:
    if not preview_dir.is_dir():
        return
    for pattern in ("*.live.mp4", "*.live.v2.mp4", "*.live.v2.*q.mp4", "*.tmp.mp4"):
        for path in preview_dir.glob(pattern):
            try:
                path.unlink()
            except OSError:
                pass


class MediaPipeline:
    """Hardware accel probing + on-demand media generation."""

    def __init__(
        self,
        *,
        settings_provider: Callable[[], AppSettings],
        cache_paths: CachePaths,
        previews: PreviewCache,
        index: VideoIndex,
        runner: ProcessRunner,
        log,
        ensure_duration: Callable[[VideoEntry], float],
    ) -> None:
        self._settings = settings_provider
        self._paths = cache_paths
        self._previews = previews
        self._index = index
        self._runner = runner
        self._log = log
        self._ensure_duration = ensure_duration
        self._hwaccel_probe: bool | None = None

    # ---- VAAPI ----

    def _vaapi_device_available(self) -> bool:
        device = Path(VAAPI_RENDER_NODE)
        return device.exists() and os.access(device, os.R_OK | os.W_OK)

    def hwaccel_active(self) -> bool:
        if not self._settings().hardware_accel:
            return False
        if self._hwaccel_probe is None:
            if not self._vaapi_device_available():
                self._hwaccel_probe = False
                return False
            try:
                completed = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-init_hw_device",
                        f"vaapi=va:{VAAPI_RENDER_NODE}",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc=size=64x64:rate=1",
                        "-frames:v",
                        "1",
                        "-f",
                        "null",
                        "-",
                    ],
                    env=child_environment(),
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                self._hwaccel_probe = completed.returncode == 0
            except Exception:
                self._hwaccel_probe = False
                self._log(logging.WARNING, "hardware accel probe failed, fallback to cpu", recent=True, exc_info=True)
            if self._hwaccel_probe:
                self._log(logging.INFO, "hardware accel enabled: vaapi", recent=True)
        return bool(self._hwaccel_probe)

    def reset_hwaccel_probe(self) -> None:
        self._hwaccel_probe = None

    def mark_hwaccel_broken(self) -> None:
        """Called when an encode fails under VAAPI so later calls fall back to CPU."""
        self._hwaccel_probe = False

    def vaapi_input_args(self) -> list[str]:
        if not self.hwaccel_active():
            return []
        return ["-hwaccel", "vaapi", "-hwaccel_device", VAAPI_RENDER_NODE]

    @staticmethod
    def strip_vaapi_args(args: list[str]) -> list[str]:
        """去掉硬件加速输入参数（CPU 回落用）。"""
        filtered: list[str] = []
        skip_next = False
        for token in args:
            if skip_next:
                skip_next = False
                continue
            if token in {"-hwaccel", "-hwaccel_device"}:
                skip_next = True
                continue
            if token == VAAPI_RENDER_NODE:
                continue
            filtered.append(token)
        return filtered

    # ---- preview file resolution ----

    def preview_file(self, video_id: str, name: str) -> Path:
        video = self._index.find(video_id)
        if video is None:
            raise RuntimeError("video not found")
        safe_name = Path(name).name
        if safe_name != name or Path(safe_name).suffix.lower() not in {
            ".jpg", ".jpeg", ".png", ".webp", ".mp4"
        }:
            raise RuntimeError("preview not found")
        # Live clips are requested by their cache filename or the dedicated Live route.
        direct = self._paths.checked(self._paths.preview_dir(video_id) / safe_name)
        if direct.is_file() and direct.stat().st_size > 0:
            return direct
        raise RuntimeError("preview not found")

    # ---- live preview ----

    def ensure_live_preview(self, video_id: str, shot_name: str, seconds: int | None = None,
                            width: int | None = None, crf: int | None = None) -> LivePreviewResult:
        """按截图时间点生成约 2s 有声短片；已有缓存则直接复用。"""
        if not self._settings().live_preview:
            return LivePreviewResult(ready=False, error="live preview disabled")

        video = self._index.find(video_id)
        if video is None:
            return LivePreviewResult(ready=False, error="video not found")

        safe_name = Path(shot_name).name
        if safe_name != shot_name or Path(safe_name).suffix.lower() not in {
            ".jpg", ".jpeg", ".png", ".webp"
        }:
            return LivePreviewResult(ready=False, error="invalid preview name")

        source_shot = self._paths.checked(self._paths.preview_dir(video_id) / safe_name)
        if not source_shot.is_file():
            return LivePreviewResult(ready=False, error="preview not found")

        settings = self._settings()
        seconds = settings.live_duration_seconds if seconds is None else seconds
        width = settings.live_width if width is None else width
        crf = settings.live_crf if crf is None else crf
        live_url = f"api/item/{video_id}/live-media/{safe_name}?seconds={seconds}&width={width}&crf={crf}"
        live_target = self._paths.checked(live_path(self._paths, video_id, safe_name, seconds, width, crf))
        try:
            if (
                live_target.is_file()
                and live_target.stat().st_size > 0
                and live_target.stat().st_mtime >= source_shot.stat().st_mtime
            ):
                return LivePreviewResult(
                    ready=True,
                    url=live_url,
                )
        except OSError:
            pass

        if not video.path.is_file():
            return LivePreviewResult(ready=False, error="video file missing")

        try:
            duration = self._ensure_duration(video)
        except Exception as exc:  # noqa: BLE001
            return LivePreviewResult(ready=False, error=str(exc)[:200])

        # 与截图生成同一套时间点公式，按实际截图张数还原
        images = self._previews.files_for(video_id)
        shot_index = None
        for idx, path in enumerate(images, start=1):
            if path.name == safe_name:
                shot_index = idx
                break
        if shot_index is None:
            # 文件名 shot_NN 派生序号
            digits = "".join(ch for ch in Path(safe_name).stem if ch.isdigit())
            shot_index = int(digits) if digits else 1

        count = max(1, len(images) or shot_index)
        positions = preview_positions(duration, count)
        if 1 <= shot_index <= len(positions):
            position = positions[shot_index - 1]
        else:
            position = 0.0

        # Keep the original 1:3 split around the shot, clamped to the source.
        start = max(0.0, position - seconds / 4)
        end = position + 3 * seconds / 4
        if duration > 0:
            end = min(duration, end)
        if end <= start:
            end = start + 1.0
        clip_len = max(0.4, end - start)

        preview_dir = self._paths.preview_dir(video_id)
        preview_dir.mkdir(parents=True, exist_ok=True)
        # 加随机后缀：两个客户端同时请求同一张 Live 时不能共用同一个 tmp 名
        tmp = preview_dir / f"{live_target.stem}.{os.getpid()}.{uuid4().hex[:8]}.tmp.mp4"
        # TS/长片用「粗 seek + 精 seek」双段定位，避免 -ss 全前置造成音画偏移
        coarse = max(0.0, start - 2.0)
        precise = start - coarse
        args = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *self.vaapi_input_args(),
            "-ss",
            f"{coarse:.3f}",
            "-i",
            str(video.path),
            "-ss",
            f"{precise:.3f}",
            "-t",
            f"{clip_len:.3f}",
            "-fflags",
            "+genpts",
            "-avoid_negative_ts",
            "make_zero",
            "-vf",
            f"scale='max(2,trunc(min(iw,{width})/2)*2)':-2,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            str(crf),
            "-force_key_frames",
            f"expr:gte(t,{start:.3f})",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ac",
            "2",
            "-af",
            "aresample=async=1:first_pts=0",
            "-movflags",
            "+faststart",
            str(tmp),
        ]
        encode_started = time.monotonic()
        self._log(
            logging.DEBUG,
            f"live preview encode: video={video.path.name} shot={safe_name} start={start:.2f}s len={clip_len:.2f}s",
        )
        self._log(
            logging.INFO,
            f"live encode begin: {video.path.name} shot={safe_name} clip={clip_len:.2f}s",
        )

        def _cleanup_tmp() -> None:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        def _run_encode(attempt_args: list[str]):
            """跑一次编码；返回 (completed, error_result)，二者互斥。"""
            try:
                # 经 ProcessRunner 执行：停止队列/关闭服务时可终止在途编码（P2-8）
                return self._runner.run(attempt_args, timeout=FFMPEG_ENCODE_TIMEOUT_SECONDS), None
            except QueueStopRequested:
                _cleanup_tmp()
                return None, LivePreviewResult(ready=False, error="live encode stopped")
            except RuntimeError as exc:  # runner timeout
                _cleanup_tmp()
                return None, LivePreviewResult(ready=False, error=str(exc)[:300])
            except OSError as exc:
                _cleanup_tmp()
                return None, LivePreviewResult(ready=False, error=f"live encode failed to start: {exc}")

        completed, error = _run_encode(args)
        if error is None and completed is not None and completed.returncode != 0 and self.hwaccel_active():
            self.mark_hwaccel_broken()
            self._log(
                logging.WARNING,
                f"vaapi live encode failed, fallback cpu: {(completed.stderr or '').strip()[:200]}",
                recent=True,
            )
            completed, error = _run_encode(self.strip_vaapi_args(args))
        if error is not None:
            return error
        assert completed is not None
        if completed.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            _cleanup_tmp()
            detail = (completed.stderr or completed.stdout or "").strip()
            # ffmpeg stderr 带绝对路径/参数，只进日志；给上层的是无路径的短消息
            self._log(logging.WARNING, f"live encode failed: {detail[:500]}")
            return LivePreviewResult(ready=False, error="live encode failed")

        os.replace(tmp, live_target)
        elapsed = time.monotonic() - encode_started
        self._log(
            logging.INFO,
            f"live encode done: {video.path.name} shot={safe_name} elapsed={elapsed:.2f}s size={live_target.stat().st_size}",
        )
        return LivePreviewResult(
            ready=True,
            url=live_url,
        )

    def live_media_path(self, video_id: str, shot_name: str, seconds: int | None = None,
                            width: int | None = None, crf: int | None = None) -> Path:
        """按截图名定位 Live 缓存文件（供无扩展名 GET 接口使用）。"""
        video = self._index.find(video_id)
        if video is None:
            raise RuntimeError("video not found")
        safe_name = Path(shot_name).name
        if safe_name != shot_name or Path(safe_name).suffix.lower() not in {
            ".jpg", ".jpeg", ".png", ".webp"
        }:
            raise RuntimeError("preview not found")
        settings = self._settings()
        seconds = settings.live_duration_seconds if seconds is None else seconds
        width = settings.live_width if width is None else width
        crf = settings.live_crf if crf is None else crf
        live = live_path(self._paths, video_id, safe_name, seconds, width, crf)
        if not live.is_file() or live.stat().st_size <= 0:
            raise RuntimeError("live preview not ready")
        return self._paths.checked(live)

    # ---- playback remux ----

    def playback_file(self, video_id: str) -> Path:
        """把源视频 remux 成浏览器可播的 mp4，并返回本地缓存路径。

        首次访问会用 ffmpeg -c copy 落盘缓存；之后直接复用。
        FileResponse 自带 Range，前端 <video> 可拖进度。
        """
        video = self._index.find(video_id)
        if video is None:
            raise RuntimeError("video not found")
        if not video.path.is_file():
            raise RuntimeError("video file missing")

        playback_dir = self._paths.playback_dir()
        playback_dir.mkdir(parents=True, exist_ok=True)
        target = self._paths.playback_file(video_id)
        try:
            if (
                target.is_file()
                and target.stat().st_size > 0
                and target.stat().st_mtime >= video.path.stat().st_mtime
            ):
                return target
        except OSError:
            pass

        # remux 是 -c copy，产物 ≈ 源文件大小；不预检的话，点开一个大文件就能写满盘
        try:
            needed = video.path.stat().st_size
        except OSError:
            needed = 0
        ensure_free_space(playback_dir, needed)

        tmp = playback_dir / f"{video_id}.{os.getpid()}.{uuid4().hex[:8]}.tmp.mp4"
        remux_started = time.monotonic()
        self._log(
            logging.INFO,
            f"playback remux begin: {video.path.name} id={video_id}",
        )
        args = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video.path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
        ]
        # MPEG-TS 的 AAC 需要 bitstream filter 才能进 MP4
        if video.path.suffix.lower() in {".ts", ".m2ts", ".mts"}:
            args.extend(["-bsf:a", "aac_adtstoasc"])
        args.append(str(tmp))
        try:
            # 经 ProcessRunner 执行：停止队列/关闭服务时可终止在途 remux（P2-8）
            completed = self._runner.run(args, timeout=FFMPEG_ENCODE_TIMEOUT_SECONDS)
        except QueueStopRequested as exc:
            _unlink(tmp)
            raise RuntimeError("playback remux stopped by user") from exc
        except RuntimeError:
            _unlink(tmp)
            raise
        except OSError as exc:
            _unlink(tmp)
            raise RuntimeError(f"playback remux failed to start: {exc}") from exc
        if completed.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            _unlink(tmp)
            detail = (completed.stderr or completed.stdout or "").strip()
            # stderr 带源/目标绝对路径与 ffmpeg 参数，只进日志；用户文案保持无路径
            self._log(logging.WARNING, f"playback remux failed: {detail[:500]}")
            raise RuntimeError("playback remux failed")
        os.replace(tmp, target)
        elapsed = time.monotonic() - remux_started
        self._log(
            logging.INFO,
            f"playback remux done: {video.path.name} elapsed={elapsed:.2f}s size={target.stat().st_size}",
        )
        return target


def _unlink(path: Path) -> None:
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass
