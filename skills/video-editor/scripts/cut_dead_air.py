#!/usr/bin/env python3
"""Cut dead air from video or audio using ffmpeg's silencedetect filter."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .common import (
        Runner,
        ensure_binary,
        format_timestamp,
        is_audio_only,
        probe_duration,
        run_command,
        write_json,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import (  # type: ignore[no-redef]
        Runner,
        ensure_binary,
        format_timestamp,
        is_audio_only,
        probe_duration,
        run_command,
        write_json,
    )

_SILENCE_START_RE = re.compile(
    r"silence_start:\s*(?P<start>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)
_SILENCE_END_RE = re.compile(
    r"silence_end:\s*(?P<end>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"(?:\s*\|\s*silence_duration:\s*(?P<duration>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?))?"
)


@dataclass(frozen=True)
class SilenceInterval:
    """A detected silent region within a media file."""

    start: float
    end: float
    duration: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "start_tc": format_timestamp(self.start),
            "end_tc": format_timestamp(self.end),
        }


@dataclass(frozen=True)
class Segment:
    """A non-silent segment kept in the cut plan."""

    index: int
    start: float
    end: float
    duration: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "start_tc": format_timestamp(self.start),
            "end_tc": format_timestamp(self.end),
        }


@dataclass(frozen=True)
class CutPlan:
    """Complete plan describing detected silences and padded keep segments."""

    input_path: str
    total_duration: float
    noise_db: float
    min_silence_duration: float
    pad_start: float
    pad_end: float
    min_keep_duration: float
    merge_gap: float
    silences: list[SilenceInterval]
    keep_segments: list[Segment]

    @property
    def kept_duration(self) -> float:
        return round(sum(seg.duration for seg in self.keep_segments), 3)

    @property
    def removed_duration(self) -> float:
        return round(max(0.0, self.total_duration - self.kept_duration), 3)

    @property
    def removed_percent(self) -> float:
        if self.total_duration <= 0:
            return 0.0
        return round((self.removed_duration / self.total_duration) * 100.0, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "input_path": self.input_path,
            "total_duration": round(self.total_duration, 3),
            "total_duration_tc": format_timestamp(self.total_duration),
            "parameters": {
                "noise_db": self.noise_db,
                "min_silence_duration": self.min_silence_duration,
                "pad_start": self.pad_start,
                "pad_end": self.pad_end,
                "min_keep_duration": self.min_keep_duration,
                "merge_gap": self.merge_gap,
            },
            "summary": {
                "silence_count": len(self.silences),
                "segment_count": len(self.keep_segments),
                "kept_duration": self.kept_duration,
                "kept_duration_tc": format_timestamp(self.kept_duration),
                "removed_duration": self.removed_duration,
                "removed_duration_tc": format_timestamp(self.removed_duration),
                "removed_percent": self.removed_percent,
            },
            "silences": [s.to_dict() for s in self.silences],
            "keep_segments": [seg.to_dict() for seg in self.keep_segments],
        }


def build_silencedetect_command(
    input_path: str | Path,
    *,
    noise_db: float = -35.0,
    min_silence_duration: float = 0.6,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build the ffmpeg command to run silencedetect on an input file."""
    if min_silence_duration < 0:
        raise ValueError("min_silence_duration must be non-negative")
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-i",
        str(input_path),
        "-af",
        f"silencedetect=noise={noise_db:g}dB:d={min_silence_duration:g}",
        "-f",
        "null",
        "-",
    ]


