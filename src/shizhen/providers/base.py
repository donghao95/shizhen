from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class SubtitleGenerator(ABC):
    @abstractmethod
    def generate(self, input_video: Path, output_srt: Path) -> None:
        raise NotImplementedError


class SubtitleTranslator(ABC):
    @abstractmethod
    def translate_to_chinese(self, input_srt: Path, output_srt: Path) -> None:
        raise NotImplementedError


class LanguageDetector:
    def detect_from_srt(self, subtitle_path: Path) -> str:
        text = subtitle_path.read_text(encoding="utf-8", errors="ignore")
        return self.detect_from_text(text)

    def detect_from_text(self, text: str) -> str:
        stripped = "".join(
            ch
            for ch in text
            if ch.isalpha()
            or "\u4e00" <= ch <= "\u9fff"
            or "\u3040" <= ch <= "\u30ff"
            or "\uac00" <= ch <= "\ud7af"
        )
        if not stripped:
            return "unknown"
        japanese = sum(1 for ch in stripped if "\u3040" <= ch <= "\u30ff")
        korean = sum(1 for ch in stripped if "\uac00" <= ch <= "\ud7af")
        cjk = sum(1 for ch in stripped if "\u4e00" <= ch <= "\u9fff")
        if japanese / max(len(stripped), 1) >= 0.1:
            return "ja"
        if korean / max(len(stripped), 1) >= 0.1:
            return "ko"
        if cjk / max(len(stripped), 1) >= 0.2:
            return "zh"
        return "en"
