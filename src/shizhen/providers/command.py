from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from ..internals.constants import SUBTITLE_TIMEOUT_SECONDS
from ..logging_utils import get_logger
from .base import SubtitleGenerator, SubtitleTranslator

logger = get_logger("providers.command")

# 占位符支持三种写法："{name}" / '{name}' / {name}。
# 带引号的写法整体替换（连引号一并吃掉），所以既有模板无需修改；
# 替换值一律 shlex.quote —— 媒体文件名来自下载站，属外部可控输入，
# 必须保证它无法逃逸成 shell 语法（P0：曾可用 a$(...).mp4 执行任意命令）。
_PLACEHOLDER = re.compile(
    r'"\{(?P<dq>[A-Za-z_][A-Za-z0-9_]*)\}"'
    r"|'\{(?P<sq>[A-Za-z_][A-Za-z0-9_]*)\}'"
    r"|\{(?P<bare>[A-Za-z_][A-Za-z0-9_]*)\}"
)


def render_command(template: str, **replacements: str) -> str:
    """把模板里的占位符替换为 shell 安全的值。"""

    # shlex.quote 仅在 shell 引号外安全。"prefix {input_video}" 中的裸
    # 占位符若替换成单引号字符串，$() 仍会被外层双引号执行。
    # 支持完整的 "{name}" / '{name}'，拒绝嵌在其他引号内容里的占位符。
    cursor = 0
    quote: str | None = None
    escaped = False
    for match in _PLACEHOLDER.finditer(template):
        for char in template[cursor:match.start()]:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif quote:
                if char == quote:
                    quote = None
            elif char in {"'", '"'}:
                quote = char
        if quote or escaped:
            raise RuntimeError("command placeholders must not be embedded in quoted text")
        cursor = match.end()

    def _sub(match: re.Match[str]) -> str:
        name = match.group("dq") or match.group("sq") or match.group("bare")
        if name not in replacements:
            return match.group(0)
        return shlex.quote(str(replacements[name]))

    return _PLACEHOLDER.sub(_sub, template)


def _run_command(
    template: str,
    *,
    runner=None,
    timeout: float = SUBTITLE_TIMEOUT_SECONDS,
    **replacements: str,
) -> None:
    if not template.strip():
        raise RuntimeError("command template is empty")
    command = render_command(template, **replacements)
    logger.info("run command provider: %s", command)
    if runner is not None:
        # 与 ffmpeg 共用同一条通道：有超时、可被「停止队列」终止
        completed = runner.run([command], shell=True, timeout=timeout)
    else:
        completed = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            check=False,
            timeout=timeout,
        )
    if completed.returncode != 0:
        logger.error(
            "command provider failed: code=%s stdout=%r stderr=%r",
            completed.returncode,
            (completed.stdout or "")[-500:],
            (completed.stderr or "")[-500:],
        )
        raise RuntimeError(
            (completed.stderr or "").strip() or (completed.stdout or "").strip() or "command execution failed"
        )
    logger.debug("command provider finished successfully")


class CommandSubtitleGenerator(SubtitleGenerator):
    def __init__(self, command_template: str, *, runner=None, timeout: float = SUBTITLE_TIMEOUT_SECONDS) -> None:
        self.command_template = command_template
        self.runner = runner
        self.timeout = timeout

    def generate(self, input_video: Path, output_srt: Path) -> None:
        output_srt.parent.mkdir(parents=True, exist_ok=True)
        _run_command(
            self.command_template,
            runner=self.runner,
            timeout=self.timeout,
            input_video=str(input_video),
            output_srt=str(output_srt),
        )
        if not output_srt.exists():
            raise RuntimeError("command finished without subtitle output")


class CommandSubtitleTranslator(SubtitleTranslator):
    def __init__(self, command_template: str, *, runner=None, timeout: float = SUBTITLE_TIMEOUT_SECONDS) -> None:
        self.command_template = command_template
        self.runner = runner
        self.timeout = timeout

    def translate_to_chinese(self, input_srt: Path, output_srt: Path) -> None:
        output_srt.parent.mkdir(parents=True, exist_ok=True)
        _run_command(
            self.command_template,
            runner=self.runner,
            timeout=self.timeout,
            input_srt=str(input_srt),
            output_srt=str(output_srt),
        )
        if not output_srt.exists():
            raise RuntimeError("command finished without translated subtitle output")