def parse_silencedetect_output(
    stderr: str,
    total_duration: float | None = None,
) -> list[SilenceInterval]:
    """Parse ffmpeg silencedetect stderr lines into sorted SilenceInterval objects.

    Negative start timestamps are clamped to 0.0. If the media ends while in a
    silent region (a trailing ``silence_start`` with no matching ``silence_end``),
    the interval is closed at ``total_duration`` when provided.
    """
    if total_duration is not None and total_duration < 0:
        raise ValueError("total_duration must be non-negative")

    intervals: list[SilenceInterval] = []
    pending_start: float | None = None

    for line in stderr.splitlines():
        start_match = _SILENCE_START_RE.search(line)
        if start_match:
            pending_start = max(0.0, float(start_match.group("start")))
            continue

        end_match = _SILENCE_END_RE.search(line)
        if end_match and pending_start is not None:
            end_val = max(0.0, float(end_match.group("end")))
            if total_duration is not None:
                end_val = min(end_val, total_duration)
            start_val = pending_start
            if total_duration is not None:
                start_val = min(start_val, total_duration)

            pending_start = None
            raw_dur = end_match.group("duration")
            if raw_dur is not None and (total_duration is None or end_val < total_duration):
                duration = max(0.0, float(raw_dur))
                if start_val == 0.0 and end_val < duration:
                    duration = end_val - start_val
            else:
                duration = max(0.0, end_val - start_val)

            if end_val > start_val and duration > 0:
                intervals.append(
                    SilenceInterval(
                        start=round(start_val, 3),
                        end=round(end_val, 3),
                        duration=round(end_val - start_val, 3),
                    )
                )

    if pending_start is not None and total_duration is not None:
        start_val = min(pending_start, total_duration)
        if total_duration > start_val:
            intervals.append(
                SilenceInterval(
                    start=round(start_val, 3),
                    end=round(total_duration, 3),
                    duration=round(total_duration - start_val, 3),
                )
            )

    intervals.sort(key=lambda item: (item.start, item.end))
    return intervals


def _merge_ranges(
    ranges: Sequence[tuple[float, float]],
    *,
    max_gap: float = 0.0,
) -> list[tuple[float, float]]:
    """Merge overlapping or closely spaced [start, end] ranges."""
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[float, float]] = [ordered[0]]
    eps = 1e-9
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + max_gap + eps:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def generate_cut_plan(
    silences: Sequence[SilenceInterval],
    total_duration: float,
    *,
    input_path: str = "",
    noise_db: float = -35.0,
    min_silence_duration: float = 0.6,
    pad_start: float = 0.15,
    pad_end: float = 0.15,
    min_keep_duration: float = 0.1,
    merge_gap: float = 0.0,
) -> CutPlan:
    """Invert detected silences into padded, merged keep segments.

    Padding expands each non-silent region backward by ``pad_start`` and forward
    by ``pad_end`` (clamped to ``[0, total_duration]``) so speech transients and
    word endings are not clipped. Regions separated by at most ``merge_gap``
    seconds after padding are merged into a single continuous segment.
    """
    if total_duration < 0:
        raise ValueError("total_duration must be non-negative")
    if min_silence_duration < 0:
        raise ValueError("min_silence_duration must be non-negative")
    if pad_start < 0 or pad_end < 0:
        raise ValueError("Padding values must be non-negative")
    if min_keep_duration < 0:
        raise ValueError("min_keep_duration must be non-negative")
    if merge_gap < 0:
        raise ValueError("merge_gap must be non-negative")

    clamped_silences: list[tuple[float, float]] = []
    for item in silences:
        start = max(0.0, min(item.start, total_duration))
        end = max(0.0, min(item.end, total_duration))
        if end > start:
            clamped_silences.append((start, end))

    merged_silences = _merge_ranges(clamped_silences, max_gap=0.0)
    normalized_silences = [
        SilenceInterval(
            start=round(s, 3),
            end=round(e, 3),
            duration=round(e - s, 3),
        )
        for s, e in merged_silences
        if e - s > 0
    ]

    # Invert silences into raw active (speech) intervals.
    raw_active: list[tuple[float, float]] = []
    cursor = 0.0
    for s_start, s_end in merged_silences:
        if s_start > cursor:
            raw_active.append((cursor, s_start))
        cursor = max(cursor, s_end)
    if cursor < total_duration:
        raw_active.append((cursor, total_duration))

    # Apply safe lead-in and tail padding, then merge overlaps / short gaps.
    padded: list[tuple[float, float]] = [
        (max(0.0, start - pad_start), min(total_duration, end + pad_end))
        for start, end in raw_active
    ]
    merged_keep = _merge_ranges(padded, max_gap=merge_gap)

    keep_segments: list[Segment] = []
    eps = 1e-9
    for start, end in merged_keep:
        r_start = round(start, 3)
        r_end = round(end, 3)
        dur = round(r_end - r_start, 3)
        if r_end > r_start and dur + eps >= min_keep_duration:
            keep_segments.append(
                Segment(
                    index=len(keep_segments) + 1,
                    start=r_start,
                    end=r_end,
                    duration=dur,
                )
            )

    return CutPlan(
        input_path=str(input_path),
        total_duration=round(total_duration, 3),
        noise_db=noise_db,
        min_silence_duration=min_silence_duration,
        pad_start=pad_start,
        pad_end=pad_end,
        min_keep_duration=min_keep_duration,
        merge_gap=merge_gap,
        silences=normalized_silences,
        keep_segments=keep_segments,
    )


