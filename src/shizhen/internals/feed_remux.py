"""Finite source-copy or lightweight fragments; no files or full-video copies."""
from __future__ import annotations

import asyncio
import re
import struct
import threading
from fractions import Fraction
from pathlib import Path

from .feed_encoding import AUDIO_ARGS, VIDEO_FILTER, video_args

MAX_FRAGMENT_BYTES = 16 * 1024 * 1024
FRAGMENT_SECONDS = 8.0
PREROLL_SECONDS = 4.0
TIMELINE_SHIFT = 10
FRAGMENT_TIMEOUT_SECONDS = 12


def codec_string(stream: dict) -> str:
    try:
        data = b"".join(bytes.fromhex(line.split(":", 1)[1].strip().split("  ", 1)[0])
                        for line in str(stream.get("extradata", "")).splitlines() if ":" in line)
        units = re.split(b"\x00\x00\x00?\x01", data)
        if stream.get("codec_name") == "h264":
            sps = next(n for n in units if len(n) >= 4 and n[0] & 31 == 7)
            return "avc1." + sps[1:4].hex().upper()
        if stream.get("codec_name") == "hevc":
            sps = next(n for n in units if len(n) >= 15 and (n[0] >> 1) & 63 == 33)
            rbsp = sps[2:].replace(b"\x00\x00\x03", b"\x00\x00")
            profile = rbsp[1]
            space = ["", "A", "B", "C"][profile >> 6]
            compatibility = int(f"{int.from_bytes(rbsp[2:6], 'big'):032b}"[::-1], 2)
            constraints = rbsp[6:12].rstrip(b"\x00")
            suffix = "".join(f".{b:02X}" for b in constraints)
            return f"hvc1.{space}{profile & 31}.{compatibility}.{'H' if profile & 32 else 'L'}{rbsp[12]}{suffix}"
    except (ValueError, StopIteration, IndexError):
        pass
    return ""


def boxes(data: bytearray, start: int, end: int):
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, start)
        if size < 8 or start + size > end:
            raise RuntimeError("invalid media fragment")
        yield kind, start + 8, start + size
        start += size


def restore_timestamps(data: bytearray, clocks: dict[int, Fraction], first_dts: dict[int, int]) -> bytes:
    """MP4 muxing resets each track to zero. Restore original DTS per track.

    A common positive shift represents negative initial DTS in unsigned tfdt;
    the player's timestampOffset removes it again, retaining source PTS/sync.
    """
    scales = {}
    for kind, begin, end in boxes(data, 0, len(data)):
        if kind != b"moov":
            continue
        for child, a, b in boxes(data, begin, end):
            if child != b"trak":
                continue
            track_id = scale = None
            for field, c, d in boxes(data, a, b):
                if field == b"tkhd":
                    track_id = struct.unpack_from(">I", data, c + (20 if data[c] else 12))[0]
                if field == b"mdia":
                    for leaf, e, _ in boxes(data, c, d):
                        if leaf == b"mdhd":
                            scale = struct.unpack_from(">I", data, e + (20 if data[e] else 12))[0]
            if track_id is not None and scale:
                scales[track_id] = scale
    for kind, begin, end in boxes(data, 0, len(data)):
        if kind != b"moof":
            continue
        for child, a, b in boxes(data, begin, end):
            if child != b"traf":
                continue
            fields = list(boxes(data, a, b))
            track = next(struct.unpack_from(">I", data, c + 4)[0] for name, c, _ in fields if name == b"tfhd")
            index = track - 1
            if track not in scales or index not in clocks or index not in first_dts:
                raise RuntimeError("missing media timestamps")
            offset = round((first_dts[index] * clocks[index] + TIMELINE_SHIFT) * scales[track])
            for name, c, _ in fields:
                if name == b"tfdt":
                    fmt = ">Q" if data[c] else ">I"
                    original = struct.unpack_from(fmt, data, c + 4)[0]
                    if original + offset < 0:
                        raise RuntimeError("unsupported media timestamps")
                    struct.pack_into(fmt, data, c + 4, original + offset)
    if not scales or not first_dts:
        raise RuntimeError("empty media fragment")
    return bytes(data)


