"""ffprobe-based media metadata probing."""
from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path

from ..logging_utils import get_logger
from .constants import FFPROBE_TIMEOUT_SECONDS
from .media_meta import empty_media_meta, has_media_meta  # noqa: F401  (re-export)
from .process_runner import child_environment, media_input_options


def parse_frame_rate(value: object) -> float:
    """Parse ffprobe r_frame_rate like '30000/1001' or '25/1'."""
    if value is None:
        return 0.0
    text = str(value).strip()
    if not text or text == "0/0":
        return 0.0
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            num = float(num_s)
            den = float(den_s)
            if den == 0:
                return 0.0
            return round(num / den, 3)
        return float(text)
    except (TypeError, ValueError):
        return 0.0


class MediaProbe:
    """One ffprobe call for duration + stream/format metadata (info card)."""

    def __init__(self, log) -> None:
        self._log = log  # service._log(level, message, *, recent, exc_info)

    def ffprobe_media(self, path: Path) -> dict:
        logger = get_logger("probe")
        started = time.perf_counter()
        try:
            completed = subprocess.run(
                [
                    "ffprobe",
                    *media_input_options(),
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration,format_name,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
                    "-of",
                    "json",
                    str(path),
                ],
                env=child_environment(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                check=False,
                timeout=FFPROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            self._log(logging.WARNING, f"ffprobe timed out: path={path}", recent=True)
            return {}
        except OSError as exc:
            self._log(logging.WARNING, f"ffprobe failed to start: path={path} error={exc}", recent=True)
            return {}
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if completed.returncode != 0:
            self._log(
                logging.WARNING,
                f"ffprobe failed: path={path} rc={completed.returncode} {elapsed_ms}ms",
            )
            return {}
        try:
            payload = json.loads(completed.stdout or "{}")
        except json.JSONDecodeError:
            self._log(logging.WARNING, f"ffprobe returned invalid json: path={path}")
            return {}

        result = empty_media_meta()
        fmt = payload.get("format") or {}
        try:
            result["duration_seconds"] = float(fmt.get("duration") or 0.0)
        except (TypeError, ValueError):
            result["duration_seconds"] = 0.0
        format_name = str(fmt.get("format_name") or "")
        # mov,mp4,m4a,... → first token; keep it short for chips
        result["container"] = (format_name.split(",")[0] or "").strip()
        try:
            result["bitrate_bps"] = int(float(fmt.get("bit_rate") or 0))
        except (TypeError, ValueError):
            result["bitrate_bps"] = 0

        for stream in payload.get("streams") or []:
            if not isinstance(stream, dict):
                continue
            codec_type = stream.get("codec_type")
            if codec_type == "video" and not result["video_codec"]:
                result["video_codec"] = str(stream.get("codec_name") or "")
                try:
                    result["width"] = int(stream.get("width") or 0)
                    result["height"] = int(stream.get("height") or 0)
                except (TypeError, ValueError):
                    result["width"] = result["height"] = 0
                result["fps"] = parse_frame_rate(stream.get("r_frame_rate"))
                if result["duration_seconds"] <= 0:
                    try:
                        result["duration_seconds"] = float(stream.get("duration") or 0.0)
                    except (TypeError, ValueError):
                        pass
            elif codec_type == "audio" and not result["audio_codec"]:
                result["audio_codec"] = str(stream.get("codec_name") or "")
                try:
                    result["audio_sample_rate"] = int(stream.get("sample_rate") or 0)
                    result["audio_channels"] = int(stream.get("channels") or 0)
                except (TypeError, ValueError):
                    result["audio_sample_rate"] = result["audio_channels"] = 0
        logger.debug(
            "ffprobe ok: path=%s %sms dur=%.2f %dx%d v=%s a=%s fps=%.2f",
            path.name,
            elapsed_ms,
            result["duration_seconds"],
            result["width"],
            result["height"],
            result["video_codec"],
            result["audio_codec"],
            result["fps"],
        )
        return result