def build_trim_filter_complex(
    segments: Sequence[Segment],
    *,
    has_video: bool = True,
) -> str:
    """Build an ffmpeg filter_complex expression that trims and concatenates segments."""
    if not segments:
        raise ValueError("Cannot build filter_complex with zero keep segments")

    parts: list[str] = []
    concat_inputs: list[str] = []

    for i, seg in enumerate(segments):
        start = f"{seg.start:.3f}"
        end = f"{seg.end:.3f}"
        if has_video:
            parts.append(
                f"[0:v]trim=start={start}:end={end},setpts=PTS-STARTPTS[v{i}]"
            )
            parts.append(
                f"[0:a]atrim=start={start}:end={end},asetpts=PTS-STARTPTS[a{i}]"
            )
            concat_inputs.append(f"[v{i}][a{i}]")
        else:
            parts.append(
                f"[0:a]atrim=start={start}:end={end},asetpts=PTS-STARTPTS[a{i}]"
            )
            concat_inputs.append(f"[a{i}]")

    count = len(segments)
    if has_video:
        parts.append(f"{''.join(concat_inputs)}concat=n={count}:v=1:a=1[outv][outa]")
    else:
        parts.append(f"{''.join(concat_inputs)}concat=n={count}:v=0:a=1[outa]")

    return ";".join(parts)


def build_cut_media_command(
    input_path: str | Path,
    output_path: str | Path,
    cut_plan: CutPlan,
    *,
    has_video: bool = True,
    ffmpeg_bin: str = "ffmpeg",
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    audio_bitrate: str = "192k",
) -> list[str]:
    """Build the ffmpeg command to render a media file using a CutPlan."""
    filter_complex = build_trim_filter_complex(
        cut_plan.keep_segments, has_video=has_video
    )
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(input_path),
        "-filter_complex",
        filter_complex,
    ]
    if has_video:
        cmd.extend(
            [
                "-map",
                "[outv]",
                "-map",
                "[outa]",
                "-c:v",
                video_codec,
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                audio_codec,
                "-b:a",
                audio_bitrate,
                "-movflags",
                "+faststart",
            ]
        )
    else:
        cmd.extend(
            [
                "-map",
                "[outa]",
                "-c:a",
                audio_codec,
                "-b:a",
                audio_bitrate,
            ]
        )
    cmd.append(str(output_path))
    return cmd


def detect_silences(
    input_path: str | Path,
    *,
    noise_db: float = -35.0,
    min_silence_duration: float = 0.6,
    total_duration: float | None = None,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    runner: Runner = subprocess.run,
) -> tuple[list[SilenceInterval], float]:
    """Run ffprobe (if needed) and ffmpeg silencedetect on an input file."""
    duration = (
        float(total_duration)
        if total_duration is not None
        else probe_duration(input_path, ffprobe_bin=ffprobe_bin, runner=runner)
    )
    cmd = build_silencedetect_command(
        input_path,
        noise_db=noise_db,
        min_silence_duration=min_silence_duration,
        ffmpeg_bin=ffmpeg_bin,
    )
    result = run_command(cmd, runner=runner, check=True)
    silences = parse_silencedetect_output(result.stderr, total_duration=duration)
    return silences, duration


