# Video Editor Skill

A Python + `ffmpeg` workflow skill for turning raw video or audio footage into clean, reviewable edits in three explicit stages:

1. **Cut dead air** using `ffmpeg`'s `silencedetect` filter with configurable threshold, minimum duration, and safe speech padding.
2. **Generate a storyboard** with scene/shot boundaries, representative thumbnail frames, and Markdown/JSON documentation.
3. **Render scenes separately** as consistently named, zero-padded files (`scene_001.mp4`, `scene_002.mp4`, ...) so individual scenes can be reviewed or re-rendered independently before final concatenation.

## Requirements

- **Python 3.10+** (standard library only; no third-party runtime packages required)
- **`ffmpeg`** and **`ffprobe`** available on `PATH` (for media inspection, silence/scene detection, frame extraction, and rendering)
- **`pytest`** (optional, for running the unit test suite; tests mock `ffmpeg`/`ffprobe` and require no real media files)

### Installing ffmpeg

- **Ubuntu/Debian:** `sudo apt-get install ffmpeg`
- **macOS (Homebrew):** `brew install ffmpeg`
- **Windows (winget):** `winget install Gyan.FFmpeg`

## Folder Layout

```text
skills/video-editor/
├── SKILL.md                       # Skill metadata and concise agent instructions
├── README.md                      # Documentation, options, examples, and workflow
├── scripts/
│   ├── __init__.py
│   ├── common.py                  # Shared helpers (ffmpeg checks, probing, timestamps, JSON I/O)
│   ├── cut_dead_air.py            # Silence detection, padded cut-plan generation, media trim
│   ├── storyboard.py              # Scene boundary detection, thumbnail extraction, MD/JSON output
│   ├── render_scenes.py           # Per-scene render plan, independent export, re-render, concat
│   └── pipeline.py                # End-to-end orchestrator across all stages
├── references/
│   ├── ffmpeg-commands.md         # Reference ffmpeg/ffprobe commands and filter tuning notes
│   └── schemas.md                 # JSON field reference for generated plan/storyboard artifacts
└── tests/
    ├── __init__.py
    ├── test_cut_dead_air.py       # Unit tests for silencedetect parsing and cut plans
    ├── test_storyboard.py         # Unit tests for scene boundaries, frames, MD/JSON output
    └── test_render_scenes.py      # Unit tests for render planning, re-render, concat, and pipeline
```

## Workflow: Raw Footage to Final Output

```text
raw.mp4
  │
  ▼  1. cut_dead_air.py
cut_plan.json + cleaned.mp4
  │
  ▼  2. storyboard.py
storyboard/
  ├── storyboard.md
  ├── storyboard.json
  └── frames/scene_001.jpg ...
  │
  ▼  3. render_scenes.py
scenes/
  ├── render_plan.json
  ├── concat_list.txt
  ├── scene_001.mp4 ...
  │  (review or re-render individual scenes with --scenes)
  ▼  4. render_scenes.py --concat
final.mp4
```

You can run each stage step by step (recommended for review) or run the entire sequence via `pipeline.py`.

## Usage Examples

### 1. Cut Dead Air

Detect silence and write a JSON cut plan without rendering yet:

```bash
python3 skills/video-editor/scripts/cut_dead_air.py raw.mp4 \
  --plan-out build/cut_plan.json \
  --noise-db -35 \
  --min-silence 0.6 \
  --padding 0.15 \
  --dry-run
```

Render trimmed video with asymmetric lead-in/tail padding:

```bash
python3 skills/video-editor/scripts/cut_dead_air.py raw.mp4 \
  -o build/cleaned.mp4 \
  --plan-out build/cut_plan.json \
  --noise-db -32 \
  --min-silence 0.5 \
  --pad-start 0.12 \
  --pad-end 0.20 \
  --merge-gap 0.10
```

Audio-only mode:

```bash
python3 skills/video-editor/scripts/cut_dead_air.py podcast.wav \
  -o build/podcast_clean.wav \
  --plan-out build/cut_plan.json \
  --audio-only \
  --audio-codec pcm_s16le
```

### 2. Generate a Storyboard

Detect visual scene changes and extract middle-frame thumbnails:

```bash
python3 skills/video-editor/scripts/storyboard.py build/cleaned.mp4 \
  -o build/storyboard \
  --format both \
  --threshold 0.3 \
  --min-scene 0.5 \
  --frame-position middle \
  --frame-width 640 \
  --title "Draft Edit Storyboard"
```

Build a storyboard directly from `cut_plan.json` (useful for talking-head recordings with minimal camera cuts):

```bash
python3 skills/video-editor/scripts/storyboard.py raw.mp4 \
  -o build/storyboard \
  --from-cut-plan build/cut_plan.json \
  --frame-position start \
  --frame-ext png
```

### 3. Render Scenes Separately (and Re-render Selectively)

Export every scene as its own numbered clip before concatenation:

```bash
python3 skills/video-editor/scripts/render_scenes.py build/cleaned.mp4 \
  --source build/storyboard/storyboard.json \
  -o build/scenes
```

After reviewing the exported scenes, re-render only scene 2 and scenes 4–5:

