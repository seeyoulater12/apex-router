#!/usr/bin/env python3
"""End-to-end orchestrator: cut dead air -> storyboard -> per-scene renders -> optional concat."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .common import Runner, is_audio_only
    from .cut_dead_air import cut_dead_air
    from .render_scenes import execute_render_plan, generate_render_plan
    from .storyboard import generate_storyboard
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import Runner, is_audio_only  # type: ignore[no-redef]
    from cut_dead_air import cut_dead_air  # type: ignore[no-redef]
    from render_scenes import execute_render_plan, generate_render_plan  # type: ignore[no-redef]
    from storyboard import generate_storyboard  # type: ignore[no-redef]


def run_pipeline(
    input_path: str | Path,
    work_dir: str | Path,
    *,
    noise_db: float = -35.0,
    min_silence_duration: float = 0.6,
    pad_start: float = 0.15,
    pad_end: float = 0.15,
    scene_threshold: float = 0.3,
    min_scene_duration: float = 0.5,
    frame_position: str = "middle",
    scene_source: str = "detect",
    skip_cut: bool = False,
    concat: bool = False,
    audio_only: bool = False,
    total_duration: float | None = None,
    dry_run: bool = False,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Run the full editing workflow and return paths and summaries."""
    if scene_source not in ("detect", "cut-plan"):
        raise ValueError("scene_source must be 'detect' or 'cut-plan'")

    root = Path(work_dir)
    in_path = Path(input_path)
    has_video = not (audio_only or is_audio_only(in_path))
    ext = in_path.suffix.lstrip(".") if not has_video else "mp4"
    if not ext:
        ext = "mp4" if has_video else "m4a"

    artifacts: dict[str, Any] = {"work_dir": str(root)}
    active_media = in_path
    cut_plan_path: Path | None = None

    if not skip_cut:
        cut_plan_path = root / "cut_plan.json"
        cleaned_path = root / f"cleaned.{ext}"
        plan, _ = cut_dead_air(
            in_path,
            cleaned_path,
            plan_path=cut_plan_path,
            noise_db=noise_db,
            min_silence_duration=min_silence_duration,
            pad_start=pad_start,
            pad_end=pad_end,
            total_duration=total_duration,
            has_video=has_video,
            dry_run=dry_run,
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=ffprobe_bin,
            runner=runner,
        )
        artifacts["cut_plan"] = str(cut_plan_path)
        artifacts["cleaned_media"] = str(cleaned_path)
        artifacts["kept_segments"] = len(plan.keep_segments)
        if not plan.keep_segments:
            raise ValueError("Cut plan kept zero segments; aborting pipeline.")
        if scene_source == "detect":
            active_media = cleaned_path

    storyboard_dir = root / "storyboard"
    use_cut_plan = cut_plan_path if (scene_source == "cut-plan" and cut_plan_path) else None
    if has_video:
        sb_duration = total_duration if use_cut_plan is None else None
        sb, written, _ = generate_storyboard(
            active_media,
            storyboard_dir,
            output_format="both",
            threshold=scene_threshold,
            min_scene_duration=min_scene_duration,
            frame_position=frame_position,
            cut_plan_path=use_cut_plan,
            total_duration=sb_duration,
            dry_run=dry_run,
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=ffprobe_bin,
            runner=runner,
        )
        artifacts["storyboard"] = {k: str(v) for k, v in written.items()}
        segments_for_render: Sequence[Any] = sb.scenes
    else:
        if use_cut_plan is None and cut_plan_path is not None:
            use_cut_plan = cut_plan_path
        if use_cut_plan is not None:
            from json import loads

            cut_data = loads(use_cut_plan.read_text(encoding="utf-8"))
            segments_for_render = cut_data.get("keep_segments", [])
        else:
            raise ValueError("Audio-only pipeline requires dead-air cutting (cannot use visual scene detect).")

    scenes_dir = root / "scenes"
    final_path = root / f"final.{ext}"
    render_plan = generate_render_plan(
        active_media,
        segments_for_render,
        scenes_dir,
        ext=ext,
        final_output_path=final_path,
        has_video=has_video,
        ffmpeg_bin=ffmpeg_bin,
    )
    render_plan_path = scenes_dir / "render_plan.json"
    executed_plan, concat_cmd = execute_render_plan(
        render_plan,
        concat=concat,
        plan_path=render_plan_path,
        dry_run=dry_run,
        ffmpeg_bin=ffmpeg_bin,
        runner=runner,
    )
    artifacts["render_plan"] = str(render_plan_path)
    artifacts["concat_list"] = executed_plan.concat_list_path
    artifacts["scene_count"] = len(executed_plan.jobs)
    if concat and concat_cmd is not None:
        artifacts["final_output"] = str(final_path)
    return artifacts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run raw footage through cut dead air, storyboard, per-scene render, and optional concat."
    )
    parser.add_argument("input", help="Path to raw input video or audio file.")
    parser.add_argument(
        "-o",
        "--work-dir",
        default="build/video-edit",
        help="Working directory for plans, storyboard, scenes, and final output.",
    )
    parser.add_argument("--noise-db", type=float, default=-35.0)
    parser.add_argument("--min-silence", type=float, default=0.6)
    parser.add_argument("--pad-start", type=float, default=0.15)
    parser.add_argument("--pad-end", type=float, default=0.15)
    parser.add_argument("--scene-threshold", type=float, default=0.3)
    parser.add_argument("--min-scene", type=float, default=0.5)
    parser.add_argument(
        "--frame-position",
        choices=("start", "middle", "end"),
        default="middle",
    )
    parser.add_argument(
        "--scene-source",
        choices=("detect", "cut-plan"),
        default="detect",
        help="Build storyboard/scenes via ffmpeg scene detection or directly from cut_plan.json.",
    )
    parser.add_argument("--skip-cut", action="store_true")
    parser.add_argument(
        "--concat",
        action="store_true",
        help="Concatenate rendered scenes into final.<ext>.",
    )
    parser.add_argument("--audio-only", action="store_true")
    parser.add_argument("--duration", type=float, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        artifacts = run_pipeline(
            args.input,
            args.work_dir,
            noise_db=args.noise_db,
            min_silence_duration=args.min_silence,
            pad_start=args.pad_start,
            pad_end=args.pad_end,
            scene_threshold=args.scene_threshold,
            min_scene_duration=args.min_scene,
            frame_position=args.frame_position,
            scene_source=args.scene_source,
            skip_cut=args.skip_cut,
            concat=args.concat,
            audio_only=args.audio_only,
            total_duration=args.duration,
            dry_run=args.dry_run,
            ffmpeg_bin=args.ffmpeg,
            ffprobe_bin=args.ffprobe,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Pipeline complete in {artifacts['work_dir']}")
    print(f"  Scenes planned/rendered: {artifacts['scene_count']}")
    print(f"  Render plan: {artifacts['render_plan']}")
    if "final_output" in artifacts:
        print(f"  Final output: {artifacts['final_output']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
