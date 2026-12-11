// Source-copy or lightweight fMP4 windows retain the full media timeline.
// All timestamps use the original media timeline; no whole-file downloads.
const SHIFT = 10;
const MediaSourceType = () => window.MediaSource;

export function canRemux(mime) {
  return Boolean(MediaSourceType()?.isTypeSupported(mime));
}

export class FeedRemuxPlayer {
  constructor({ video, manifest, fragmentUrl, setSource, onError, firstFragment = null }) {
    Object.assign(this, { video, manifest, fragmentUrl, setSource, onError });
    this.session = null;
    this.firstFragment = firstFragment;
    this.disposed = false;
    this.onTime = () => { void this.pump(); };
    video.addEventListener("timeupdate", this.onTime);
  }

  releaseSession() {
    const s = this.session;
    this.session = null;
    if (!s) return;
    s.controller.abort();
    if (s.url) URL.revokeObjectURL(s.url);
  }
  destroy() {
    this.disposed = true;
    this.releaseSession();
    this.video.removeEventListener("timeupdate", this.onTime);
  }
  isCurrent(s) { return !this.disposed && this.session === s && !s.controller.signal.aborted; }

  waitEvent(target, event, signal, run) {
    return new Promise((resolve, reject) => {
      const clean = () => { target.removeEventListener(event, done); target.removeEventListener("error", fail); signal.removeEventListener("abort", abort); };
      const done = () => { clean(); resolve(); };
      const fail = () => { clean(); reject(new Error("浏览器暂时无法播放此视频")); };
      const abort = () => { clean(); reject(new DOMException("cancelled", "AbortError")); };
      if (signal.aborted) { abort(); return; }
      target.addEventListener(event, done, { once: true });
      target.addEventListener("error", fail, { once: true });
      signal.addEventListener("abort", abort, { once: true });
      try { run?.(); } catch (error) { clean(); reject(error); }
    });
  }

  async start(target, autoPlay) {
    target = Math.min(Math.max(0, Number(target) || 0), Math.max(0, this.manifest.duration_seconds - .1));
    this.playIntent = autoPlay;
    this.starting = true;
    this.video.pause();
    this.releaseSession();
    const s = { controller: new AbortController(), source: new (MediaSourceType())(), loading: false, cursor: 0 };
    this.session = s;
    s.url = URL.createObjectURL(s.source);
    const open = this.waitEvent(s.source, "sourceopen", s.controller.signal);
    this.setSource(s.url);
    await open;
    if (!this.isCurrent(s)) return;
    s.source.duration = this.manifest.duration_seconds;
    s.buffer = s.source.addSourceBuffer(this.manifest.mime_type);
    s.buffer.timestampOffset = -SHIFT;
    await this.load(s, target);
    if (!this.isCurrent(s)) return;
    const ranges = s.buffer.buffered;
    if (!ranges.length || target > ranges.end(ranges.length - 1) || ranges.start(0) > target + .5) {
      throw new Error("暂无法定位此处，可重试或查看截图");
    }
    this.video.currentTime = Math.max(target, ranges.start(0));
    this.starting = false;
    if (autoPlay && !document.hidden) {
      try { await this.video.play(); } catch (_) { /* Keep the explicit play button. */ }
    }
  }

  async fetchFragment(s, start) {
    if (this.firstFragment && Math.abs(this.firstFragment.start - start) < .1) {
      const data = this.firstFragment.data;
      this.firstFragment = null;
      return data;
    }
    for (let retry = 0; retry < 3; retry++) {
      if (!this.isCurrent(s)) throw new DOMException("cancelled", "AbortError");
      const controller = new AbortController();
      const abort = () => controller.abort();
      s.controller.signal.addEventListener("abort", abort, { once: true });
      const timer = setTimeout(abort, this.fragmentUrl.includes("lightweight=true") ? 40000 : 25000);
      try {
        const url = new URL(this.fragmentUrl, document.baseURI);
        url.searchParams.set("start", start);
        const response = await fetch(url, { signal: controller.signal, credentials: "same-origin" });
        if (response.status === 503 && retry < 2) { await new Promise(resolve => setTimeout(resolve, 300 * (retry + 1))); continue; }
        if (!response.ok) throw new Error("视频播放暂不可用，请稍后重试或查看截图");
        const data = await response.arrayBuffer();
        if (data.byteLength > 16 * 1024 * 1024) throw new Error("此视频片段超过播放预算，可查看截图");
        return data;
      } catch (error) {
        if (!s.controller.signal.aborted && error.name === "AbortError") throw new Error("视频加载超时，可查看截图");
        throw error;
      } finally { clearTimeout(timer); s.controller.signal.removeEventListener("abort", abort); }
    }
  }

  async load(s, target) {
    s.loading = true;
    try {
      const data = await this.fetchFragment(s, target);
      if (!this.isCurrent(s)) return;
      await this.waitEvent(s.buffer, "updateend", s.controller.signal, () => s.buffer.appendBuffer(data));
      if (!this.isCurrent(s)) return;
      const ranges = s.buffer.buffered;
      if (!ranges.length) throw new Error("浏览器暂时无法播放此视频");
      const end = ranges.end(ranges.length - 1);
      if (end < target + .01) throw new Error("视频时间轴异常，可查看截图");
      s.cursor = end;
      const trim = this.video.currentTime - 6;
      if (trim > 0 && ranges.start(0) < trim && !s.buffer.updating) {
        await this.waitEvent(s.buffer, "updateend", s.controller.signal, () => s.buffer.remove(0, trim));
      }
      if (this.isCurrent(s) && s.cursor >= this.manifest.duration_seconds - .15 && s.source.readyState === "open") s.source.endOfStream();
    } finally { s.loading = false; }
  }

  async pump() {
    const s = this.session;
    if (!s || !this.isCurrent(s) || s.loading || !s.buffer || s.source.readyState !== "open" || this.video.paused) return;
    const ahead = this.fragmentUrl.includes("lightweight=true") ? 12 : 6;
    if (s.cursor - this.video.currentTime >= ahead || s.cursor >= this.manifest.duration_seconds - .15) return;
    try { await this.load(s, Math.max(0, s.cursor - .025)); }
    catch (error) { if (this.isCurrent(s)) this.onError(error); }
  }
}
