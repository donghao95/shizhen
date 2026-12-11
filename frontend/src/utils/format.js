/** 纯格式化工具（无 DOM、无状态），自旧版 static/js/util.js 移植。 */

export function secondsToHuman(seconds) {
  const total = Math.round(seconds || 0);
  const h = String(Math.floor(total / 3600)).padStart(2, "0");
  const m = String(Math.floor((total % 3600) / 60)).padStart(2, "0");
  const s = String(total % 60).padStart(2, "0");
  return `${h}:${m}:${s}`;
}

export function clampScreenshotCount(value) {
  if (!Number.isFinite(value)) {
    return 4;
  }
  return Math.max(1, Math.min(12, Math.round(value)));
}

export function formatBytes(bytes) {
  if (!bytes || bytes < 0) {
    return "0 B";
  }
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value >= 10 || index === 0 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
}

export function middleEllipsis(text, max = 42) {
  const value = String(text || "");
  if (value.length <= max) {
    return value;
  }
  const keep = Math.max(6, Math.floor((max - 1) / 2));
  return `${value.slice(0, keep)}…${value.slice(-keep)}`;
}

export function shortFileName(pathOrName) {
  const parts = String(pathOrName || "").split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || String(pathOrName || "");
}

export function parentDirName(path) {
  if (!path) return "";
  const parts = String(path).split(/[\\/]/).filter(Boolean);
  if (parts.length >= 2) {
    return parts[parts.length - 2];
  }
  return parts[0] || "";
}

export function formatResolution(width, height) {
  const w = Number(width) || 0;
  const h = Number(height) || 0;
  if (!w || !h) return "";
  return `${w}×${h}`;
}

export function formatFps(fps) {
  const value = Number(fps) || 0;
  if (!value) return "";
  return `${value % 1 === 0 ? value : value.toFixed(2)}fps`;
}

export function formatBitrate(bps) {
  const value = Number(bps) || 0;
  if (!value) return "";
  if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 0 : 1)} Mbps`;
  }
  if (value >= 1000) {
    return `${Math.round(value / 1000)} kbps`;
  }
  return `${value} bps`;
}

const CONTAINER_LABELS = {
  mpegts: "TS",
  mov: "MP4",
  mp4: "MP4",
  matroska: "MKV",
  webm: "WebM",
  avi: "AVI",
  flv: "FLV",
  asf: "ASF",
};

export function formatContainer(name) {
  const raw = String(name || "").trim();
  if (!raw) return "";
  return CONTAINER_LABELS[raw.toLowerCase()] || raw.toUpperCase();
}

export function formatCodecName(name) {
  const raw = String(name || "").trim();
  if (!raw) return "";
  const map = {
    h264: "H.264",
    hevc: "H.265",
    h265: "H.265",
    av1: "AV1",
    vp9: "VP9",
    vp8: "VP8",
    mpeg4: "MPEG-4",
    mpeg2video: "MPEG-2",
    aac: "AAC",
    mp3: "MP3",
    ac3: "AC3",
    eac3: "EAC3",
    opus: "Opus",
    vorbis: "Vorbis",
    flac: "FLAC",
    pcm_s16le: "PCM",
  };
  return map[raw.toLowerCase()] || raw.toUpperCase();
}

export function formatAudioStream(codec, sampleRate, channels) {
  const parts = [];
  const codecLabel = formatCodecName(codec);
  if (codecLabel) parts.push(codecLabel);
  const rate = Number(sampleRate) || 0;
  if (rate) {
    parts.push(rate >= 1000 ? `${(rate / 1000).toFixed(rate % 1000 === 0 ? 0 : 1)}kHz` : `${rate}Hz`);
  }
  const ch = Number(channels) || 0;
  if (ch === 1) parts.push("单声道");
  else if (ch === 2) parts.push("立体声");
  else if (ch > 2) parts.push(`${ch}ch`);
  return parts.join(" ");
}

export function buildMediaMetaParts(video) {
  const parts = [];
  if (!video) return parts;
  if (video.index && video.total) parts.push(`${video.index} / ${video.total}`);
  if (video.size_bytes) parts.push(formatBytes(video.size_bytes));
  if (video.duration_seconds > 0) parts.push(secondsToHuman(video.duration_seconds));
  const resolution = formatResolution(video.width, video.height);
  if (resolution) parts.push(resolution);
  const vcodec = formatCodecName(video.video_codec);
  if (vcodec) parts.push(vcodec);
  const fps = formatFps(video.fps);
  if (fps) parts.push(fps);
  const container = formatContainer(video.container);
  if (container) parts.push(container);
  return parts;
}

export function buildMediaDetailLines(video) {
  const lines = [];
  if (!video) return lines;
  const bitrate = formatBitrate(video.bitrate_bps);
  const audio = formatAudioStream(video.audio_codec, video.audio_sample_rate, video.audio_channels);
  if (bitrate || audio) {
    lines.push([bitrate, audio].filter(Boolean).join(" · "));
  }
  if (video.source_path) {
    lines.push(`目录：${parentDirName(video.source_path)}`);
  }
  if (video.video_id) {
    lines.push(`ID ${video.video_id}`);
  }
  return lines;
}

export function formatAgo(ts) {
  if (!ts) return "";
  const sec = Math.max(0, Math.round((Date.now() - ts) / 1000));
  if (sec < 5) return "刚刚";
  if (sec < 60) return `${sec}s 前`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min} 分钟前`;
  return `${Math.floor(min / 60)} 小时前`;
}
