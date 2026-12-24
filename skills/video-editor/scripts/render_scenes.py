#!/usr/bin/env python3
"""Plan, render, selectively re-render, and concatenate individual scenes."""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

if __package__:
    from .common import (
        Runner,
        ensure_binary,
        format_timestamp,
        is_audio_only,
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
        is_audio_only,
        read_json,
        run_command,
        write_json,
    )


@dataclass(frozen=True)
class SceneRenderJob:
    """Render specification for a single exported scene file."""

    index: int
    scene_id: str
    start: float
    end: float
    duration: float
    output_file: str
    command: list[str]
    status: str = "pending"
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
            "output_file": self.output_file,
            "status": self.status,
            "notes": self.notes,
            "command": list(self.command),
        }


@dataclass(frozen=True)
class RenderPlan:
    """Full per-scene render plan with optional final concatenation metadata."""

    input_path: str
    output_dir: str
    concat_list_path: str
    final_output_path: str | None
    has_video: bool
    video_codec: str
    audio_codec: str
    crf: int
    preset: str
    audio_bitrate: str
    sample_rate: int
    jobs: list[SceneRenderJob]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "input_path": self.input_path,
            "output_dir": self.output_dir,
            "concat_list_path": self.concat_list_path,
            "final_output_path": self.final_output_path,
            "encoding": {
                "has_video": self.has_video,
                "video_codec": self.video_codec if self.has_video else None,
                "audio_codec": self.audio_codec,
                "crf": self.crf if self.has_video else None,
                "preset": self.preset if self.has_video else None,
                "audio_bitrate": self.audio_bitrate,
                "sample_rate": self.sample_rate,
            },
            "scene_count": len(self.jobs),
            "total_duration": round(sum(job.duration for job in self.jobs), 3),
            "jobs": [job.to_dict() for job in self.jobs],
        }


def scene_filename(
    index: int,
    *,
    prefix: str = "scene",
    zero_pad: int = 3,
    ext: str = "mp4",
) -> str:
    """Return a consistent, zero-padded filename such as scene_001.mp4."""
    if index < 1:
        raise ValueError("Scene index must be >= 1")
    clean_ext = ext.lstrip(".") or "mp4"
    return f"{prefix}_{index:0{zero_pad}d}.{clean_ext}"


def parse_scene_selection(spec: str) -> set[int]:
    """Parse a comma-separated list of scene numbers or inclusive ranges (e.g. '1,3-5')."""
    selected: set[int] = set()
    for token in spec.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            start_s, end_s = bounds[0].strip(), bounds[1].strip()
            if not start_s.isdigit() or not end_s.isdigit():
                raise ValueError(f"Invalid scene range: '{part}'")
            start_i, end_i = int(start_s), int(end_s)
            if start_i < 1 or end_i < start_i:
                raise ValueError(f"Invalid scene range bounds: '{part}'")
            selected.update(range(start_i, end_i + 1))
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid scene index: '{part}'")
            idx = int(part)
            if idx < 1:
                raise ValueError(f"Scene index must be >= 1, got {idx}")
            selected.add(idx)
    if not selected:
        raise ValueError("Scene selection cannot be empty")
    return selected


def _extract_segment_fields(item: Any, default_index: int) -> tuple[int, float, float, str, str]:
    """Extract (index, start, end, scene_id, notes) from a dict or dataclass."""
    if isinstance(item, Mapping):
        raw_index = item.get("index", default_index)
        start = float(item["start"])
        end = float(item["end"])
        scene_id = str(item.get("scene_id") or f"scene_{int(raw_index):03d}")
        notes = str(item.get("notes") or "")
        return int(raw_index), start, end, scene_id, notes

    raw_index = getattr(item, "index", default_index)
    start = float(getattr(item, "start"))
    end = float(getattr(item, "end"))
    scene_id = str(getattr(item, "scene_id", f"scene_{int(raw_index):03d}"))
    notes = str(getattr(item, "notes", ""))
    return int(raw_index), start, end, scene_id, notes


