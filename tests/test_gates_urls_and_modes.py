from __future__ import annotations

import importlib.util
import json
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


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class GateTiersAndTermResolutionTests(unittest.TestCase):
    def make_public_job(self, root: Path, mode: str = "full") -> Path:
        job = root / "job"
        args = ["https://www.bilibili.com/video/BV0000000000/", "--out", str(job), "--topic", "核聚变"]
        if mode != "full":
            args.extend(["--evidence-mode", mode])
        run_script("init_job.py", *args)
        run_script("set_access_state.py", str(job), "--status", "public")
        return job

    def test_manage_glossary_resolve_clears_ambiguities_without_invalidating_glossary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = self.make_public_job(root, mode="audio-only")
            run_script(
                "manage_glossary.py",
                "add",
                str(job),
                "--canonical",
                "BEST",
                "--full-name",
                "Burning plasma Experimental Superconducting Tokamak",
                "--context",
                "核聚变",
                "--alias",
                "best",
            )
            run_script("manage_glossary.py", "confirm", str(job), "--by", "user")
            glossary_before = read_json(job / "terms" / "glossary.json")

            srt = root / "input.srt"
            srt.write_text(
                "1\n00:00:00,000 --> 00:00:03,000\n核聚变项目叫 best\n\n"
                "2\n00:00:10,000 --> 00:00:13,000\nthis is the best option\n\n"
                "3\n00:00:20,000 --> 00:00:23,000\nwe also mention best again\n",
                encoding="utf-8",
            )
            run_script("normalize_transcript.py", str(job), "--input", str(srt), "--kind", "asr")

            # Keep T0002 ("this is the best option"), apply T0003 ("we also mention best again").
            r1 = run_script(
                "manage_glossary.py",
                "resolve",
                str(job),
                "--id",
                "T0002",
                "--decision",
                "keep",
                "--by",
                "user",
                "--note",
                "ordinary English adjective",
            )
            self.assertIn("remaining_unresolved=1", r1.stdout)

            r2 = run_script(
                "manage_glossary.py",
                "resolve",
                str(job),
                "--id",
                "T0003",
                "--decision",
                "apply",
                "--by",
                "user",
            )
            self.assertIn("remaining_unresolved=0", r2.stdout)

            # Glossary confirmation hash was NOT invalidated.
            glossary_after = read_json(job / "terms" / "glossary.json")
            self.assertEqual(glossary_before["confirmed_hash"], glossary_after["confirmed_hash"])
            self.assertTrue(glossary_after["confirmed"])

            # Normalized transcript updated T0003 -> BEST and preserved T0002 -> best; raw unchanged.
            normalized = (job / "transcript" / "asr_normalized.srt").read_text(encoding="utf-8")
            self.assertIn("核聚变项目叫 BEST", normalized)
            self.assertIn("this is the best option", normalized)
            self.assertIn("we also mention BEST again", normalized)
            raw = (job / "transcript" / "asr_raw.srt").read_text(encoding="utf-8")
            self.assertIn("we also mention best again", raw)

            ambiguities = (job / "review" / "term_ambiguities.md").read_text(encoding="utf-8")
            self.assertIn("No unresolved terminology candidates.", ambiguities)
            self.assertIn("## Resolved decisions", ambiguities)

            # Re-running normalize_transcript preserves saved resolutions.
            run_script("normalize_transcript.py", str(job), "--input", str(srt), "--kind", "asr")
            run_script("build_evidence_timeline.py", str(job))
            coverage = read_json(job / "evidence" / "coverage.json")
            self.assertEqual(coverage["unresolved_term_candidates"], 0)

    def test_gate_tiers_allow_disclosed_limitations_but_enforce_required_gates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = self.make_public_job(root, mode="full")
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
            srt = root / "sub.srt"
            srt.write_text(
                "1\n00:00:00,000 --> 00:00:05,000\nthis is the best option\n",
                encoding="utf-8",
            )
            run_script("normalize_transcript.py", str(job), "--input", str(srt), "--kind", "subtitle")

            for fid in ("F0001", "F0002"):
                (job / "frames" / "selected" / f"{fid}.jpg").write_bytes(b"jpg")
            (job / "frames" / "frame_manifest.json").write_text(
                json.dumps(
                    {
                        "frames": [
                            {"frame_id": "F0001", "timestamp": 1.0, "selected_path": "frames/selected/F0001.jpg"},
                            {"frame_id": "F0002", "timestamp": 4.0, "selected_path": "frames/selected/F0002.jpg"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (job / "visual" / "visual_results.jsonl").write_text(
                json.dumps(
                    {
                        "frame_id": "F0001",
                        "timestamp": 1.0,
                        "analysis_status": "analyzed",
                        "summary": "标题页",
                        "visual_verification": {"verified": True, "method": "human", "reviewer": "tester"},
                        "illustrations": [],
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "frame_id": "F0002",
                        "timestamp": 4.0,
                        "analysis_status": "failed",
                        "error": "vision timeout",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (job / "illustrations" / "manifest.json").write_text(
                json.dumps({"candidate_count": 0, "created_count": 0, "failed_count": 0, "items": []}),
                encoding="utf-8",
            )
            run_script("build_evidence_timeline.py", str(job))

            # Pre-final without --allow-disclosed fails.
            strict_pre = run_script("audit_job.py", str(job), "--stage", "ready-for-note", check=False)
            self.assertNotEqual(strict_pre.returncode, 0)
            self.assertIn("FAIL visual_coverage_complete", strict_pre.stdout)
            self.assertIn("FAIL terminology_resolved", strict_pre.stdout)

            # Pre-final with --allow-disclosed passes as warnings.
            warn_pre = run_script(
                "audit_job.py", str(job), "--stage", "ready-for-note", "--allow-disclosed"
            )
            self.assertIn("ready-for-note: PASS", warn_pre.stdout)
            self.assertIn("WARN visual_coverage_complete", warn_pre.stdout)
            self.assertIn("WARN terminology_resolved", warn_pre.stdout)

            # Final note that omits limitation disclosure must FAIL.
            (job / "note" / "note.md").write_text(
                "# 笔记\n\n无适合裁剪的插图。\n\n## 来源、覆盖与局限\n\n整理完毕。\n",
                encoding="utf-8",
            )
            undisclosed_final = run_script("audit_job.py", str(job), "--stage", "final", check=False)
            self.assertNotEqual(undisclosed_final.returncode, 0)

            # Final note that explicitly discloses F0002 and T0001 passes with WARN (disclosed).
            (job / "note" / "note.md").write_text(
                "# 笔记\n\n无适合裁剪的插图。\n\n## 来源、覆盖与局限\n\n"
                "- 视觉覆盖：1/2（F0002 分析超时未覆盖）。\n"
                "- 术语歧义：1 处未解决（T0001）。\n",
                encoding="utf-8",
            )
            disclosed_final = run_script("audit_job.py", str(job), "--stage", "final")
            self.assertIn("final: PASS", disclosed_final.stdout)
            self.assertIn("WARN (disclosed) visual_coverage_complete", disclosed_final.stdout)
            self.assertIn("WARN (disclosed) terminology_resolved", disclosed_final.stdout)
            report = read_json(job / "metadata" / "audit_final.json")
            self.assertTrue(report["passed"])
            self.assertEqual(
                set(report["disclosed_limitations"]),
                {"visual_coverage_complete", "terminology_resolved"},
            )

            # --strict rejects even disclosed limitations.
            strict_final = run_script(
                "audit_job.py", str(job), "--stage", "final", "--strict", check=False
            )
            self.assertNotEqual(strict_final.returncode, 0)

            # Hard required gate (danmaku artifact) can NEVER be downgraded by disclosure.
            (job / "source" / "danmaku.xml").write_text("bad", encoding="utf-8")
            hard_fail = run_script(
                "audit_job.py", str(job), "--stage", "final", "--allow-disclosed", check=False
            )
            self.assertNotEqual(hard_fail.returncode, 0)
            self.assertIn("FAIL no_danmaku_artifacts", hard_fail.stdout)

    def test_post_asr_alias_edits_do_not_invalidate_asr_cache(self) -> None:
        run_asr = load_script("run_asr")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = self.make_public_job(root, mode="audio-only")
            run_script(
                "manage_glossary.py",
                "add",
                str(job),
                "--canonical",
                "BEST",
                "--full-name",
                "Burning plasma Experimental Superconducting Tokamak",
                "--context",
                "核聚变",
                "--alias",
                "best",
            )
            run_script("manage_glossary.py", "confirm", str(job), "--by", "user")

            media = job / "source" / "audio.m4a"
            media.write_bytes(b"fake-audio-media")
            asr_audio = job / "transcript" / "asr_audio.wav"

            qwen_calls = {"count": 0}

            def fake_extract(src: Path, dst: Path, force: bool) -> None:
                if not dst.exists() or force:
                    dst.write_bytes(b"RIFF-fake-wav-payload")

            def fake_run_qwen(python, skill_dir, audio, output, *args, **kwargs) -> None:
                qwen_calls["count"] += 1
                output.write_text(
                    json.dumps(
                        {
                            "backend": "qwen3-asr",
                            "forced_aligner_active": True,
                            "chunking": "vad_silence",
                            "chunk_results": [{"chunk_index": 1, "start": 0.0, "end": 5.0, "status": "complete"}],
                            "segments": [
                                {"start": 0.0, "end": 5.0, "text": "核聚变装置 beast 测试", "language": "Chinese"}
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

            with patch.object(run_asr, "extract_audio", side_effect=fake_extract), patch.object(
                run_asr, "probe_audio_duration", return_value=5.0
            ), patch.object(
                run_asr, "find_qwen_python", return_value=Path("/fake/python")
            ), patch.object(
                run_asr, "run_qwen", side_effect=fake_run_qwen
            ):
                with patch.object(sys, "argv", ["run_asr.py", str(job)]):
                    self.assertEqual(run_asr.main(), 0)
                self.assertEqual(qwen_calls["count"], 1)
                self.assertIn("beast", (job / "transcript" / "asr_normalized.srt").read_text(encoding="utf-8"))

                # Add a post-ASR alias ("beast") on the same canonical term and reconfirm.
                run_script(
                    "manage_glossary.py",
                    "add",
                    str(job),
                    "--canonical",
                    "BEST",
                    "--full-name",
                    "Burning plasma Experimental Superconducting Tokamak",
                    "--context",
                    "核聚变",
                    "--alias",
                    "best",
                    "--safe-alias",
                    "beast",
                )
                run_script("manage_glossary.py", "confirm", str(job), "--by", "user")

                # Re-running run_asr must hit the ASR cache (qwen_calls stays 1) and apply "beast" -> "BEST".
                with patch.object(sys, "argv", ["run_asr.py", str(job)]):
                    self.assertEqual(run_asr.main(), 0)
                self.assertEqual(qwen_calls["count"], 1)
                run_meta = read_json(job / "transcript" / "asr_run.json")
                self.assertTrue(run_meta["reused_backend_result"])
                self.assertIn("核聚变装置 BEST 测试", (job / "transcript" / "asr_normalized.srt").read_text(encoding="utf-8"))

                # Adding a brand-new canonical term changes prompt_sha256, but --reuse-asr still reuses cache.
                run_script(
                    "manage_glossary.py",
                    "add",
                    str(job),
                    "--canonical",
                    "ITER",
                    "--safe-alias",
                    "测试",
                )
                run_script("manage_glossary.py", "confirm", str(job), "--by", "user")
                with patch.object(sys, "argv", ["run_asr.py", str(job), "--reuse-asr"]):
                    self.assertEqual(run_asr.main(), 0)
                self.assertEqual(qwen_calls["count"], 1)
                self.assertIn("核聚变装置 BEST ITER", (job / "transcript" / "asr_normalized.srt").read_text(encoding="utf-8"))
                self.assertTrue(asr_audio.exists())


class UrlSupportQualityAndSubtitleOnlyTests(unittest.TestCase):
    def test_extended_bilibili_and_youtube_urls(self) -> None:
        common = load_script("common")
        self.assertEqual(
            common.validate_video_source("av170001"),
            ("bilibili", "av170001", "https://www.bilibili.com/video/av170001/"),
        )
        self.assertEqual(
            common.validate_video_source("https://www.bilibili.com/video/av170001/?p=2"),
            ("bilibili", "av170001", "https://www.bilibili.com/video/av170001/?p=2"),
        )
        self.assertEqual(
            common.validate_video_source("https://music.youtube.com/watch?v=dQw4w9WgXcQ"),
            ("youtube", "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        )
        self.assertTrue(common.is_bilibili_short_url("https://b23.tv/AbCdEf1"))
        self.assertFalse(common.is_bilibili_short_url("https://www.bilibili.com/video/BV1GJ411x7h7/"))

        with patch.object(
            common,
            "resolve_bilibili_short_url",
            return_value="https://www.bilibili.com/video/BV1GJ411x7h7/?p=3",
        ):
            self.assertEqual(
                common.resolve_video_source("https://b23.tv/AbCdEf1"),
                ("bilibili", "BV1GJ411x7h7", "https://www.bilibili.com/video/BV1GJ411x7h7/?p=3"),
            )

        # Multi-part _pN and av->BV matching.
        self.assertTrue(
            common.bilibili_source_id_matches(
                "BV1GJ411x7h7",
                "BV1GJ411x7h7_p3",
                source_url="https://www.bilibili.com/video/BV1GJ411x7h7/?p=3",
            )
        )
        self.assertFalse(
            common.bilibili_source_id_matches(
                "BV1GJ411x7h7",
                "BV1GJ411x7h7_p4",
                source_url="https://www.bilibili.com/video/BV1GJ411x7h7/?p=3",
            )
        )
        self.assertTrue(
            common.bilibili_source_id_matches(
                "av170001",
                "BV1xx411c7mD_p2",
                source_url="https://www.bilibili.com/video/av170001/?p=2",
                payload_aid=170001,
            )
        )
        self.assertFalse(
            common.bilibili_source_id_matches(
                "av170001",
                "BV1xx411c7mD",
                payload_aid=999999,
            )
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            av_job = root / "av-job"
            run_script("init_job.py", "https://www.bilibili.com/video/av170001/?p=2", "--out", str(av_job))
            cfg = read_json(av_job / "metadata" / "job.json")
            self.assertEqual(cfg["source"]["id"], "av170001")
            self.assertEqual(cfg["source"]["part"], 2)
            self.assertNotIn("bvid", cfg["source"])

    def test_video_quality_cap_and_probe_duration_error_handling(self) -> None:
        acquire = load_script("acquire_public")
        self.assertEqual(acquire.video_format_sort_args(), ["-S", "res:1080"])
        self.assertEqual(acquire.video_format_sort_args(720), ["-S", "res:720"])
        self.assertEqual(acquire.video_format_sort_args(0), [])

        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / "job"
            run_script("init_job.py", "https://www.youtube.com/watch?v=abcdefghijk", "--out", str(job))
            run_script("set_access_state.py", str(job), "--status", "public")
            captured: list[list[str]] = []

            def fake_run(command: list[str]):
                captured.append(command)
                (job / "source" / "video.mp4").write_bytes(b"mp4")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(acquire, "yt_dlp", return_value="/usr/bin/yt-dlp"), patch.object(
                acquire, "run", side_effect=fake_run
            ), patch.object(
                acquire, "record_source_coverage", return_value={"complete": True}
            ):
                acquire.acquire_media(job, "https://www.youtube.com/watch?v=abcdefghijk")
            self.assertIn("-S", captured[0])
            idx = captured[0].index("-S")
            self.assertEqual(captured[0][idx + 1], "res:1080")

        # Verify select_keyframes.probe_duration raises RuntimeError (never NameError) on ffprobe failure.
        keyframes = load_script("select_keyframes")
        with patch.object(keyframes, "command_path", return_value="/usr/bin/ffprobe"), patch.object(
            keyframes.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["ffprobe"], 1, "", "invalid file"),
        ):
            with self.assertRaisesRegex(RuntimeError, "ffprobe duration probe failed"):
                keyframes.probe_duration(Path("broken.mp4"))

    def test_subtitle_only_fast_mode_end_to_end(self) -> None:
        acquire = load_script("acquire_public")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = root / "sub-only"
            run_script(
                "init_job.py",
                "https://www.youtube.com/watch?v=abcdefghijk",
                "--out",
                str(job),
                "--evidence-mode",
                "subtitle-only",
            )
            run_script("set_access_state.py", str(job), "--status", "public")
            cfg = read_json(job / "metadata" / "job.json")
            self.assertEqual(cfg["policies"]["evidence_mode"], "subtitle_only")
            self.assertEqual(cfg["policies"]["media_download"], "skipped")

            # Reject media/audio download and visual commands.
            bad_media = run_script("acquire_public.py", str(job), "--mode", "media", check=False)
            self.assertNotEqual(bad_media.returncode, 0)
            self.assertIn("skip media download", bad_media.stderr)

            bad_kf = run_script(
                "select_keyframes.py", str(job), "--video", str(job / "source" / "video.mp4"), check=False
            )
            self.assertNotEqual(bad_kf.returncode, 0)
            self.assertIn("does not permit keyframe extraction", bad_kf.stderr)

            bad_crop = run_script("crop_illustrations.py", str(job), check=False)
            self.assertNotEqual(bad_crop.returncode, 0)
            self.assertIn("does not permit illustration cropping", bad_crop.stderr)

            # Mock acquire_public --mode all: downloads metadata + subtitles ONLY, zero media calls.
            with patch.object(
                acquire,
                "acquire_metadata",
                return_value={
                    "id": "abcdefghijk",
                    "title": "Fast Subtitle Video",
                    "channel": "Demo Channel",
                    "upload_date": "20261125",
                    "language": "en",
                    "human_subtitle_languages": ["en"],
                    "automatic_caption_languages": [],
                },
            ), patch.object(
                acquire,
                "acquire_subtitles",
                return_value={
                    "status": "downloaded",
                    "kind": "human",
                    "language": "en",
                    "files": ["transcript/source/abcdefghijk.en.json3"],
                },
            ), patch.object(
                acquire, "acquire_media", side_effect=AssertionError("must not download video")
            ), patch.object(
                acquire, "acquire_audio", side_effect=AssertionError("must not download audio")
            ):
                (job / "metadata" / "source_metadata.json").write_text(
                    json.dumps(
                        {
                            "id": "abcdefghijk",
                            "title": "Fast Subtitle Video",
                            "channel": "Demo Channel",
                            "upload_date": "20261125",
                            "language": "en",
                            "human_subtitle_languages": ["en"],
                            "automatic_caption_languages": [],
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.object(sys, "argv", ["acquire_public.py", str(job), "--mode", "all"]):
                    self.assertEqual(acquire.main(), 0)

            run_script("manage_glossary.py", "confirm", str(job), "--by", "user", "--allow-empty")
            json3_path = job / "transcript" / "source" / "abcdefghijk.en.json3"
            json3_path.parent.mkdir(parents=True, exist_ok=True)
            json3_path.write_text(
                json.dumps(
                    {
                        "events": [
                            {"tStartMs": 0, "dDurationMs": 2500, "segs": [{"utf8": "Welcome to the lecture."}]},
                            {"tStartMs": 2500, "dDurationMs": 3000, "segs": [{"utf8": "Key takeaway here."}]},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            run_script("normalize_transcript.py", str(job), "--input", str(json3_path), "--kind", "subtitle")
            run_script("build_evidence_timeline.py", str(job))

            ready = run_script("audit_job.py", str(job), "--stage", "ready-for-note")
            self.assertIn("ready-for-note: PASS", ready.stdout)

            (job / "note" / "note.md").write_text(
                "# Fast Subtitle Video\n\n> 字幕快速整理，未下载媒体且未核验画面内容。\n\n"
                "## 来源、覆盖与局限\n\n字幕完整覆盖，未下载媒体。\n",
                encoding="utf-8",
            )
            final = run_script("audit_job.py", str(job), "--stage", "final")
            self.assertIn("final: PASS", final.stdout)

            vault = root / "vault"
            (vault / ".obsidian").mkdir(parents=True)
            run_script(
                "configure_output.py",
                str(job),
                "--format",
                "obsidian",
                "--note-dir",
                str(vault / "Notes"),
                "--asset-dir",
                str(vault / "Assets"),
            )
            published = run_script("publish_note.py", str(job))
            note_text = Path(published.stdout.strip()).read_text(encoding="utf-8")
            self.assertIn('type: "youtube-subtitle-note"', note_text)
            self.assertIn('evidence_mode: "subtitle_only"', note_text)

            gate = json.loads(run_script("job_gate.py", str(job), "--json").stdout)
            self.assertEqual(gate["decision"], "reusable")
            self.assertTrue(gate["reusable"])


if __name__ == "__main__":
    unittest.main()
