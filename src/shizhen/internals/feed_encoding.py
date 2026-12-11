"""Shared quality envelope for first-minute proxies and seek windows."""
ENCODING_VERSION = 2
VIDEO_FILTER = (
    "scale=w='min(1280,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,"
    "fps='min(30,source_fps)'"
)
AUDIO_ARGS = ["-c:a", "aac", "-b:a", "96k"]


def video_args(*, fragment: bool = False) -> list[str]:
    args = ["-vf", VIDEO_FILTER, "-c:v", "libx264", "-preset", "veryfast", "-threads", "2", "-crf", "23",
            "-maxrate", "1400k", "-bufsize", "2800k", "-pix_fmt", "yuv420p", "-profile:v", "main",
            "-level:v", "3.1", "-g", "48"]
    if fragment:
        args += ["-bf", "0"]
    return args
