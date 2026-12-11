from __future__ import annotations

from pathlib import Path

from .base import SubtitleGenerator, SubtitleTranslator


class StubSubtitleGenerator(SubtitleGenerator):
    def generate(self, input_video: Path, output_srt: Path) -> None:
        output_srt.parent.mkdir(parents=True, exist_ok=True)
        content = "\n".join(
            [
                "1",
                "00:00:00,000 --> 00:00:03,000",
                f"Stub subtitle for {input_video.name}",
                "",
                "2",
                "00:00:03,000 --> 00:00:06,000",
                "Replace this provider with whisper.cpp, faster-whisper, or your own API.",
                "",
            ]
        )
        output_srt.write_text(content, encoding="utf-8")


class StubSubtitleTranslator(SubtitleTranslator):
    def translate_to_chinese(self, input_srt: Path, output_srt: Path) -> None:
        text = input_srt.read_text(encoding="utf-8", errors="ignore")
        translated_lines: list[str] = []
        for line in text.splitlines():
            if "-->" in line or not line or line.isdigit():
                translated_lines.append(line)
                continue
            translated_lines.append(f"【中文】{line}")
        output_srt.parent.mkdir(parents=True, exist_ok=True)
        output_srt.write_text("\n".join(translated_lines) + "\n", encoding="utf-8")
