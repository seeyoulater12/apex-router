"""Tests for scene boundary detection, frame extraction, and storyboard output."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from storyboard import (  # noqa: E402
    Storyboard,
    build_extract_frame_command,
    build_scene_detect_command,
    build_scenes_from_boundaries,
    build_scenes_from_cut_plan,
    choose_frame_time,
    generate_storyboard,
    parse_showinfo_boundaries,
    render_storyboard_markdown,
)


def _completed(args: list[str], *, stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class TestSceneParsingAndFrames(unittest.TestCase):
    def test_parse_showinfo_boundaries_with_optional_scores(self) -> None:
        stderr = "\n".join(
            [
                "[Parsed_showinfo_1 @ 0x1] n:   0 pts:  12000 pts_time:12.500000 pos:1234",
                "lavfi.scene_score=0.451234",
                "[Parsed_showinfo_1 @ 0x1] n:   1 pts:   4000 pts_time:4.000 pos:500",
            ]
        )
        boundaries = parse_showinfo_boundaries(stderr)
        self.assertEqual(boundaries, [(4.0, None), (12.5, 0.4512)])

    def test_choose_frame_time_positions(self) -> None:
        self.assertEqual(choose_frame_time(10.0, 20.0, position="middle"), 15.0)
        self.assertEqual(choose_frame_time(10.0, 20.0, position="start"), 10.1)
        self.assertEqual(choose_frame_time(10.0, 20.0, position="end"), 19.9)
        self.assertEqual(choose_frame_time(10.0, 20.0, frame_offset=2.5), 12.5)
        self.assertEqual(choose_frame_time(10.0, 12.0, frame_offset=9.0), 12.0)

    def test_build_scenes_enforces_min_duration_and_merges_short_tail(self) -> None:
        scenes = build_scenes_from_boundaries(
            [(0.2, 0.4), (4.0, 0.5), (4.2, 0.6), (9.8, 0.7)],
            total_duration=10.0,
            min_scene_duration=0.5,
            frames_dir="frames",
            frame_ext="jpg",
        )
        self.assertEqual(len(scenes), 2)
        self.assertEqual(scenes[0].scene_id, "scene_001")
        self.assertEqual((scenes[0].start, scenes[0].end, scenes[0].duration), (0.0, 4.0, 4.0))
        self.assertEqual(scenes[0].thumbnail, "frames/scene_001.jpg")
        self.assertEqual(scenes[1].scene_id, "scene_002")
        self.assertEqual((scenes[1].start, scenes[1].end, scenes[1].duration), (4.0, 10.0, 6.0))
        self.assertEqual(scenes[1].score, 0.5)

    def test_no_boundaries_creates_single_scene(self) -> None:
        scenes = build_scenes_from_boundaries([], total_duration=7.5)
        self.assertEqual(len(scenes), 1)
        self.assertEqual((scenes[0].start, scenes[0].end), (0.0, 7.5))
        self.assertEqual(scenes[0].frame_time, 3.75)

    def test_build_scenes_from_cut_plan(self) -> None:
        cut_data = {
            "total_duration": 10.0,
            "keep_segments": [
                {"index": 1, "start": 0.0, "end": 3.0},
                {"index": 2, "start": 5.0, "end": 9.0, "notes": "Key point"},
            ],
        }
        scenes = build_scenes_from_cut_plan(cut_data, frame_ext="png", frames_dir="thumbs")
        self.assertEqual(len(scenes), 2)
        self.assertEqual(scenes[0].thumbnail, "thumbs/scene_001.png")
        self.assertEqual(scenes[1].notes, "Key point")
        self.assertEqual(scenes[1].frame_time, 7.0)

    def test_command_builders(self) -> None:
        detect_cmd = build_scene_detect_command("video.mp4", threshold=0.25)
        self.assertIn("select='gt(scene,0.25)',showinfo", detect_cmd)
        frame_cmd = build_extract_frame_command("video.mp4", "out/scene_001.jpg", 3.5, width=480)
        self.assertIn("-ss", frame_cmd)
        self.assertIn("3.500", frame_cmd)
        self.assertIn("scale=480:-2", frame_cmd)


class TestStoryboardOutput(unittest.TestCase):
    def test_markdown_contains_timestamps_thumbnails_and_escaped_notes(self) -> None:
        scenes = build_scenes_from_boundaries(
            [(4.0, 0.42)],
            total_duration=9.0,
            default_notes="A | B note",
        )
        sb = Storyboard(
            input_path="cleaned.mp4",
            total_duration=9.0,
            scene_threshold=0.3,
            min_scene_duration=0.5,
            frame_position="middle",
            scenes=scenes,
        )
        md = render_storyboard_markdown(sb, title="Review Board")
        self.assertIn("# Review Board", md)
        self.assertIn("| `scene_001` | `00:00:00.000` | `00:00:04.000` | 4.000s | `frames/scene_001.jpg` | A \\| B note |", md)
        self.assertIn("![scene_001](frames/scene_001.jpg)", md)
        self.assertIn("![scene_002](frames/scene_002.jpg)", md)
        self.assertIn("`0.4200`", md)

    def test_generate_storyboard_mocked_runner(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return _completed(cmd, stdout="12.0\n")
            if "-vf" in cmd and "showinfo" in " ".join(cmd):
                return _completed(
                    cmd,
                    stderr="[Parsed_showinfo_1 @ 0x1] n: 0 pts: 5000 pts_time:5.000\n",
                )
            return _completed(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "storyboard"
            sb, written, frame_cmds = generate_storyboard(
                "cleaned.mp4",
                out_dir,
                output_format="both",
                threshold=0.3,
                min_scene_duration=0.5,
                runner=fake_runner,
            )
            self.assertEqual(len(sb.scenes), 2)
            self.assertEqual(len(frame_cmds), 2)
            # 1 ffprobe + 1 detect + 2 frame extractions
            self.assertEqual(len(calls), 4)
            self.assertTrue(written["markdown"].exists())
            self.assertTrue(written["json"].exists())

            data = json.loads(written["json"].read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], "1.0")
            self.assertEqual(data["scene_count"], 2)
            self.assertEqual(data["scenes"][0]["thumbnail"], "frames/scene_001.jpg")

    def test_generate_storyboard_from_cut_plan_dry_run(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            return _completed(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            cut_plan_path = Path(tmp) / "cut_plan.json"
            cut_plan_path.write_text(
                json.dumps(
                    {
                        "total_duration": 10.0,
                        "keep_segments": [
                            {"index": 1, "start": 0.5, "end": 3.5},
                            {"index": 2, "start": 6.0, "end": 9.5},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = Path(tmp) / "sb"
            sb, written, frame_cmds = generate_storyboard(
                "raw.mp4",
                out_dir,
                cut_plan_path=cut_plan_path,
                dry_run=True,
                runner=fake_runner,
            )
            self.assertEqual(calls, [])
            self.assertEqual(len(sb.scenes), 2)
            self.assertEqual(len(frame_cmds), 2)
            self.assertTrue(written["json"].exists())
            md_text = written["markdown"].read_text(encoding="utf-8")
            self.assertIn("Cut plan:", md_text)


if __name__ == "__main__":
    unittest.main()
