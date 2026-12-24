"""Tests for per-scene render planning, selective re-rendering, concat, and pipeline."""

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

from pipeline import run_pipeline  # noqa: E402
from render_scenes import (  # noqa: E402
    build_concat_command,
    build_scene_render_command,
    execute_render_plan,
    generate_concat_list,
    generate_render_plan,
    load_segments_from_source,
    parse_scene_selection,
    scene_filename,
)


def _completed(args: list[str], *, stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class TestRenderPlanning(unittest.TestCase):
    def test_scene_filename_and_selection_parsing(self) -> None:
        self.assertEqual(scene_filename(1), "scene_001.mp4")
        self.assertEqual(scene_filename(12, prefix="shot", zero_pad=4, ext=".mov"), "shot_0012.mov")
        self.assertEqual(parse_scene_selection("2, 4-6, 2"), {2, 4, 5, 6})
        with self.assertRaises(ValueError):
            parse_scene_selection("5-2")
        with self.assertRaises(ValueError):
            parse_scene_selection("abc")

    def test_load_segments_from_multiple_json_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sb_path = Path(tmp) / "storyboard.json"
            sb_path.write_text(json.dumps({"scenes": [{"index": 1, "start": 0, "end": 2}]}), encoding="utf-8")
            self.assertEqual(len(load_segments_from_source(sb_path)), 1)

            cp_path = Path(tmp) / "cut_plan.json"
            cp_path.write_text(json.dumps({"keep_segments": [{"index": 1, "start": 1, "end": 3}]}), encoding="utf-8")
            self.assertEqual(len(load_segments_from_source(cp_path)), 1)

            raw_path = Path(tmp) / "segs.json"
            raw_path.write_text(json.dumps([{"start": 0, "end": 1.5}]), encoding="utf-8")
            self.assertEqual(len(load_segments_from_source(raw_path)), 1)

    def test_build_scene_render_command_uses_ss_before_i_and_t_duration(self) -> None:
        cmd = build_scene_render_command(
            "cleaned.mp4",
            "scenes/scene_002.mp4",
            3.5,
            8.0,
            fps=30,
            sample_rate=48000,
        )
        ss_idx = cmd.index("-ss")
        i_idx = cmd.index("-i")
        t_idx = cmd.index("-t")
        self.assertLess(ss_idx, i_idx)
        self.assertEqual(cmd[ss_idx + 1], "3.500")
        self.assertEqual(cmd[t_idx + 1], "4.500")
        self.assertIn("-r", cmd)
        self.assertEqual(cmd[cmd.index("-r") + 1], "30")

    def test_build_scene_render_command_audio_only(self) -> None:
        cmd = build_scene_render_command(
            "podcast.wav",
            "scenes/scene_001.wav",
            0.0,
            5.0,
            has_video=False,
            audio_codec="pcm_s16le",
        )
        self.assertIn("-vn", cmd)
        self.assertNotIn("-c:v", cmd)
        self.assertIn("pcm_s16le", cmd)

    def test_generate_render_plan_consistent_numbering(self) -> None:
        segments = [
            {"index": 1, "start": 0.0, "end": 4.0, "notes": "Intro"},
            {"index": 2, "start": 4.0, "end": 10.5, "notes": "Demo"},
        ]
        plan = generate_render_plan(
            "cleaned.mp4",
            segments,
            "build/scenes",
            final_output_path="build/final.mp4",
        )
        self.assertEqual([j.scene_id for j in plan.jobs], ["scene_001", "scene_002"])
        self.assertEqual(
            [Path(j.output_file).name for j in plan.jobs],
            ["scene_001.mp4", "scene_002.mp4"],
        )
        self.assertEqual(plan.to_dict()["total_duration"], 10.5)

    def test_generate_concat_list_escapes_quotes_and_orders(self) -> None:
        segments = [
            {"index": 2, "start": 2.0, "end": 5.0},
            {"index": 1, "start": 0.0, "end": 2.0},
        ]
        plan = generate_render_plan("in.mp4", segments, "team's/scenes")
        content = generate_concat_list(plan.jobs, relative_to="team's/scenes")
        self.assertEqual(content, "file 'scene_001.mp4'\nfile 'scene_002.mp4'\n")

        # Cross-directory entry escapes single quotes cleanly.
        cross = generate_concat_list(plan.jobs, relative_to="other_dir")
        self.assertIn("team'\\''s/scenes/scene_001.mp4", cross)

    def test_build_concat_command_copy_and_reencode(self) -> None:
        copy_cmd = build_concat_command("scenes/concat_list.txt", "final.mp4")
        self.assertIn("-c", copy_cmd)
        self.assertIn("copy", copy_cmd)

        re_cmd = build_concat_command("scenes/concat_list.txt", "final.mp4", reencode=True)
        self.assertIn("-c:v", re_cmd)
        self.assertNotIn("copy", re_cmd)


class TestRenderExecutionAndPipeline(unittest.TestCase):
    def test_execute_render_plan_full_and_concat(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            return _completed(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            scenes_dir = Path(tmp) / "scenes"
            plan_path = scenes_dir / "render_plan.json"
            final_path = Path(tmp) / "final.mp4"
            plan = generate_render_plan(
                "cleaned.mp4",
                [
                    {"index": 1, "start": 0.0, "end": 3.0},
                    {"index": 2, "start": 3.0, "end": 7.0},
                ],
                scenes_dir,
                final_output_path=final_path,
            )
            executed, concat_cmd = execute_render_plan(
                plan,
                concat=True,
                plan_path=plan_path,
                runner=fake_runner,
            )
            self.assertEqual(len(calls), 3)  # 2 scenes + 1 concat
            self.assertIsNotNone(concat_cmd)
            self.assertEqual([j.status for j in executed.jobs], ["rendered", "rendered"])
            self.assertTrue((scenes_dir / "concat_list.txt").exists())
            saved = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["scene_count"], 2)

    def test_selective_rerender_and_skip_existing(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            return _completed(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            scenes_dir = Path(tmp) / "scenes"
            scenes_dir.mkdir()
            (scenes_dir / "scene_001.mp4").write_bytes(b"existing")

            plan = generate_render_plan(
                "cleaned.mp4",
                [
                    {"index": 1, "start": 0.0, "end": 2.0},
                    {"index": 2, "start": 2.0, "end": 5.0},
                    {"index": 3, "start": 5.0, "end": 8.0},
                ],
                scenes_dir,
            )

            # Re-render only scene 2.
            executed, _ = execute_render_plan(plan, only_scenes={2}, runner=fake_runner)
            self.assertEqual(len(calls), 1)
            self.assertEqual([j.status for j in executed.jobs], ["skipped", "rendered", "skipped"])

            # Skip existing renders scenes 2 and 3, keeping cached scene 1.
            calls.clear()
            executed2, _ = execute_render_plan(plan, skip_existing=True, runner=fake_runner)
            self.assertEqual(len(calls), 2)
            self.assertEqual([j.status for j in executed2.jobs], ["cached", "rendered", "rendered"])

            with self.assertRaises(ValueError):
                execute_render_plan(plan, only_scenes={99}, runner=fake_runner)

    def test_pipeline_end_to_end_mocked(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return _completed(cmd, stdout="12.0\n")
            if "-af" in cmd:
                return _completed(
                    cmd,
                    stderr="[silencedetect @ 0x1] silence_start: 4.0\n"
                    "[silencedetect @ 0x1] silence_end: 6.0 | silence_duration: 2.0\n",
                )
            if "-vf" in cmd and "showinfo" in " ".join(cmd):
                return _completed(
                    cmd,
                    stderr="[Parsed_showinfo_1 @ 0x1] n: 0 pts: 5000 pts_time:5.000\n",
                )
            return _completed(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "work"
            artifacts = run_pipeline(
                "raw.mp4",
                work_dir,
                scene_source="detect",
                concat=True,
                runner=fake_runner,
            )
            self.assertEqual(artifacts["kept_segments"], 2)
            self.assertEqual(artifacts["scene_count"], 2)
            self.assertTrue(Path(artifacts["cut_plan"]).exists())
            self.assertTrue(Path(artifacts["storyboard"]["markdown"]).exists())
            self.assertTrue(Path(artifacts["storyboard"]["json"]).exists())
            self.assertTrue(Path(artifacts["render_plan"]).exists())
            self.assertTrue(Path(artifacts["concat_list"]).exists())
            self.assertIn("final_output", artifacts)
            self.assertGreater(len(calls), 5)


if __name__ == "__main__":
    unittest.main()