```bash
python3 skills/video-editor/scripts/render_scenes.py build/cleaned.mp4 \
  --source build/storyboard/storyboard.json \
  -o build/scenes \
  --scenes 2,4-5 \
  --crf 18
```

Once all scenes look right, concatenate them into a final output (stream copy by default since all scenes share uniform encoding parameters):

```bash
python3 skills/video-editor/scripts/render_scenes.py build/cleaned.mp4 \
  --source build/storyboard/storyboard.json \
  -o build/scenes \
  --skip-existing \
  --concat \
  --final-output build/final.mp4
```

### 4. End-to-End Pipeline

```bash
python3 skills/video-editor/scripts/pipeline.py raw.mp4 \
  -o build/video-edit \
  --noise-db -35 \
  --min-silence 0.6 \
  --scene-threshold 0.3 \
  --concat
```

Add `--scene-source cut-plan` to drive storyboard and per-scene exports directly from the silence-removal segments without running visual scene detection.

## CLI Options Reference

### `cut_dead_air.py`

| Option | Default | Description |
| --- | --- | --- |
| `-o, --output` | `None` | Path for trimmed output media |
| `--plan-out` | `None` | Path to write `cut_plan.json` |
| `--noise-db` | `-35.0` | Silence detection threshold in dB |
| `--min-silence` | `0.6` | Minimum silence duration in seconds |
| `--padding` | `None` | Symmetric padding before and after speech (overrides `--pad-start`/`--pad-end`) |
| `--pad-start` | `0.15` | Lead-in padding before speech starts (seconds) |
| `--pad-end` | `0.15` | Tail padding after speech ends (seconds) |
| `--min-keep` | `0.1` | Discard kept segments shorter than this duration (seconds) |
| `--merge-gap` | `0.0` | Merge adjacent keep segments separated by at most this gap (seconds) |
| `--duration` | `None` | Override `ffprobe` media duration (seconds) |
| `--audio-only` | `false` | Process audio stream only |
| `--video-codec` | `libx264` | Video encoder for trimmed output |
| `--audio-codec` | `aac` | Audio encoder for trimmed output |
| `--crf` | `20` | Constant Rate Factor for video encoding |
| `--preset` | `medium` | Video encoder preset |
| `--audio-bitrate` | `192k` | Audio bitrate |
| `--dry-run` | `false` | Generate cut plan without rendering output |
| `--print-command` | `false` | Print generated `ffmpeg` render command |

### `storyboard.py`

| Option | Default | Description |
| --- | --- | --- |
| `-o, --out-dir` | `storyboard` | Output directory for storyboard docs and `frames/` |
| `--format` | `both` | Output format: `md`, `json`, or `both` |
| `--threshold` | `0.3` | `ffmpeg` scene change threshold in `(0, 1]` |
| `--min-scene` | `0.5` | Minimum scene duration in seconds |
| `--frame-position` | `middle` | Thumbnail position within scene: `start`, `middle`, or `end` |
| `--frame-offset` | `None` | Explicit thumbnail offset from scene start (seconds) |
| `--frame-width` | `640` | Thumbnail width in pixels (height scales automatically) |
| `--frame-ext` | `jpg` | Thumbnail format: `jpg` or `png` |
| `--prefix` | `scene` | Scene ID prefix |
| `--zero-pad` | `3` | Zero-padding width for scene numbering |
| `--title` | `Storyboard` | Markdown document heading |
| `--from-cut-plan` | `None` | Build scenes from `cut_plan.json` instead of scene detection |
| `--duration` | `None` | Override `ffprobe` media duration (seconds) |
| `--dry-run` | `false` | Write storyboard docs without extracting frames |

### `render_scenes.py`

| Option | Default | Description |
| --- | --- | --- |
| `--source` | required | Path to `storyboard.json`, `cut_plan.json`, or JSON list of `{start, end}` |
| `-o, --out-dir` | `scenes` | Directory for individual scene files |
| `--prefix` | `scene` | Output filename prefix |
| `--zero-pad` | `3` | Zero-padding width for scene numbering |
| `--ext` | auto | Output extension (`mp4` for video, source ext for audio) |
| `--scenes` | all | Subset of scene indices/ranges to render (e.g. `2` or `1,3-5`) |
| `--skip-existing` | `false` | Reuse existing rendered scene files |
| `--concat` | `false` | Concatenate scenes after rendering |
| `--final-output` | auto | Path for final concatenated file |
| `--reencode-concat` | `false` | Re-encode during final concat instead of stream copy |
| `--plan-out` | `<out-dir>/render_plan.json` | Path to save render plan JSON |
| `--audio-only` | `false` | Export audio-only scene files |
| `--fps` | `None` | Optional constant frame rate across scenes |
| `--sample-rate` | `48000` | Uniform audio sample rate for concat compatibility |
| `--dry-run` | `false` | Write `render_plan.json` without running `ffmpeg` |

## Running Tests

Tests mock `ffmpeg` and `ffprobe` subprocess calls, so they run quickly without real media files or an installed `ffmpeg` binary:

```bash
pytest skills/video-editor/tests
```

Or with Python's built-in `unittest` runner:

```bash
python3 -m unittest discover -s skills/video-editor/tests -v
```
