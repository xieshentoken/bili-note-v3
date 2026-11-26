from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL_DIR / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def load_script(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_script(name: str, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / name), *map(str, arguments)],
        check=check,
        capture_output=True,
        text=True,
    )


def make_tone(seconds: float, sample_rate: int, amplitude: float = 0.2, freq: float = 220.0) -> list[float]:
    count = int(round(seconds * sample_rate))
    return [
        amplitude * math.sin(2.0 * math.pi * freq * (idx / float(sample_rate)))
        for idx in range(count)
    ]


def make_silence(seconds: float, sample_rate: int) -> list[float]:
    return [0.0] * int(round(seconds * sample_rate))


class SubtitleSelectionAndCleaningTests(unittest.TestCase):
    def test_select_subtitle_track_prefers_orig_even_without_source_language(self) -> None:
        module = load_script("acquire_public")
        selected = module.select_subtitle_track(
            {
                "language": None,
                "human_subtitle_languages": [],
                "automatic_caption_languages": ["en", "en-orig", "zh-Hans", "zh-Hant", "ja"],
            }
        )
        self.assertEqual(selected, {"kind": "automatic", "language": "en-orig"})

    def test_select_subtitle_track_rejects_translated_or_unverified_auto_captions(self) -> None:
        module = load_script("acquire_public")
        # Source language is known, but only other-language auto captions exist.
        self.assertIsNone(
            module.select_subtitle_track(
                {
                    "language": "en",
                    "human_subtitle_languages": [],
                    "automatic_caption_languages": ["zh-Hans", "ja"],
                }
            )
        )
        # Source language is unknown and no -orig or format verification exists.
        self.assertIsNone(
            module.select_subtitle_track(
                {
                    "language": None,
                    "human_subtitle_languages": [],
                    "automatic_caption_languages": ["zh-Hans", "en", "ja"],
                }
            )
        )

    def test_sanitized_metadata_filters_tlang_translated_captions_without_leaking_urls(self) -> None:
        module = load_script("acquire_public")
        sanitized = module.sanitized_metadata(
            {
                "id": "abcdefghijk",
                "title": "Lecture",
                "language": None,
                "subtitles": {},
                "automatic_captions": {
                    "en-orig": [
                        {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?v=x&lang=en"}
                    ],
                    "en": [
                        {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?v=x&lang=en"}
                    ],
                    "zh-Hans": [
                        {
                            "ext": "json3",
                            "url": "https://www.youtube.com/api/timedtext?v=x&lang=en&tlang=zh-Hans",
                        }
                    ],
                    "ja": [
                        {
                            "ext": "json3",
                            "url": "https://www.youtube.com/api/timedtext?v=x&lang=en&tlang=ja",
                        }
                    ],
                    "live_chat": [{"ext": "json", "url": "https://example.invalid/chat"}],
                },
            }
        )
        self.assertEqual(sanitized["automatic_caption_languages"], ["en", "en-orig"])
        self.assertEqual(sanitized["translated_automatic_caption_languages"], ["ja", "zh-Hans"])
        self.assertNotIn("live_chat", sanitized["subtitle_languages"])
        self.assertNotIn("https://", json.dumps(sanitized))
        self.assertEqual(
            module.select_subtitle_track(sanitized),
            {"kind": "automatic", "language": "en-orig"},
        )

        # Non-translated Bilibili AI subtitle without -orig is preserved when verified.
        bili_meta = module.sanitized_metadata(
            {
                "id": "BV0000000000",
                "language": None,
                "automatic_captions": {
                    "ai-zh": [{"ext": "srt", "url": "https://aisubtitle.hdslb.com/bfs/ai.json"}]
                },
            }
        )
        self.assertEqual(
            module.select_subtitle_track(bili_meta),
            {"kind": "automatic", "language": "ai-zh"},
        )

    def test_youtube_acquire_subtitles_requests_json3_format(self) -> None:
        module = load_script("acquire_public")
        self.assertEqual(module.subtitle_download_format("youtube"), "json3/vtt/srt/best")
        self.assertEqual(module.subtitle_download_format("bilibili"), "srt/vtt/best")

        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / "yt"
            run_script("init_job.py", "https://www.youtube.com/watch?v=abcdefghijk", "--out", str(job))
            (job / "metadata" / "source_metadata.json").write_text(
                json.dumps(
                    {
                        "id": "abcdefghijk",
                        "language": None,
                        "human_subtitle_languages": [],
                        "automatic_caption_languages": ["en-orig", "zh-Hans"],
                    }
                ),
                encoding="utf-8",
            )
            captured: list[list[str]] = []

            def fake_run(command: list[str]):
                captured.append(command)
                out_dir = job / "transcript" / "source"
                (out_dir / "abcdefghijk.en-orig.json3").write_text(
                    json.dumps({"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "hi"}]}]}),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(module, "yt_dlp", return_value="/usr/local/bin/yt-dlp"), patch.object(
                module, "run", side_effect=fake_run
            ):
                result = module.acquire_subtitles(job, "https://www.youtube.com/watch?v=abcdefghijk")

            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(result["language"], "en-orig")
            self.assertEqual(result["format"], "json3/vtt/srt/best")
            self.assertIn("--sub-format", captured[0])
            idx = captured[0].index("--sub-format")
            self.assertEqual(captured[0][idx + 1], "json3/vtt/srt/best")

    def test_vtt_parsing_strips_tags_handles_space_lines_and_deduplicates_rollup(self) -> None:
        common = load_script("common")
        vtt = (
            "WEBVTT\n"
            "Kind: captions\n"
            "Language: en\n\n"
            "STYLE\n"
            "::cue { color: white; }\n\n"
            "NOTE sample comment\n\n"
            "00:00:00.160 --> 00:00:02.230 align:start position:0%\n"
            " \n"
            "so<00:00:00.480><c> today</c><00:00:00.800><c> we</c><00:00:01.040><c> talk</c>\n\n"
            "00:00:02.230 --> 00:00:02.240 align:start position:0%\n"
            "so today we talk\n"
            " \n\n"
            "00:00:02.240 --> 00:00:04.710 align:start position:0%\n"
            "so today we talk\n"
            "about<00:00:02.560><c> std::vector&lt;int&gt; &amp; transformers</c>\n\n"
            "00:15.000 --> 00:17.500\n"
            "so today we talk\n"
        )
        cues = common.parse_srt(vtt)
        self.assertEqual(
            [(c.start, c.end, c.text) for c in cues],
            [
                (0.16, 2.23, "so today we talk"),
                (2.24, 4.71, "about std::vector<int> & transformers"),
                (15.0, 17.5, "so today we talk"),
            ],
        )

    def test_json3_parsing_and_normalize_transcript_end_to_end(self) -> None:
        common = load_script("common")
        json3_payload = {
            "events": [
                {
                    "tStartMs": 160,
                    "dDurationMs": 5000,
                    "segs": [
                        {"utf8": "so"},
                        {"utf8": " today", "tOffsetMs": 320},
                        {"utf8": " we talk about best", "tOffsetMs": 640},
                    ],
                },
                {
                    "tStartMs": 2230,
                    "dDurationMs": 10,
                    "aAppend": 1,
                    "segs": [{"utf8": "\n"}],
                },
                {
                    "tStartMs": 2240,
                    "dDurationMs": 4500,
                    "segs": [
                        {"utf8": "and"},
                        {"utf8": " 核聚变 &amp; tokamak", "tOffsetMs": 300},
                    ],
                },
            ]
        }
        cues = common.parse_json3(json.dumps(json3_payload))
        self.assertEqual(len(cues), 2)
        # First cue's 5s display duration is clamped to next cue's start (2.24s).
        self.assertEqual((cues[0].start, cues[0].end), (0.16, 2.24))
        self.assertEqual(cues[0].text, "so today we talk about best")
        self.assertEqual((cues[1].start, cues[1].end), (2.24, 6.74))
        self.assertEqual(cues[1].text, "and 核聚变 & tokamak")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = root / "yt-job"
            run_script("init_job.py", "https://www.youtube.com/watch?v=abcdefghijk", "--out", str(job), "--evidence-mode", "audio-only")
            run_script("set_access_state.py", str(job), "--status", "public")
            run_script(
                "manage_glossary.py",
                "add",
                str(job),
                "--canonical",
                "BEST",
                "--context",
                "核聚变",
                "--alias",
                "best",
            )
            run_script("manage_glossary.py", "confirm", str(job), "--by", "user")

            raw_json3 = root / "abcdefghijk.en-orig.json3"
            raw_json3.write_text(json.dumps(json3_payload), encoding="utf-8")
            run_script("normalize_transcript.py", str(job), "--input", str(raw_json3), "--kind", "subtitle")

            self.assertTrue((job / "transcript" / "subtitle_raw.json3").exists())
            normalized_srt = (job / "transcript" / "subtitle_normalized.srt").read_text(encoding="utf-8")
            self.assertIn("so today we talk about BEST", normalized_srt)
            self.assertIn("and 核聚变 & tokamak", normalized_srt)

            run_script("build_evidence_timeline.py", str(job))
            coverage = json.loads((job / "evidence" / "coverage.json").read_text(encoding="utf-8"))
            self.assertEqual(coverage["transcript_cues"], 2)
            self.assertEqual(coverage["transcript_coverage_ratio"], 1.0)


class AsrVadForcedAlignAndSilenceTests(unittest.TestCase):
    def test_vad_plans_silence_skips_and_splits_at_pause(self) -> None:
        qwen = load_script("qwen3_asr_backend")
        sr = 1000  # lightweight sample rate for pure-Python unit test
        # 4s intro silence + 10s speech + 3s mid silence + 8s speech + 3s outro silence = 28s
        wav = (
            make_silence(4.0, sr)
            + make_tone(10.0, sr, 0.25)
            + make_silence(3.0, sr)
            + make_tone(8.0, sr, 0.25)
            + make_silence(3.0, sr)
        )
        plan = qwen.plan_audio_chunks(
            wav,
            sr,
            max_chunk_seconds=30.0,
            min_silence_seconds=1.5,
        )
        self.assertEqual([item["kind"] for item in plan], ["silence", "speech", "silence", "speech", "silence"])
        self.assertEqual(plan[0]["start_sample"], 0)
        self.assertEqual(plan[-1]["end_sample"], len(wav))
        for left, right in zip(plan, plan[1:]):
            self.assertEqual(left["end_sample"], right["start_sample"])

        # Long speech (24s) with a 0.5s pause at 11.0s..11.5s, max_chunk_seconds=15.0:
        # must cut inside the 11.0..11.5s pause with cut_right_at_silence=True.
        long_speech = make_tone(11.0, sr, 0.25) + make_silence(0.5, sr) + make_tone(12.5, sr, 0.25)
        split_plan = qwen.plan_audio_chunks(
            long_speech,
            sr,
            max_chunk_seconds=15.0,
            min_silence_seconds=2.0,
        )
        self.assertEqual([item["kind"] for item in split_plan], ["speech", "speech"])
        self.assertTrue(split_plan[0]["cut_right_at_silence"])
        self.assertTrue(split_plan[1]["cut_left_at_silence"])
        self.assertGreaterEqual(split_plan[0]["end"], 10.9)
        self.assertLessEqual(split_plan[0]["end"], 11.6)

    def test_forced_aligner_tokens_group_into_punctuated_sentence_cues(self) -> None:
        qwen = load_script("qwen3_asr_backend")
        text = "今天我们来学习注意力机制。它由 Query、Key 和 Value 组成！"
        raw_tokens = list("今天我们来学习注意力机制它由") + ["Query", "Key", "和", "Value", "组", "成"]
        stamps = [
            {"text": tok, "start_time": round(idx * 0.2, 3), "end_time": round(idx * 0.2 + 0.18, 3)}
            for idx, tok in enumerate(raw_tokens)
        ]
        segments = qwen.align_tokens_to_segments(
            text,
            stamps,
            language="Chinese",
            chunk_index=1,
            input_start=10.0,
            core_start=10.0,
            core_end=20.0,
        )
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]["text"], "今天我们来学习注意力机制。")
        self.assertEqual(segments[0]["start"], 10.0)
        self.assertEqual(segments[0]["end"], 12.38)
        self.assertEqual(segments[0]["timestamp_source"], "forced_aligner")
        self.assertEqual(len(segments[0]["words"]), 12)
        self.assertEqual(segments[1]["text"], "它由 Query、Key 和 Value 组成！")
        self.assertEqual(segments[1]["start"], 12.4)

    def test_forced_aligner_respects_abbreviations_decimals_and_overlap_trimming(self) -> None:
        qwen = load_script("qwen3_asr_backend")
        text = "overlap word. Dr. Smith measured 3.14 meters. Next sentence starts here."
        stamps = [
            {"text": "overlap", "start_time": 0.1, "end_time": 0.5},
            {"text": "word", "start_time": 0.5, "end_time": 0.9},
            {"text": "Dr", "start_time": 1.6, "end_time": 1.9},
            {"text": "Smith", "start_time": 1.9, "end_time": 2.3},
            {"text": "measured", "start_time": 2.3, "end_time": 2.8},
            {"text": "3", "start_time": 2.8, "end_time": 3.0},
            {"text": "14", "start_time": 3.0, "end_time": 3.3},
            {"text": "meters", "start_time": 3.3, "end_time": 3.8},
            {"text": "Next", "start_time": 4.0, "end_time": 4.3},
            {"text": "sentence", "start_time": 4.3, "end_time": 4.7},
            {"text": "starts", "start_time": 4.7, "end_time": 5.0},
            {"text": "here", "start_time": 5.0, "end_time": 5.4},
        ]
        # input_start=8.5, core_start=10.0 -> "overlap" (8.8) and "word" (9.2) trimmed out cleanly.
        segments = qwen.align_tokens_to_segments(
            text,
            stamps,
            language="English",
            chunk_index=2,
            input_start=8.5,
            core_start=10.0,
            core_end=15.0,
            trim_left=True,
        )
        self.assertEqual(
            [seg["text"] for seg in segments],
            [
                "Dr. Smith measured 3.14 meters.",
                "Next sentence starts here.",
            ],
        )

    def test_transcribe_chunks_distinguishes_silence_no_speech_and_failure(self) -> None:
        qwen = load_script("qwen3_asr_backend")
        run_asr = load_script("run_asr")
        sr = 1000
        # [0..3s]: pure silence -> vad silence
        # [3..7s]: BGM/tone where model detects no speech -> no_speech
        # [7..10s]: pure silence -> vad silence
        # [10..15s]: speech with forced alignment -> complete (2 cues)
        wav = (
            make_silence(3.0, sr)
            + make_tone(4.0, sr, 0.2)
            + make_silence(3.0, sr)
            + make_tone(5.0, sr, 0.25)
        )

        class FakeSoundFile:
            def read(self, path, dtype="float32", always_2d=False):
                return wav, sr

            def write(self, path, chunk, rate):
                Path(path).write_bytes(b"wav")

        class FakeStamp:
            def __init__(self, text, start_time, end_time):
                self.text = text
                self.start_time = start_time
                self.end_time = end_time

        class FakeResult:
            def __init__(self, language, text, time_stamps=None):
                self.language = language
                self.text = text
                self.time_stamps = time_stamps

        class FakeModel:
            def __init__(self):
                self.calls = 0

            def transcribe(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    # Background music chunk: clean empty ASR result.
                    return [FakeResult("", "", None)]
                return [
                    FakeResult(
                        "English",
                        "Hello world. Welcome back!",
                        [
                            FakeStamp("Hello", 0.3, 0.7),
                            FakeStamp("world", 0.7, 1.1),
                            FakeStamp("Welcome", 2.0, 2.6),
                            FakeStamp("back", 2.6, 3.1),
                        ],
                    )
                ]

        segments, chunk_results = qwen.transcribe_chunks(
            FakeModel(),
            Path("fake.wav"),
            None,
            "context",
            chunk_seconds=30.0,
            overlap_seconds=1.5,
            soundfile=FakeSoundFile(),
            torch=None,
            return_time_stamps=True,
            min_silence_seconds=1.5,
        )
        self.assertEqual([seg["text"] for seg in segments], ["Hello world.", "Welcome back!"])
        self.assertEqual(
            [row["status"] for row in chunk_results],
            ["silence", "no_speech", "silence", "complete"],
        )

        cues = run_asr.segments_to_cues({"segments": segments})
        coverage = run_asr.build_coverage_report(cues, len(wav) / float(sr), chunk_results)
        self.assertEqual(coverage["failed_chunk_count"], 0)
        self.assertEqual(coverage["silence_chunk_count"], 3)
        self.assertEqual(coverage["gap_ranges"], [])
        self.assertEqual(coverage["coverage_ratio"], 1.0)
        self.assertGreater(coverage["silence_seconds"], 8.0)

        # Verify audit_job accepts verified silence/no_speech and rejects genuine failures.
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / "job"
            run_script("init_job.py", "https://www.bilibili.com/video/BV0000000000/", "--out", str(job), "--evidence-mode", "audio-only")
            run_script("set_access_state.py", str(job), "--status", "public")
            run_script("manage_glossary.py", "confirm", str(job), "--by", "user", "--allow-empty")
            srt = Path(directory) / "asr.srt"
            srt.write_text(load_script("common").render_srt(cues), encoding="utf-8")
            run_script("normalize_transcript.py", str(job), "--input", str(srt), "--kind", "asr")
            (job / "transcript" / "asr_coverage.json").write_text(json.dumps(coverage), encoding="utf-8")

            ok = run_script("audit_job.py", str(job), "--stage", "ready-for-cloud")
            self.assertIn("PASS asr_coverage_audited", ok.stdout)

            # Now simulate an actual chunk crash -> audit must FAIL.
            last_chunk = chunk_results[-1]
            failed_chunks = list(chunk_results[:-1]) + [
                {
                    "chunk_index": last_chunk["chunk_index"],
                    "start": last_chunk["start"],
                    "end": last_chunk["end"],
                    "status": "failed",
                    "error": "OOM",
                }
            ]
            bad_cov = run_asr.build_coverage_report([], 15.0, failed_chunks)
            self.assertEqual(bad_cov["failed_chunk_count"], 1)
            self.assertEqual(
                bad_cov["gap_ranges"],
                [{"start": last_chunk["start"], "end": last_chunk["end"]}],
            )
            (job / "transcript" / "asr_coverage.json").write_text(json.dumps(bad_cov), encoding="utf-8")
            fail = run_script("audit_job.py", str(job), "--stage", "ready-for-cloud", check=False)
            self.assertNotEqual(fail.returncode, 0)
            self.assertIn("FAIL asr_coverage_audited", fail.stdout)

    def test_vad_continuous_speech_fallback_uses_low_energy_trough_and_overlap(self) -> None:
        qwen = load_script("qwen3_asr_backend")
        sr = 1000
        # 25s continuous loud tone with a brief dip (still above threshold) around 13s.
        wav = make_tone(12.5, sr, 0.25) + make_tone(0.5, sr, 0.08) + make_tone(12.0, sr, 0.25)
        plan = qwen.plan_audio_chunks(wav, sr, max_chunk_seconds=15.0, min_silence_seconds=1.5)
        self.assertEqual([item["kind"] for item in plan], ["speech", "speech"])
        self.assertFalse(plan[0]["cut_right_at_silence"])
        self.assertFalse(plan[1]["cut_left_at_silence"])
        self.assertGreaterEqual(plan[0]["end"], 12.4)
        self.assertLessEqual(plan[0]["end"], 13.1)

    def test_transcribe_one_falls_back_when_forced_aligner_errors(self) -> None:
        qwen = load_script("qwen3_asr_backend")

        class Result:
            language = "Japanese"
            text = "テスト"

        class FallbackModel:
            def __init__(self):
                self.calls = []

            def transcribe(self, **kwargs):
                self.calls.append(kwargs)
                if kwargs.get("return_time_stamps"):
                    raise ImportError("nagisa is required for Japanese forced alignment")
                return [Result()]

        model = FallbackModel()
        out = qwen.transcribe_one(model, Path("a.wav"), None, "ctx", return_time_stamps=True)
        self.assertEqual(out["text"], "テスト")
        self.assertEqual(out["alignment_status"], "fallback")
        self.assertEqual(len(model.calls), 2)


if __name__ == "__main__":
    unittest.main()
