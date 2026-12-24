"""Tests for silencedetect parsing, cut-plan generation, and cut execution."""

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

import cut_dead_air  # noqa: E402
from cut_dead_air import (  # noqa: E402
    SilenceInterval,
    build_cut_media_command,
    build_silencedetect_command,
    build_trim_filter_complex,
    generate_cut_plan,
    parse_silencedetect_output,
)


def _completed(args: list[str], *, stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class TestSilenceParsing(unittest.TestCase):
    def test_parses_standard_ffmpeg_output(self) -> None:
        stderr = "\n".join(
            [
                "[silencedetect @ 0x55a1] silence_start: 1.25",
                "[silencedetect @ 0x55a1] silence_end: 3.5 | silence_duration: 2.25",
                "[silencedetect @ 0x55a1] silence_start: 7.001",
                "[silencedetect @ 0x55a1] silence_end: 8.501 | silence_duration: 1.5",
            ]
        )
        silences = parse_silencedetect_output(stderr, total_duration=10.0)
        self.assertEqual(
            silences,
            [
                SilenceInterval(start=1.25, end=3.5, duration=2.25),
                SilenceInterval(start=7.001, end=8.501, duration=1.5),
            ],
        )

    def test_clamps_negative_start_and_closes_trailing_silence(self) -> None:
        stderr = "\n".join(
            [
                "[silencedetect @ 0x1] silence_start: -0.023",
                "[silencedetect @ 0x1] silence_end: 1.2 | silence_duration: 1.223",
                "[silencedetect @ 0x1] silence_start: 8.5",
            ]
        )
        silences = parse_silencedetect_output(stderr, total_duration=10.0)
        self.assertEqual(
            silences,
            [
                SilenceInterval(start=0.0, end=1.2, duration=1.2),
                SilenceInterval(start=8.5, end=10.0, duration=1.5),
            ],
        )

    def test_handles_scientific_notation_and_missing_duration(self) -> None:
        stderr = "\n".join(
            [
                "[silencedetect @ 0x1] silence_start: 1.0e-02",
                "[silencedetect @ 0x1] silence_end: 2.01e+00",
            ]
        )
        silences = parse_silencedetect_output(stderr)
        self.assertEqual(silences, [SilenceInterval(start=0.01, end=2.01, duration=2.0)])

    def test_ignores_trailing_unclosed_silence_without_total_duration(self) -> None:
        stderr = "[silencedetect @ 0x1] silence_start: 5.0\n"
        self.assertEqual(parse_silencedetect_output(stderr), [])

    def test_rejects_negative_total_duration(self) -> None:
        with self.assertRaises(ValueError):
            parse_silencedetect_output("", total_duration=-1.0)


class TestCutPlanGeneration(unittest.TestCase):
    def test_applies_asymmetric_safe_padding(self) -> None:
        silences = [SilenceInterval(start=4.0, end=7.0, duration=3.0)]
        plan = generate_cut_plan(
            silences,
            total_duration=10.0,
            input_path="raw.mp4",
            pad_start=0.1,
            pad_end=0.25,
        )
        self.assertEqual(len(plan.keep_segments), 2)
        self.assertEqual((plan.keep_segments[0].start, plan.keep_segments[0].end), (0.0, 4.25))
        self.assertEqual((plan.keep_segments[1].start, plan.keep_segments[1].end), (6.9, 10.0))
        self.assertAlmostEqual(plan.kept_duration, 7.35, places=3)
        self.assertAlmostEqual(plan.removed_duration, 2.65, places=3)
        self.assertAlmostEqual(plan.removed_percent, 26.5, places=2)

    def test_padding_collapses_short_silence_and_merges_segments(self) -> None:
        silences = [SilenceInterval(start=2.0, end=2.25, duration=0.25)]
        plan = generate_cut_plan(silences, total_duration=5.0, pad_start=0.15, pad_end=0.15)
        self.assertEqual(len(plan.keep_segments), 1)
        self.assertEqual((plan.keep_segments[0].start, plan.keep_segments[0].end), (0.0, 5.0))

    def test_merge_gap_joins_nearly_touching_segments(self) -> None:
        silences = [SilenceInterval(start=2.0, end=2.5, duration=0.5)]
        plan = generate_cut_plan(
            silences,
            total_duration=5.0,
            pad_start=0.1,
            pad_end=0.1,
            merge_gap=0.35,
        )
        self.assertEqual(len(plan.keep_segments), 1)
        self.assertEqual(plan.keep_segments[0].duration, 5.0)

    def test_filters_short_keep_segments(self) -> None:
        silences = [
            SilenceInterval(start=0.0, end=3.0, duration=3.0),
            SilenceInterval(start=3.05, end=6.0, duration=2.95),
        ]
        plan = generate_cut_plan(
            silences,
            total_duration=10.0,
            pad_start=0.0,
            pad_end=0.0,
            min_keep_duration=0.2,
        )
        self.assertEqual(len(plan.keep_segments), 1)
        self.assertEqual(plan.keep_segments[0].index, 1)
        self.assertEqual((plan.keep_segments[0].start, plan.keep_segments[0].end), (6.0, 10.0))

    def test_no_silences_keeps_entire_file(self) -> None:
        plan = generate_cut_plan([], total_duration=8.5)
        self.assertEqual(len(plan.keep_segments), 1)
        self.assertEqual(plan.keep_segments[0].duration, 8.5)
        self.assertEqual(plan.removed_duration, 0.0)

    def test_all_silence_keeps_zero_segments(self) -> None:
        plan = generate_cut_plan([SilenceInterval(0.0, 5.0, 5.0)], total_duration=5.0)
        self.assertEqual(plan.keep_segments, [])
        self.assertEqual(plan.removed_percent, 100.0)


class TestCutCommandsAndExecution(unittest.TestCase):
    def test_build_silencedetect_command(self) -> None:
        cmd = build_silencedetect_command("clip.mp4", noise_db=-32, min_silence_duration=0.5)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("silencedetect=noise=-32dB:d=0.5", cmd)
        self.assertEqual(cmd[-3:], ["-f", "null", "-"])

    def test_build_trim_filter_complex_video_and_audio(self) -> None:
        plan = generate_cut_plan([SilenceInterval(2.0, 4.0, 2.0)], total_duration=6.0, pad_start=0.0, pad_end=0.0)
        fc_video = build_trim_filter_complex(plan.keep_segments, has_video=True)
        self.assertIn("trim=start=0.000:end=2.000", fc_video)
        self.assertIn("atrim=start=4.000:end=6.000", fc_video)
        self.assertIn("concat=n=2:v=1:a=1[outv][outa]", fc_video)

        fc_audio = build_trim_filter_complex(plan.keep_segments, has_video=False)
        self.assertNotIn("[0:v]", fc_audio)
        self.assertIn("concat=n=2:v=0:a=1[outa]", fc_audio)

    def test_build_cut_media_command_audio_only(self) -> None:
        plan = generate_cut_plan([SilenceInterval(2.0, 4.0, 2.0)], total_duration=6.0, pad_start=0.0, pad_end=0.0)
        cmd = build_cut_media_command("in.wav", "out.wav", plan, has_video=False, audio_codec="pcm_s16le")
        self.assertNotIn("-c:v", cmd)
        self.assertIn("-c:a", cmd)
        self.assertIn("pcm_s16le", cmd)
        self.assertEqual(cmd[-1], "out.wav")

    def test_cut_dead_air_mocked_runner_writes_plan_and_runs_render(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return _completed(cmd, stdout="10.0\n")
            if "-af" in cmd:
                return _completed(
                    cmd,
                    stderr="[silencedetect @ 0x1] silence_start: 3.0\n"
                    "[silencedetect @ 0x1] silence_end: 6.0 | silence_duration: 3.0\n",
                )
            return _completed(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "cut_plan.json"
            out_path = Path(tmp) / "cleaned.mp4"
            plan, render_cmd = cut_dead_air.cut_dead_air(
                "raw.mp4",
                out_path,
                plan_path=plan_path,
                noise_db=-35,
                min_silence_duration=0.6,
                pad_start=0.1,
                pad_end=0.1,
                runner=fake_runner,
            )
            self.assertTrue(plan_path.exists())
            saved = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema_version"], "1.0")
            self.assertEqual(saved["summary"]["segment_count"], 2)
            self.assertEqual(len(calls), 3)
            self.assertIsNotNone(render_cmd)
            self.assertEqual(len(plan.keep_segments), 2)

    def test_cut_dead_air_dry_run_skips_render_command(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            return _completed(
                cmd,
                stderr="[silencedetect @ 0x1] silence_start: 2.0\n"
                "[silencedetect @ 0x1] silence_end: 5.0 | silence_duration: 3.0\n",
            )

        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            plan, render_cmd = cut_dead_air.cut_dead_air(
                "raw.mp4",
                Path(tmp) / "cleaned.mp4",
                plan_path=plan_path,
                total_duration=8.0,
                dry_run=True,
                runner=fake_runner,
            )
            self.assertEqual(len(calls), 1)
            self.assertIsNotNone(render_cmd)
            self.assertTrue(plan_path.exists())
            self.assertEqual(len(plan.keep_segments), 2)


if __name__ == "__main__":
    unittest.main()
