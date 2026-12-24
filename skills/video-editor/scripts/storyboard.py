#!/usr/bin/env python3
"""Generate storyboards with scene boundaries, thumbnails, Markdown, and JSON."""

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
        probe_duration,
        read_json,
        run_command,
        write_json,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import (  # type: ignore[no-redef]
        Runner,
        ensure_binary,
        format_timestamp,
        probe_duration,
        read_json,
        run_command,
        write_json,
    )

_PTS_TIME_RE = re.compile(
    r"pts_time:\s*(?P<pts>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)
_SCENE_SCORE_RE = re.compile(
    r"lavfi\.scene_score=(?P<score>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)
_VALID_FRAME_POSITIONS = frozenset({"start", "middle", "end"})


@dataclass(frozen=True)
class Scene:
    """A single scene or shot in a storyboard."""

    index: int
    scene_id: str
    start: float
    end: float
    duration: float
    frame_time: float
    thumbnail: str
    score: float | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "scene_id": self.scene_id,
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "start_tc": format_timestamp(self.start),
            "end_tc": format_timestamp(self.end),
            "frame_time": self.frame_time,
            "frame_time_tc": format_timestamp(self.frame_time),
            "thumbnail": self.thumbnail,
            "score": self.score,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class Storyboard:
    """Complete storyboard document listing scenes and metadata."""

    input_path: str
    total_duration: float
    scene_threshold: float
    min_scene_duration: float
    frame_position: str
    scenes: list[Scene]
    source_cut_plan: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "input_path": self.input_path,
            "total_duration": round(self.total_duration, 3),
            "total_duration_tc": format_timestamp(self.total_duration),
            "parameters": {
                "scene_threshold": self.scene_threshold,
                "min_scene_duration": self.min_scene_duration,
                "frame_position": self.frame_position,
                "source_cut_plan": self.source_cut_plan,
            },
            "scene_count": len(self.scenes),
            "scenes": [scene.to_dict() for scene in self.scenes],
        }


def make_scene_id(index: int, *, prefix: str = "scene", zero_pad: int = 3) -> str:
    """Format a zero-padded scene identifier such as scene_001."""
    return f"{prefix}_{index:0{zero_pad}d}"


def build_scene_detect_command(
    input_path: str | Path,
    *,
    threshold: float = 0.3,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an ffmpeg command that detects scene cuts using the scene score filter."""
    if not (0.0 < threshold <= 1.0):
        raise ValueError("threshold must be between 0 (exclusive) and 1 (inclusive)")
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-i",
        str(input_path),
        "-an",
        "-vf",
        f"select='gt(scene,{threshold:g})',showinfo",
        "-f",
        "null",
        "-",
    ]


def parse_showinfo_boundaries(stderr: str) -> list[tuple[float, float | None]]:
    """Parse ffmpeg showinfo stderr lines into (timestamp, scene_score) tuples.

    If ``metadata=print`` lines with ``lavfi.scene_score=...`` follow a
    ``pts_time`` line, the score is attached to that boundary.
    """
    boundaries: list[tuple[float, float | None]] = []

    for line in stderr.splitlines():
        pts_match = _PTS_TIME_RE.search(line)
        if pts_match:
            pts = max(0.0, float(pts_match.group("pts")))
            score_match = _SCENE_SCORE_RE.search(line)
            score = float(score_match.group("score")) if score_match else None
            boundaries.append((round(pts, 3), round(score, 4) if score is not None else None))
            continue

        score_match = _SCENE_SCORE_RE.search(line)
        if score_match and boundaries and boundaries[-1][1] is None:
            prev_pts, _ = boundaries[-1]
            boundaries[-1] = (prev_pts, round(float(score_match.group("score")), 4))

    boundaries.sort(key=lambda item: item[0])
    return boundaries


def choose_frame_time(
    start: float,
    end: float,
    *,
    position: str = "middle",
    frame_offset: float | None = None,
) -> float:
    """Compute a representative thumbnail timestamp inside [start, end]."""
    if position not in _VALID_FRAME_POSITIONS:
        raise ValueError(
            f"Unsupported frame_position '{position}'. "
            f"Expected one of: {', '.join(sorted(_VALID_FRAME_POSITIONS))}."
        )
    duration = max(0.0, end - start)
    if duration == 0.0:
        return round(start, 3)

    if frame_offset is not None:
        return round(max(start, min(end, start + frame_offset)), 3)

    if position == "start":
        offset = min(0.1, duration * 0.1)
        return round(min(end, start + offset), 3)
    if position == "end":
        offset = min(0.1, duration * 0.1)
        return round(max(start, end - offset), 3)
    return round(start + duration / 2.0, 3)


def build_scenes_from_boundaries(
    boundaries: Sequence[float] | Sequence[tuple[float, float | None]],
    total_duration: float,
    *,
    min_scene_duration: float = 0.5,
    frame_position: str = "middle",
    frame_offset: float | None = None,
    frames_dir: str = "frames",
    frame_ext: str = "jpg",
    prefix: str = "scene",
    zero_pad: int = 3,
    default_notes: str = "",
) -> list[Scene]:
    """Convert scene cut timestamps into contiguous Scene entries."""
    if total_duration <= 0:
        raise ValueError("total_duration must be positive")
    if min_scene_duration < 0:
        raise ValueError("min_scene_duration must be non-negative")
    if frame_position not in _VALID_FRAME_POSITIONS:
        raise ValueError(f"Unsupported frame_position '{frame_position}'")

    clean_ext = frame_ext.lstrip(".") or "jpg"
    norm_frames_dir = frames_dir.strip("/\\").replace("\\", "/")

    parsed: list[tuple[float, float | None]] = []
    for item in boundaries:
        if isinstance(item, tuple):
            ts, score = float(item[0]), item[1]
        else:
            ts, score = float(item), None
        if 0.0 < ts < total_duration:
            parsed.append((ts, score))
    parsed.sort(key=lambda pair: pair[0])

    # Enforce min_scene_duration while filtering near-duplicate cut points.
    accepted: list[tuple[float, float | None]] = []
    last_ts = 0.0
    for ts, score in parsed:
        if ts - last_ts >= min_scene_duration:
            accepted.append((ts, score))
            last_ts = ts

    # Build raw (start, end, score) intervals covering [0, total_duration].
    raw_scenes: list[tuple[float, float, float | None]] = []
    cursor = 0.0
    cursor_score: float | None = None
    for cut_ts, cut_score in accepted:
        raw_scenes.append((cursor, cut_ts, cursor_score))
        cursor = cut_ts
        cursor_score = cut_score
    raw_scenes.append((cursor, total_duration, cursor_score))

    # Merge a tiny trailing scene into the preceding scene when possible.
    if len(raw_scenes) > 1 and (raw_scenes[-1][1] - raw_scenes[-1][0]) < min_scene_duration:
        prev_start, _, prev_score = raw_scenes[-2]
        last_end = raw_scenes[-1][1]
        raw_scenes[-2] = (prev_start, last_end, prev_score)
        raw_scenes.pop()

    scenes: list[Scene] = []
    for idx, (start, end, score) in enumerate(raw_scenes, start=1):
        r_start = round(start, 3)
        r_end = round(end, 3)
        dur = round(r_end - r_start, 3)
        scene_id = make_scene_id(idx, prefix=prefix, zero_pad=zero_pad)
        thumb = f"{norm_frames_dir}/{scene_id}.{clean_ext}" if norm_frames_dir else f"{scene_id}.{clean_ext}"
        frame_time = choose_frame_time(
            r_start, r_end, position=frame_position, frame_offset=frame_offset
        )
        scenes.append(
            Scene(
                index=idx,
                scene_id=scene_id,
                start=r_start,
                end=r_end,
                duration=dur,
                frame_time=frame_time,
                thumbnail=thumb,
                score=score,
                notes=default_notes,
            )
        )
    return scenes


def build_scenes_from_cut_plan(
    cut_plan_data: dict[str, Any],
    *,
    frame_position: str = "middle",
    frame_offset: float | None = None,
    frames_dir: str = "frames",
    frame_ext: str = "jpg",
    prefix: str = "scene",
    zero_pad: int = 3,
    default_notes: str = "Kept segment from cut plan",
) -> list[Scene]:
    """Create Scene entries directly from a cut_plan.json dictionary."""
    raw_segments = cut_plan_data.get("keep_segments", [])
    if not isinstance(raw_segments, list):
        raise ValueError("cut_plan data must contain a list under 'keep_segments'")

    clean_ext = frame_ext.lstrip(".") or "jpg"
    norm_frames_dir = frames_dir.strip("/\\").replace("\\", "/")

    scenes: list[Scene] = []
    for idx, seg in enumerate(raw_segments, start=1):
        start = round(float(seg["start"]), 3)
        end = round(float(seg["end"]), 3)
        if end <= start:
            continue
        dur = round(end - start, 3)
        scene_id = make_scene_id(idx, prefix=prefix, zero_pad=zero_pad)
        thumb = f"{norm_frames_dir}/{scene_id}.{clean_ext}" if norm_frames_dir else f"{scene_id}.{clean_ext}"
        frame_time = choose_frame_time(
            start, end, position=frame_position, frame_offset=frame_offset
        )
        notes = str(seg.get("notes") or default_notes)
        scenes.append(
            Scene(
                index=idx,
                scene_id=scene_id,
                start=start,
                end=end,
                duration=dur,
                frame_time=frame_time,
                thumbnail=thumb,
                score=None,
                notes=notes,
            )
        )
    return scenes


def build_extract_frame_command(
    input_path: str | Path,
    output_path: str | Path,
    timestamp: float,
    *,
    width: int | None = 640,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an ffmpeg command to extract a single representative frame."""
    if timestamp < 0:
        raise ValueError("timestamp must be non-negative")
    if width is not None and width <= 0:
        raise ValueError("width must be positive when specified")
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{timestamp:.3f}",
        "-i",
        str(input_path),
        "-frames:v",
        "1",
    ]
    if width is not None:
        cmd.extend(["-vf", f"scale={width}:-2"])
    cmd.append(str(output_path))
    return cmd


def render_storyboard_markdown(
    storyboard: Storyboard,
    *,
    title: str = "Storyboard",
) -> str:
    """Render a Storyboard as a human-readable Markdown document."""
    lines: list[str] = [
        f"# {title}",
        "",
        f"- **Source:** `{storyboard.input_path}`",
        f"- **Total duration:** `{format_timestamp(storyboard.total_duration)}` ({storyboard.total_duration:.3f}s)",
        f"- **Scenes:** {len(storyboard.scenes)}",
    ]
    if storyboard.source_cut_plan:
        lines.append(f"- **Cut plan:** `{storyboard.source_cut_plan}`")
    else:
        lines.append(f"- **Scene threshold:** `{storyboard.scene_threshold:g}`")
        lines.append(f"- **Minimum scene duration:** `{storyboard.min_scene_duration:g}s`")
    lines.append(f"- **Frame position:** `{storyboard.frame_position}`")
    lines.append("")

    lines.extend(
        [
            "## Overview",
            "",
            "| Scene | Start | End | Duration | Thumbnail | Notes |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for scene in storyboard.scenes:
        notes_cell = scene.notes.replace("|", "\\|").replace("\n", " ") if scene.notes else "-"
        lines.append(
            f"| `{scene.scene_id}` | `{format_timestamp(scene.start)}` | "
            f"`{format_timestamp(scene.end)}` | {scene.duration:.3f}s | "
            f"`{scene.thumbnail}` | {notes_cell} |"
        )
    lines.append("")
    lines.append("## Scenes")
    lines.append("")

    for scene in storyboard.scenes:
        lines.append(f"### {scene.scene_id}")
        lines.append("")
        lines.append(f"![{scene.scene_id}]({scene.thumbnail})")
        lines.append("")
        lines.append(
            f"- **Range:** `{format_timestamp(scene.start)}` → `{format_timestamp(scene.end)}` "
            f"({scene.duration:.3f}s)"
        )
        lines.append(f"- **Frame timestamp:** `{format_timestamp(scene.frame_time)}`")
        if scene.score is not None:
            lines.append(f"- **Scene score:** `{scene.score:.4f}`")
        lines.append(f"- **Notes:** {scene.notes or '_Add shot notes here._'}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_storyboard(
    storyboard: Storyboard,
    *,
    md_path: str | Path | None = None,
    json_path: str | Path | None = None,
    title: str = "Storyboard",
) -> dict[str, Path]:
    """Write storyboard Markdown and/or JSON files to disk."""
    written: dict[str, Path] = {}
    if md_path is not None:
        target = Path(md_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            render_storyboard_markdown(storyboard, title=title),
            encoding="utf-8",
        )
        written["markdown"] = target
    if json_path is not None:
        written["json"] = write_json(json_path, storyboard.to_dict())
    return written


def generate_storyboard(
    input_path: str | Path,
    out_dir: str | Path,
    *,
    output_format: str = "both",
    threshold: float = 0.3,
    min_scene_duration: float = 0.5,
    frame_position: str = "middle",
    frame_offset: float | None = None,
    frame_width: int | None = 640,
    frame_ext: str = "jpg",
    prefix: str = "scene",
    zero_pad: int = 3,
    title: str = "Storyboard",
    cut_plan_path: str | Path | None = None,
    total_duration: float | None = None,
    dry_run: bool = False,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    runner: Runner = subprocess.run,
) -> tuple[Storyboard, dict[str, Path], list[list[str]]]:
    """Detect scenes (or read a cut plan), extract frames, and write storyboard files."""
    if output_format not in ("md", "json", "both"):
        raise ValueError("output_format must be one of: md, json, both")

    if not dry_run and runner is subprocess.run:
        ensure_binary(ffmpeg_bin)
        if total_duration is None and cut_plan_path is None:
            ensure_binary(ffprobe_bin)

    out_path = Path(out_dir)
    frames_subdir = "frames"
    frames_dir_abs = out_path / frames_subdir

    if cut_plan_path is not None:
        cut_data = read_json(cut_plan_path)
        duration = float(
            total_duration
            if total_duration is not None
            else cut_data.get("total_duration", 0.0)
        )
        scenes = build_scenes_from_cut_plan(
            cut_data,
            frame_position=frame_position,
            frame_offset=frame_offset,
            frames_dir=frames_subdir,
            frame_ext=frame_ext,
            prefix=prefix,
            zero_pad=zero_pad,
        )
        if duration <= 0 and scenes:
            duration = scenes[-1].end
        source_plan_str = str(cut_plan_path)
    else:
        duration = (
            float(total_duration)
            if total_duration is not None
            else probe_duration(input_path, ffprobe_bin=ffprobe_bin, runner=runner)
        )
        detect_cmd = build_scene_detect_command(
            input_path,
            threshold=threshold,
            ffmpeg_bin=ffmpeg_bin,
        )
        result = run_command(detect_cmd, runner=runner, check=True)
        boundaries = parse_showinfo_boundaries(result.stderr)
        scenes = build_scenes_from_boundaries(
            boundaries,
            duration,
            min_scene_duration=min_scene_duration,
            frame_position=frame_position,
            frame_offset=frame_offset,
            frames_dir=frames_subdir,
            frame_ext=frame_ext,
            prefix=prefix,
            zero_pad=zero_pad,
        )
        source_plan_str = None

    storyboard = Storyboard(
        input_path=str(input_path),
        total_duration=round(duration, 3),
        scene_threshold=threshold,
        min_scene_duration=min_scene_duration,
        frame_position=frame_position,
        scenes=scenes,
        source_cut_plan=source_plan_str,
    )

    frame_commands: list[list[str]] = []
    if not dry_run:
        frames_dir_abs.mkdir(parents=True, exist_ok=True)
    for scene in scenes:
        thumb_target = out_path / scene.thumbnail
        cmd = build_extract_frame_command(
            input_path,
            thumb_target,
            scene.frame_time,
            width=frame_width,
            ffmpeg_bin=ffmpeg_bin,
        )
        frame_commands.append(cmd)
        if not dry_run:
            run_command(cmd, runner=runner, check=True)

    md_path = out_path / "storyboard.md" if output_format in ("md", "both") else None
    json_path = out_path / "storyboard.json" if output_format in ("json", "both") else None
    written = write_storyboard(
        storyboard,
        md_path=md_path,
        json_path=json_path,
        title=title,
    )
    return storyboard, written, frame_commands


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract scene boundaries and representative frames into a storyboard."
    )
    parser.add_argument("input", help="Path to source video file.")
    parser.add_argument(
        "-o",
        "--out-dir",
        default="storyboard",
        help="Directory for storyboard documents and extracted frames (default: storyboard).",
    )
    parser.add_argument(
        "--format",
        choices=("md", "json", "both"),
        default="both",
        help="Output format (default: both).",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.3,
        help="ffmpeg scene change score threshold in (0, 1] (default: 0.3).",
    )
    parser.add_argument(
        "--min-scene",
        type=float,
        default=0.5,
        help="Minimum scene duration in seconds (default: 0.5).",
    )
    parser.add_argument(
        "--frame-position",
        choices=("start", "middle", "end"),
        default="middle",
        help="Where inside each scene to capture the thumbnail frame (default: middle).",
    )
    parser.add_argument(
        "--frame-offset",
        type=float,
        default=None,
        help="Explicit offset in seconds from each scene start for the thumbnail.",
    )
    parser.add_argument(
        "--frame-width",
        type=int,
        default=640,
        help="Thumbnail width in pixels; preserves aspect ratio (default: 640).",
    )
    parser.add_argument(
        "--frame-ext",
        default="jpg",
        choices=("jpg", "png"),
        help="Thumbnail image format (default: jpg).",
    )
    parser.add_argument(
        "--prefix",
        default="scene",
        help="Scene ID filename prefix (default: scene).",
    )
    parser.add_argument(
        "--zero-pad",
        type=int,
        default=3,
        help="Number of digits for scene numbering (default: 3).",
    )
    parser.add_argument(
        "--title",
        default="Storyboard",
        help="Title used in the Markdown storyboard.",
    )
    parser.add_argument(
        "--from-cut-plan",
        default=None,
        help="Optional cut_plan.json path to build scenes from kept segments instead of scene detection.",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Override media duration in seconds instead of calling ffprobe.",
    )
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Write storyboard files without invoking ffmpeg to extract thumbnail frames.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        storyboard, written, _ = generate_storyboard(
            args.input,
            args.out_dir,
            output_format=args.format,
            threshold=args.threshold,
            min_scene_duration=args.min_scene,
            frame_position=args.frame_position,
            frame_offset=args.frame_offset,
            frame_width=args.frame_width,
            frame_ext=args.frame_ext,
            prefix=args.prefix,
            zero_pad=args.zero_pad,
            title=args.title,
            cut_plan_path=args.from_cut_plan,
            total_duration=args.duration,
            dry_run=args.dry_run,
            ffmpeg_bin=args.ffmpeg,
            ffprobe_bin=args.ffprobe,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Generated storyboard with {len(storyboard.scenes)} scene(s).")
    for kind, path in sorted(written.items()):
        print(f"  {kind}: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
