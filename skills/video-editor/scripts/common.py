"""Shared helpers for the video-editor skill."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Sequence

AUDIO_EXTENSIONS = frozenset(
    {".aac", ".aif", ".aiff", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".wma"}
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


def format_timestamp(seconds: float) -> str:
    """Format a duration in seconds as HH:MM:SS.mmm."""
    clamped = max(0.0, float(seconds))
    total_ms = round(clamped * 1000)
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def parse_timestamp(value: str | int | float) -> float:
    """Parse seconds from a number or HH:MM:SS[.mmm] / MM:SS[.mmm] string."""
    if isinstance(value, (int, float)):
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0:
            raise ValueError(f"Invalid timestamp: {value!r}")
        return parsed

    text = value.strip()
    if not text:
        raise ValueError("Timestamp string cannot be empty")

    if ":" not in text:
        parsed = float(text)
        if not math.isfinite(parsed) or parsed < 0:
            raise ValueError(f"Invalid timestamp: {value!r}")
        return parsed

    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid timestamp format: {value!r}")

    nums = [float(p) for p in parts]
    if any((not math.isfinite(n) or n < 0) for n in nums):
        raise ValueError(f"Invalid timestamp value: {value!r}")

    if len(nums) == 2:
        minutes, secs = nums
        return minutes * 60.0 + secs
    hours, minutes, secs = nums
    return hours * 3600.0 + minutes * 60.0 + secs


def is_audio_only(path: str | Path) -> bool:
    """Return True if the file extension indicates an audio-only container."""
    return Path(path).suffix.lower() in AUDIO_EXTENSIONS


def ensure_binary(binary: str) -> str:
    """Verify that an external binary (such as ffmpeg or ffprobe) is on PATH."""
    resolved = shutil.which(binary)
    if resolved is None:
        raise FileNotFoundError(
            f"Required executable '{binary}' was not found on PATH. "
            "Install ffmpeg (which includes ffprobe) and retry."
        )
    return resolved


def run_command(
    cmd: Sequence[str],
    *,
    runner: Runner = subprocess.run,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess command capturing stdout/stderr as text."""
    result = runner(
        list(cmd),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if len(detail) > 1000:
            detail = detail[-1000:]
        raise RuntimeError(
            f"Command failed (exit {result.returncode}): {' '.join(cmd)}\n{detail}"
        )
    return result


def probe_duration(
    input_path: str | Path,
    *,
    ffprobe_bin: str = "ffprobe",
    runner: Runner = subprocess.run,
) -> float:
    """Return media duration in seconds using ffprobe."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(input_path),
    ]
    result = run_command(cmd, runner=runner, check=True)
    raw = result.stdout.strip()
    try:
        duration = float(raw)
    except ValueError as exc:
        raise ValueError(f"Could not parse ffprobe duration '{raw}' for {input_path}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"Invalid media duration {duration} for {input_path}")
    return duration


def probe_streams(
    input_path: str | Path,
    *,
    ffprobe_bin: str = "ffprobe",
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Return parsed JSON stream and format metadata from ffprobe."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(input_path),
    ]
    result = run_command(cmd, runner=runner, check=True)
    data = json.loads(result.stdout or "{}")
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected ffprobe JSON output for {input_path}")
    return data


def has_video_stream(probe_data: dict[str, Any]) -> bool:
    """Return True if ffprobe output contains a video stream."""
    return any(
        stream.get("codec_type") == "video"
        for stream in probe_data.get("streams", [])
        if isinstance(stream, dict)
    )


def has_audio_stream(probe_data: dict[str, Any]) -> bool:
    """Return True if ffprobe output contains an audio stream."""
    return any(
        stream.get("codec_type") == "audio"
        for stream in probe_data.get("streams", [])
        if isinstance(stream, dict)
    )


def write_json(path: str | Path, data: Any) -> Path:
    """Write formatted UTF-8 JSON to disk, creating parent directories if needed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return target


def read_json(path: str | Path) -> Any:
    """Read UTF-8 JSON from disk."""
    return json.loads(Path(path).read_text(encoding="utf-8"))