def cut_dead_air(
    input_path: str | Path,
    output_path: str | Path | None = None,
    *,
    plan_path: str | Path | None = None,
    noise_db: float = -35.0,
    min_silence_duration: float = 0.6,
    pad_start: float = 0.15,
    pad_end: float = 0.15,
    min_keep_duration: float = 0.1,
    merge_gap: float = 0.0,
    total_duration: float | None = None,
    has_video: bool | None = None,
    dry_run: bool = False,
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    runner: Runner = subprocess.run,
) -> tuple[CutPlan, list[str] | None]:
    """Detect silence, generate a cut plan, and optionally render the trimmed output."""
    if not dry_run and runner is subprocess.run:
        ensure_binary(ffmpeg_bin)
        if total_duration is None:
            ensure_binary(ffprobe_bin)

    silences, duration = detect_silences(
        input_path,
        noise_db=noise_db,
        min_silence_duration=min_silence_duration,
        total_duration=total_duration,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        runner=runner,
    )
    plan = generate_cut_plan(
        silences,
        duration,
        input_path=str(input_path),
        noise_db=noise_db,
        min_silence_duration=min_silence_duration,
        pad_start=pad_start,
        pad_end=pad_end,
        min_keep_duration=min_keep_duration,
        merge_gap=merge_gap,
    )

    if plan_path is not None:
        write_json(plan_path, plan.to_dict())

    render_cmd: list[str] | None = None
    if output_path is not None and plan.keep_segments:
        video_flag = (not is_audio_only(input_path)) if has_video is None else has_video
        render_cmd = build_cut_media_command(
            input_path,
            output_path,
            plan,
            has_video=video_flag,
            ffmpeg_bin=ffmpeg_bin,
            video_codec=video_codec,
            audio_codec=audio_codec,
            crf=crf,
            preset=preset,
            audio_bitrate=audio_bitrate,
        )
        if not dry_run:
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            run_command(render_cmd, runner=runner, check=True)

    return plan, render_cmd


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cut dead air from video or audio using ffmpeg silencedetect."
    )
    parser.add_argument("input", help="Path to source video or audio file.")
    parser.add_argument(
        "-o", "--output", help="Path to trimmed output media file (optional)."
    )
    parser.add_argument(
        "--plan-out",
        help="Path to write the generated cut plan JSON file.",
    )
    parser.add_argument(
        "--noise-db",
        type=float,
        default=-35.0,
        help="Silence threshold in dB (default: -35.0).",
    )
    parser.add_argument(
        "--min-silence",
        type=float,
        default=0.6,
        help="Minimum silence duration in seconds (default: 0.6).",
    )
    parser.add_argument(
        "--padding",
        type=float,
        default=None,
        help="Symmetric padding in seconds before and after speech (overrides --pad-start/--pad-end).",
    )
    parser.add_argument(
        "--pad-start",
        type=float,
        default=0.15,
        help="Safety padding in seconds kept before speech starts (default: 0.15).",
    )
    parser.add_argument(
        "--pad-end",
        type=float,
        default=0.15,
        help="Safety padding in seconds kept after speech ends (default: 0.15).",
    )
    parser.add_argument(
        "--min-keep",
        type=float,
        default=0.1,
        help="Discard kept segments shorter than this duration in seconds (default: 0.1).",
    )
    parser.add_argument(
        "--merge-gap",
        type=float,
        default=0.0,
        help="Merge adjacent keep segments separated by at most this gap in seconds (default: 0.0).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Override media duration in seconds instead of calling ffprobe.",
    )
    parser.add_argument(
        "--audio-only",
        action="store_true",
        help="Treat the input as audio-only (skip video filtergraph).",
    )
    parser.add_argument("--video-codec", default="libx264")
    parser.add_argument("--audio-codec", default="aac")
    parser.add_argument("--crf", type=int, default=20)
    parser.add_argument("--preset", default="medium")
    parser.add_argument("--audio-bitrate", default="192k")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Detect silence and build the plan without rendering the output media.",
    )
    parser.add_argument(
        "--print-command",
        action="store_true",
        help="Print the ffmpeg render command to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    pad_start = args.padding if args.padding is not None else args.pad_start
    pad_end = args.padding if args.padding is not None else args.pad_end
    has_video = False if args.audio_only else None

    try:
        plan, render_cmd = cut_dead_air(
            args.input,
            args.output,
            plan_path=args.plan_out,
            noise_db=args.noise_db,
            min_silence_duration=args.min_silence,
            pad_start=pad_start,
            pad_end=pad_end,
            min_keep_duration=args.min_keep,
            merge_gap=args.merge_gap,
            total_duration=args.duration,
            has_video=has_video,
            dry_run=args.dry_run,
            video_codec=args.video_codec,
            audio_codec=args.audio_codec,
            crf=args.crf,
            preset=args.preset,
            audio_bitrate=args.audio_bitrate,
            ffmpeg_bin=args.ffmpeg,
            ffprobe_bin=args.ffprobe,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Silences: {len(plan.silences)} | Keep segments: {len(plan.keep_segments)} | "
        f"Kept: {format_timestamp(plan.kept_duration)} / {format_timestamp(plan.total_duration)} "
        f"(removed {plan.removed_percent:.1f}%)"
    )
    if args.plan_out:
        print(f"Cut plan written to: {args.plan_out}")
    if args.print_command and render_cmd:
        print(" ".join(render_cmd))
    if args.output and not plan.keep_segments:
        print("Warning: no keep segments remained; output was not rendered.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
