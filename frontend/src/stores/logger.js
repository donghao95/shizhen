// ── 客户端调试日志 ─────────────────────────────────────────────
// 只保留今天；localStorage 缓冲（上限约 800 条）；可导出到 NAS / 手动清除；
// 同步写 console，便于排查「前几条流畅、之后加载」这类现场问题。

const DEBUG_LOG_KEY = "shizhen_debug_log_v2";
const DEBUG_LOG_MAX_ENTRIES = 800;
const DEBUG_LOG_SAVE_DEBOUNCE_MS = 500;

/** 本次页面会话 id；刷新会换，便于在同一天日志里切开多次打开。 */
export const DEBUG_SESSION_ID = (() => {
  try {
    return (
      globalThis.crypto?.randomUUID?.().slice(0, 8) ||
      `${Date.now().toString(36)}${Math.floor(Math.random() * 1e4).toString(36)}`
    );
  } catch (_) {
    return `${Date.now().toString(36)}`;
  }
})();

function localDayKey(date = new Date()) {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function formatLogClock(ts) {
  const d = new Date(ts);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  const ms = String(d.getMilliseconds()).padStart(3, "0");
  return `${hh}:${mm}:${ss}.${ms}`;
}

function stringifyLogArg(arg) {
  if (arg === null || arg === undefined) return String(arg);
  if (typeof arg === "string") return arg;
  if (arg instanceof Error) return `${arg.name}: ${arg.message}`;
  if (typeof arg === "object") {
    try {
      return JSON.stringify(arg);
    } catch (_) {
      return String(arg);
    }
  }
  return String(arg);
}

export const logger = {
  _buffer: [],
  _saveTimer: null,
  _ready: false,

  init() {
    if (this._ready) return;
    this._ready = true;
    try {
      const raw = localStorage.getItem(DEBUG_LOG_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        const today = localDayKey();
        this._buffer = Array.isArray(parsed) ? parsed.filter((entry) => entry && entry.d === today) : [];
        if (this._buffer.length > DEBUG_LOG_MAX_ENTRIES) {
          this._buffer = this._buffer.slice(-DEBUG_LOG_MAX_ENTRIES);
        }
      }
    } catch (_) {
      this._buffer = [];
    }
    this.info(
      "[boot]",
      "session",
      DEBUG_SESSION_ID,
      "day",
      localDayKey(),
      "kept",
      this._buffer.length,
      "ua",
      navigator.userAgent || "-",
      "vw",
      window.innerWidth,
      "x",
      window.innerHeight,
    );
    this._pruneOtherDays();
  },

  _pruneOtherDays() {
    const today = localDayKey();
    this._buffer = this._buffer.filter((entry) => entry && entry.d === today);
  },

  _scheduleSave() {
    if (this._saveTimer) return;
    this._saveTimer = window.setTimeout(() => {
      this._saveTimer = null;
      this._flushSave();
    }, DEBUG_LOG_SAVE_DEBOUNCE_MS);
  },

  _flushSave() {
    try {
      localStorage.setItem(DEBUG_LOG_KEY, JSON.stringify(this._buffer));
    } catch (_) {
      // localStorage 满则裁掉一半再写
      try {
        this._buffer = this._buffer.slice(-Math.floor(DEBUG_LOG_MAX_ENTRIES / 2));
        localStorage.setItem(DEBUG_LOG_KEY, JSON.stringify(this._buffer));
      } catch (__) {
        /* give up silently */
      }
    }
  },

  _append(level, args) {
    const now = Date.now();
    const msg = args.map(stringifyLogArg).join(" ");
    const entry = { t: now, d: localDayKey(new Date(now)), lv: level, m: msg };
    this._buffer.push(entry);
    // 跨天了才需要裁剪；逐条全量 filter 在 800 条缓冲上是无谓开销
    const todayKey = entry.d;
    if (todayKey !== this._lastPrunedDay) {
      this._pruneOtherDays();
      this._lastPrunedDay = todayKey;
    }
    if (this._buffer.length > DEBUG_LOG_MAX_ENTRIES) {
      this._buffer = this._buffer.slice(-DEBUG_LOG_MAX_ENTRIES);
    }
    this._scheduleSave();
    const prefix = `[shizhen ${level}]`;
    if (level === "ERROR") console.error(prefix, ...args);
    else if (level === "WARN") console.warn(prefix, ...args);
    else if (level === "INFO") console.info(prefix, ...args);
    else console.debug(prefix, ...args);
  },

  debug(...args) {
    this._append("DEBUG", args);
  },
  info(...args) {
    this._append("INFO", args);
  },
  warn(...args) {
    this._append("WARN", args);
  },
  error(...args) {
    this._append("ERROR", args);
  },

  /** 带耗时的 span：logger.time("nav") ... end() */
  time(label) {
    const start = performance.now();
    let ended = false;
    return {
      end: (...extra) => {
        if (ended) return;
        ended = true;
        const ms = Math.round(performance.now() - start);
        this.debug(`[span ${label}]`, `${ms}ms`, ...extra);
        return ms;
      },
    };
  },

  stats() {
    this._pruneOtherDays();
    return {
      day: localDayKey(),
      count: this._buffer.length,
      max: DEBUG_LOG_MAX_ENTRIES,
      oldest: this._buffer[0]?.t || 0,
      newest: this._buffer[this._buffer.length - 1]?.t || 0,
    };
  },

  exportText() {
    this._pruneOtherDays();
    return this._buffer.map((entry) => `${formatLogClock(entry.t)} | ${entry.lv.padEnd(5)} | ${entry.m}`).join("\n");
  },

  clear() {
    this._buffer = [];
    try {
      localStorage.removeItem(DEBUG_LOG_KEY);
    } catch (_) {
      /* ignore */
    }
    if (this._saveTimer) {
      window.clearTimeout(this._saveTimer);
      this._saveTimer = null;
    }
    this.info("[log]", "cleared by user");
  },
};

logger.init();

export function formatLogClockFor(entryTs) {
  return formatLogClock(entryTs);
}
