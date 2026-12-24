---
name: video-editor
description: Edit video and audio files with ffmpeg by cutting dead air (silencedetect with safe padding), generating Markdown/JSON storyboards with scene thumbnails, and exporting each scene as an independent numbered clip before final concatenation.
---

# Video Editor Skill

Use this skill when editing raw video or audio footage with `ffmpeg`.

## Core Workflow

1. **Cut dead air** (`scripts/cut_dead_air.py`):
   Run `ffmpeg` `silencedetect` with configurable noise threshold (`--noise-db`), minimum silence duration (`--min-silence`), and safety padding (`--pad-start` / `--pad-end` or `--padding`) so speech transients and word tails are not clipped. Writes `cut_plan.json` and optionally exports trimmed media.
2. **Generate storyboard** (`scripts/storyboard.py`):
   Extract scene/shot boundaries via `ffmpeg`'s scene filter (`select='gt(scene,THRESHOLD)',showinfo`) or reuse `--from-cut-plan cut_plan.json`. Extracts representative thumbnail frames and outputs `storyboard.md` and/or `storyboard.json` with timestamps, durations, thumbnail paths, and notes.
3. **Render scenes separately** (`scripts/render_scenes.py`):
   Export every scene as its own numbered file (`scene_001.mp4`, `scene_002.mp4`, ...) with uniform concat-safe encoding parameters, write `render_plan.json` and `concat_list.txt`, and support selective re-rendering (`--scenes 2,4-5`) before running `--concat`.
4. **End-to-end pipeline** (`scripts/pipeline.py`):
   Run steps 1–3 (and optionally final concatenation) in a single command.

## Key Commands

```bash
# 1. Cut dead air
python3 skills/video-editor/scripts/cut_dead_air.py raw.mp4 -o build/cleaned.mp4 --plan-out build/cut_plan.json --noise-db -35 --min-silence 0.6 --padding 0.15

# 2. Generate storyboard (Markdown + JSON + thumbnails)
python3 skills/video-editor/scripts/storyboard.py build/cleaned.mp4 -o build/storyboard --threshold 0.3 --min-scene 0.5

# 3. Render scenes independently, then concatenate after review
python3 skills/video-editor/scripts/render_scenes.py build/cleaned.mp4 --source build/storyboard/storyboard.json -o build/scenes
python3 skills/video-editor/scripts/render_scenes.py build/cleaned.mp4 --source build/storyboard/storyboard.json -o build/scenes --scenes 2 --concat --final-output build/final.mp4
```

## Guidelines

- Always verify `ffmpeg` and `ffprobe` are available before running non-dry-run commands.
- Prefer `--dry-run` when inspecting cut plans, storyboard layouts, or render commands before encoding.
- Keep scenes rendered separately so individual shots can be reviewed or replaced without re-encoding the entire timeline.
- Consult `references/ffmpeg-commands.md` for filter tuning and `references/schemas.md` for JSON artifact structures.