def load_segments_from_source(source_path: str | Path) -> list[dict[str, Any]]:
    """Load scene or segment definitions from storyboard.json, cut_plan.json, or a list JSON."""
    data = read_json(source_path)
    if isinstance(data, dict):
        if "scenes" in data and isinstance(data["scenes"], list):
            return list(data["scenes"])
        if "keep_segments" in data and isinstance(data["keep_segments"], list):
            return list(data["keep_segments"])
        raise ValueError(
            f"Unsupported JSON object in {source_path}: expected 'scenes' or 'keep_segments' list."
        )
    if isinstance(data, list):
        return data
    raise ValueError(f"Unsupported JSON format in {source_path}")


def build_scene_render_command(
    input_path: str | Path,
    output_path: str | Path,
    start: float,
    end: float,
    *,
    has_video: bool = True,
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    fps: float | None = None,
    sample_rate: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an ffmpeg command to render one scene with uniform concat-safe encoding."""
    if start < 0:
        raise ValueError("start must be non-negative")
    if end <= start:
        raise ValueError(f"end ({end}) must be greater than start ({start})")
    duration = round(end - start, 3)

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start:.3f}",
        "-i",
        str(input_path),
        "-t",
        f"{duration:.3f}",
    ]

    if has_video:
        cmd.extend(
            [
                "-c:v",
                video_codec,
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
            ]
        )
        if fps is not None:
            if fps <= 0:
                raise ValueError("fps must be positive")
            cmd.extend(["-r", f"{fps:g}"])
        cmd.extend(
            [
                "-c:a",
                audio_codec,
                "-b:a",
                audio_bitrate,
                "-ar",
                str(sample_rate),
                "-movflags",
                "+faststart",
            ]
        )
    else:
        cmd.extend(
            [
                "-vn",
                "-c:a",
                audio_codec,
                "-b:a",
                audio_bitrate,
                "-ar",
                str(sample_rate),
            ]
        )

    cmd.append(str(output_path))
    return cmd


def generate_render_plan(
    input_path: str | Path,
    segments: Sequence[Any],
    output_dir: str | Path,
    *,
    prefix: str = "scene",
    zero_pad: int = 3,
    ext: str | None = None,
    concat_list_name: str = "concat_list.txt",
    final_output_path: str | Path | None = None,
    has_video: bool | None = None,
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    fps: float | None = None,
    sample_rate: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
) -> RenderPlan:
    """Create a deterministic per-scene RenderPlan before invoking ffmpeg."""
    if not segments:
        raise ValueError("Cannot generate a render plan with zero segments")

    video_flag = (not is_audio_only(input_path)) if has_video is None else has_video
    chosen_ext = (ext or (Path(input_path).suffix.lstrip(".") if not video_flag else "mp4")).lstrip(".")
    if not chosen_ext:
        chosen_ext = "mp4" if video_flag else "m4a"

    out_dir = Path(output_dir)
    jobs: list[SceneRenderJob] = []

    for fallback_idx, seg in enumerate(segments, start=1):
        idx, start, end, _raw_id, notes = _extract_segment_fields(seg, fallback_idx)
        if start < 0 or end <= start:
            raise ValueError(
                f"Invalid segment range for scene {idx}: start={start}, end={end}"
            )
        r_start = round(start, 3)
        r_end = round(end, 3)
        dur = round(r_end - r_start, 3)
        scene_id = f"{prefix}_{idx:0{zero_pad}d}"
        filename = scene_filename(idx, prefix=prefix, zero_pad=zero_pad, ext=chosen_ext)
        output_file = out_dir / filename
        cmd = build_scene_render_command(
            input_path,
            output_file,
            r_start,
            r_end,
            has_video=video_flag,
            video_codec=video_codec,
            audio_codec=audio_codec,
            crf=crf,
            preset=preset,
            audio_bitrate=audio_bitrate,
            fps=fps,
            sample_rate=sample_rate,
            ffmpeg_bin=ffmpeg_bin,
        )
        jobs.append(
            SceneRenderJob(
                index=idx,
                scene_id=scene_id,
                start=r_start,
                end=r_end,
                duration=dur,
                output_file=str(output_file),
                command=cmd,
                status="pending",
                notes=notes,
            )
        )

    concat_list_path = str(out_dir / concat_list_name)
    final_str = str(final_output_path) if final_output_path is not None else None
    return RenderPlan(
        input_path=str(input_path),
        output_dir=str(out_dir),
        concat_list_path=concat_list_path,
        final_output_path=final_str,
        has_video=video_flag,
        video_codec=video_codec,
        audio_codec=audio_codec,
        crf=crf,
        preset=preset,
        audio_bitrate=audio_bitrate,
        sample_rate=sample_rate,
        jobs=jobs,
    )


def _escape_concat_path(path_str: str) -> str:
    """Escape a file path for ffmpeg's concat demuxer list syntax."""
    return path_str.replace("'", "'\\''")


def generate_concat_list(
    jobs: Sequence[SceneRenderJob],
    *,
    relative_to: str | Path | None = None,
) -> str:
    """Generate ffmpeg concat demuxer file content for ordered scene files."""
    if not jobs:
        raise ValueError("Cannot build concat list with zero jobs")

    base_dir = Path(relative_to) if relative_to is not None else None
    lines: list[str] = []
    for job in sorted(jobs, key=lambda item: item.index):
        target = Path(job.output_file)
        if base_dir is not None:
            try:
                entry = target.relative_to(base_dir).as_posix()
            except ValueError:
                entry = target.as_posix()
        else:
            entry = target.name
        lines.append(f"file '{_escape_concat_path(entry)}'")
    return "\n".join(lines) + "\n"


def build_concat_command(
    concat_list_path: str | Path,
    final_output_path: str | Path,
    *,
    reencode: bool = False,
    has_video: bool = True,
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an ffmpeg command to concatenate rendered scene files."""
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list_path),
    ]
    if not reencode:
        cmd.extend(["-c", "copy"])
    elif has_video:
        cmd.extend(
            [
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
        cmd.extend(["-vn", "-c:a", audio_codec, "-b:a", audio_bitrate])

    cmd.append(str(final_output_path))
    return cmd


def execute_render_plan(
    plan: RenderPlan,
    *,
    only_scenes: set[int] | None = None,
    skip_existing: bool = False,
    concat: bool = False,
    reencode_concat: bool = False,
    plan_path: str | Path | None = None,
    dry_run: bool = False,
    ffmpeg_bin: str = "ffmpeg",
    runner: Runner = subprocess.run,
) -> tuple[RenderPlan, list[str] | None]:
    """Render selected scenes independently, write concat list, and optionally concatenate."""
    if not dry_run and runner is subprocess.run:
        ensure_binary(ffmpeg_bin)

    out_dir = Path(plan.output_dir)
    concat_path = Path(plan.concat_list_path)

    if only_scenes is not None:
        known = {job.index for job in plan.jobs}
        unknown = sorted(only_scenes - known)
        if unknown:
            raise ValueError(
                f"Requested scene index(es) not found in render plan: {unknown}"
            )

    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    updated_jobs: list[SceneRenderJob] = []
    for job in plan.jobs:
        if only_scenes is not None and job.index not in only_scenes:
            updated_jobs.append(replace(job, status="skipped"))
            continue

        if skip_existing and Path(job.output_file).exists():
            updated_jobs.append(replace(job, status="cached"))
            continue

        if dry_run:
            updated_jobs.append(replace(job, status="planned"))
        else:
            Path(job.output_file).parent.mkdir(parents=True, exist_ok=True)
            run_command(job.command, runner=runner, check=True)
            updated_jobs.append(replace(job, status="rendered"))

    updated_plan = replace(plan, jobs=updated_jobs)

    concat_content = generate_concat_list(updated_plan.jobs, relative_to=concat_path.parent)
    if not dry_run:
        concat_path.parent.mkdir(parents=True, exist_ok=True)
        concat_path.write_text(concat_content, encoding="utf-8")

    if plan_path is not None:
        write_json(plan_path, updated_plan.to_dict())

    concat_cmd: list[str] | None = None
    if concat:
        if not updated_plan.final_output_path:
            raise ValueError("final_output_path must be set when concat=True")
        concat_cmd = build_concat_command(
            concat_path,
            updated_plan.final_output_path,
            reencode=reencode_concat,
            has_video=updated_plan.has_video,
            video_codec=updated_plan.video_codec,
            audio_codec=updated_plan.audio_codec,
            crf=updated_plan.crf,
            preset=updated_plan.preset,
            audio_bitrate=updated_plan.audio_bitrate,
            ffmpeg_bin=ffmpeg_bin,
        )
        if not dry_run:
            Path(updated_plan.final_output_path).parent.mkdir(parents=True, exist_ok=True)
            run_command(concat_cmd, runner=runner, check=True)

    return updated_plan, concat_cmd


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export each scene as its own numbered file before optional concatenation."
    )
    parser.add_argument("input", help="Path to source video or audio file.")
    parser.add_argument(
        "--source",
        required=True,
        help="Path to storyboard.json, cut_plan.json, or a JSON list of {start, end} segments.",
    )
    parser.add_argument(
        "-o",
        "--out-dir",
        default="scenes",
        help="Directory to write individual scene files (default: scenes).",
    )
    parser.add_argument(
        "--prefix",
        default="scene",
        help="Output filename prefix (default: scene).",
    )
    parser.add_argument(
        "--zero-pad",
        type=int,
        default=3,
        help="Digits used for zero-padded scene numbering (default: 3).",
    )
    parser.add_argument(
        "--ext",
        default=None,
        help="Output container extension (default: mp4 for video, source ext for audio).",
    )
    parser.add_argument(
        "--scenes",
        default=None,
        help="Only render specific scene indices/ranges (e.g. '2' or '1,3-5').",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip rendering scenes whose output file already exists.",
    )
    parser.add_argument(
        "--concat",
        action="store_true",
        help="Concatenate rendered scene files into --final-output after scene export.",
    )
    parser.add_argument(
        "--final-output",
        default=None,
        help="Destination path for final concatenated output (used with --concat).",
    )
    parser.add_argument(
        "--reencode-concat",
        action="store_true",
        help="Re-encode during final concat instead of using stream copy.",
    )
    parser.add_argument(
        "--plan-out",
        default=None,
        help="Path to write render_plan.json (default: <out-dir>/render_plan.json).",
    )
    parser.add_argument(
        "--audio-only",
        action="store_true",
        help="Render audio-only scene files.",
    )
    parser.add_argument("--video-codec", default="libx264")
    parser.add_argument("--audio-codec", default="aac")
    parser.add_argument("--crf", type=int, default=20)
    parser.add_argument("--preset", default="medium")
    parser.add_argument("--audio-bitrate", default="192k")
    parser.add_argument("--fps", type=float, default=None)
    parser.add_argument("--sample-rate", type=int, default=48000)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build render plan without running ffmpeg.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        segments = load_segments_from_source(args.source)
        only_scenes = parse_scene_selection(args.scenes) if args.scenes else None
        has_video = False if args.audio_only else None
        final_out = args.final_output
        if args.concat and not final_out:
            ext = (args.ext or ("m4a" if args.audio_only else "mp4")).lstrip(".")
            final_out = str(Path(args.out_dir).parent / f"final.{ext}")

        plan = generate_render_plan(
            args.input,
            segments,
            args.out_dir,
            prefix=args.prefix,
            zero_pad=args.zero_pad,
            ext=args.ext,
            final_output_path=final_out,
            has_video=has_video,
            video_codec=args.video_codec,
            audio_codec=args.audio_codec,
            crf=args.crf,
            preset=args.preset,
            audio_bitrate=args.audio_bitrate,
            fps=args.fps,
            sample_rate=args.sample_rate,
            ffmpeg_bin=args.ffmpeg,
        )
        plan_out = args.plan_out or str(Path(args.out_dir) / "render_plan.json")
        updated_plan, concat_cmd = execute_render_plan(
            plan,
            only_scenes=only_scenes,
            skip_existing=args.skip_existing,
            concat=args.concat,
            reencode_concat=args.reencode_concat,
            plan_path=plan_out,
            dry_run=args.dry_run,
            ffmpeg_bin=args.ffmpeg,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    counts: dict[str, int] = {}
    for job in updated_plan.jobs:
        counts[job.status] = counts.get(job.status, 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    print(f"Scenes: {len(updated_plan.jobs)} ({summary})")
    print(f"Render plan: {plan_out}")
    print(f"Concat list: {updated_plan.concat_list_path}")
    if concat_cmd and updated_plan.final_output_path:
        print(f"Final output: {updated_plan.final_output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
