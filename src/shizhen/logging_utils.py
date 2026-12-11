from __future__ import annotations

import logging
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "shizhen"

# 服务端主日志：单文件 2MB × 3 备份 ≈ 上限 8MB
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# 客户端导出快照：只保留最近 7 天且不超过 20 份
DEBUG_EXPORT_DIR_NAME = "debug-exports"
DEBUG_EXPORT_KEEP_DAYS = 7
DEBUG_EXPORT_KEEP_MAX = 20


def configure_logging(log_dir: Path) -> logging.Logger:
    """在 log_dir 下配置滚动文件日志；可重复调用（幂等）。"""
    logger = logging.getLogger(LOGGER_NAME)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "shizhen.log"

    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    # HTTP 中间件只保留慢请求/失败；每请求完成行是 DEBUG，不需要进文件。
    # 文件 handler 保持 DEBUG 以保留业务调试行
    logging.getLogger(f"{LOGGER_NAME}.api").setLevel(logging.INFO)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(threadName)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    existing_file_handler = None
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == log_path:
            existing_file_handler = handler
            break

    if existing_file_handler is None:
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    if not any(
        isinstance(handler, logging.StreamHandler) and not isinstance(handler, RotatingFileHandler)
        for handler in logger.handlers
    ):
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    logger.debug("logging configured: %s", log_path)
    return logger


def get_logger(name: str | None = None) -> logging.Logger:
    base_name = LOGGER_NAME if not name else f"{LOGGER_NAME}.{name}"
    return logging.getLogger(base_name)


def purge_debug_exports(log_dir: Path, *, keep_days: int = DEBUG_EXPORT_KEEP_DAYS, keep_max: int = DEBUG_EXPORT_KEEP_MAX) -> int:
    """清理过期客户端导出快照；返回删除个数。启动与每次导出后调用。"""
    export_dir = Path(log_dir) / DEBUG_EXPORT_DIR_NAME
    if not export_dir.is_dir():
        return 0
    cutoff = time.time() - keep_days * 86400
    try:
        files = [
            p
            for p in export_dir.iterdir()
            if p.is_file() and p.name.startswith("shizhen-client-") and p.suffix in {".log", ".txt"}
        ]
    except OSError:
        return 0
    removed = 0
    # 先按 mtime 删过期
    survivors: list[Path] = []
    for path in files:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
            else:
                survivors.append(path)
        except OSError:
            continue
    # 再按数量上限删最旧
    survivors.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for path in survivors[keep_max:]:
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


def release_logging(log_dir: Path) -> None:
    logger = logging.getLogger(LOGGER_NAME)
    log_path = (log_dir / "shizhen.log").resolve()
    to_remove = [
        handler
        for handler in logger.handlers
        if isinstance(handler, RotatingFileHandler)
        and Path(handler.baseFilename).resolve() == log_path
    ]
    for handler in to_remove:
        logger.removeHandler(handler)
        handler.close()