class FeedRemux:
    def __init__(self) -> None:
        self._slots = threading.BoundedSemaphore(2)
        self._lock = threading.Lock()
        self._closed = False
        self._processes = set()
        self._active_sources: set[Path] = set()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for process in self._processes:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

    async def fragment(self, path: Path, manifest: dict, start: float, disconnected, *, lightweight: bool = False) -> bytes:
        if not self._slots.acquire(blocking=False):
            raise RuntimeError("feed remux busy")
        process = None
        monitor = None
        readers = []
        registered = False
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("feed remux closed")
                if path in self._active_sources:
                    raise RuntimeError("feed remux busy")
                self._active_sources.add(path)
                registered = True
            video_index = manifest["remux_video_index"]
            audio_index = manifest["remux_audio_index"]
            maps = ["-map", f"0:{video_index}"]
            if audio_index is not None:
                maps += ["-map", f"0:{audio_index}"]
            end = str(min(start + FRAGMENT_SECONDS, manifest["duration_seconds"] + .1))
            args = ["ffmpeg", "-nostdin", "-v", "error", "-copyts", "-start_at_zero", "-ss",
                    str(max(0, start - PREROLL_SECONDS)), "-i", str(path), "-to", end, *maps]
            audio_args = AUDIO_ARGS if audio_index is not None else []
            if lightweight:
                # Decode with source preroll, but send only ~1s of encoded
                # overlap. Re-sending all 4s would consume the 300KB/s budget.
                trim = max(0, start - 1)
                vf = f"trim=start={trim}," + VIDEO_FILTER
                if audio_index is not None:
                    audio_args = [*audio_args, "-af", f"atrim=start={trim}"]
                encoded = video_args(fragment=True)
                encoded[encoded.index("-vf") + 1] = vf
                args += [*encoded, *audio_args]
            else:
                args += ["-c", "copy"]
            if audio_index is not None and not lightweight:
                args += ["-bsf:a", "aac_adtstoasc"]
            if manifest["video_tracks"][0]["codec_name"] == "hevc" and not lightweight:
                args += ["-tag:v", "hvc1"]
            args += ["-avoid_negative_ts", "disabled", "-use_editlist", "0", "-movflags",
                     "empty_moov+delay_moov+default_base_moof+frag_keyframe",
                     "-f", "mp4", "pipe:1", "-to", end, *maps]
            if lightweight:
                # No B frames in the MP4 encoder: raw filtered PTS is its DTS.
                # Audio uses identical AAC settings in both outputs.
                args += ["-vf", vf, "-c:v", "rawvideo", "-threads", "1", "-pix_fmt", "yuv420p", *audio_args]
            else:
                args += ["-c", "copy"]
            args += ["-f", "framecrc", "pipe:2"]
            process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            with self._lock:
                self._processes.add(process)
                if self._closed:
                    process.kill()
            data = bytearray()
            clocks, first_dts = {}, {}

            async def read_media():
                while chunk := await process.stdout.read(65536):
                    data.extend(chunk)
                    if len(data) > MAX_FRAGMENT_BYTES:
                        raise RuntimeError("feed fragment exceeds budget")

            async def read_clocks():
                # Drain stderr without retaining FFmpeg diagnostics/private paths.
                while line := await process.stderr.readline():
                    match = re.match(rb"#tb (\d+): (\d+)/(\d+)", line)
                    if match:
                        i, num, den = map(int, match.groups())
                        clocks[i] = Fraction(num, den)
                    elif match := re.match(rb"(\d+),\s*(-?\d+),", line):
                        i, dts = map(int, match.groups())
                        first_dts.setdefault(i, dts)

            async def collect():
                readers.extend([asyncio.create_task(read_media()), asyncio.create_task(read_clocks())])
                await asyncio.gather(*readers)
                if await process.wait() != 0:
                    raise RuntimeError("feed remux failed")

            async def watch_disconnect():
                while process.returncode is None:
                    if await disconnected():
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                        return
                    await asyncio.sleep(.15)

            monitor = asyncio.create_task(watch_disconnect())
            await asyncio.wait_for(collect(), timeout=30 if lightweight else FRAGMENT_TIMEOUT_SECONDS)
            return restore_timestamps(data, clocks, first_dts)
        except (TimeoutError, OSError) as exc:
            raise RuntimeError("feed remux failed or timed out") from exc
        finally:
            if monitor is not None:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
            if process is not None:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            if process is not None:
                # A killed child can still have a full stdout pipe. Drain it
                # before waiting, without retaining any more media/diagnostics.
                async def discard(stream):
                    while await stream.read(65536):
                        pass

                await asyncio.gather(discard(process.stdout), discard(process.stderr), process.wait())
                with self._lock:
                    self._processes.discard(process)
            if registered:
                with self._lock:
                    self._active_sources.discard(path)
            self._slots.release()
