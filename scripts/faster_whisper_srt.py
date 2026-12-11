from __future__ import annotations

import argparse
import json
from pathlib import Path

from faster_whisper import WhisperModel


def format_timestamp(seconds: float) -> str:
    millis = max(0, int(round(seconds * 1000)))
    hours = millis // 3_600_000
    minutes = (millis % 3_600_000) // 60_000
    secs = (millis % 60_000) // 1000
    ms = millis % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def write_srt(output_path: Path, segments) -> None:
    lines: list[str] = []
    for idx, segment in enumerate(segments, start=1):
        text = (segment.text or "").strip()
        if not text:
            continue
        lines.extend(
            [
                str(idx),
                f"{format_timestamp(segment.start)} --> {format_timestamp(segment.end)}",
                text,
                "",
            ]
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")


def transcribe(model: WhisperModel, input_video: str, use_vad: bool):
    segments, info = model.transcribe(
        input_video,
        beam_size=3,
        vad_filter=use_vad,
        vad_parameters={"min_silence_duration_ms": 400},
        temperature=0.0,
        condition_on_previous_text=False,
    )
    return list(segments), info


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-video", required=True)
    parser.add_argument("--output-srt", required=True)
    parser.add_argument("--model", default="small")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--metadata-json", default="")
    args = parser.parse_args()

    model = WhisperModel(args.model, device=args.device, compute_type=args.compute_type)
    segments, info = transcribe(model, args.input_video, use_vad=True)

    output_path = Path(args.output_srt)
    write_srt(output_path, segments)

    metadata = {
        "language": info.language,
        "language_probability": info.language_probability,
        "segment_count": len(segments),
        "model": args.model,
    }
    metadata_path = Path(args.metadata_json) if args.metadata_json else output_path.with_suffix(".json")
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
