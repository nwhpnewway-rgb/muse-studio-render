#!/usr/bin/env python3
"""Unit, template-contract, dry-run, and optional local FFmpeg E2E tests for PR-R3."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import muse_film_stitch as mfs
import render_hyperframes as rh

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
HAS_NODE = bool(shutil.which("node"))

NODE_SEEK_HARNESS = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const scripts = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)].map((m) => m[1]);
if (scripts.length < 2) throw new Error("expected_data_and_runtime_scripts");

const rootAttrs = {};
const rootMatch = html.match(/<div\b[^>]*id="root"[^>]*>/i);
if (!rootMatch) throw new Error("missing_root_tag");
for (const am of rootMatch[0].matchAll(/([a-zA-Z0-9_-]+)="([^"]*)"/g)) {
  rootAttrs[am[1]] = am[2];
}

function makeEl(id, attrs) {
  let _text = "";
  return {
    id,
    className: "",
    children: [],
    get textContent() { return _text; },
    set textContent(v) { _text = String(v); this.children = []; },
    style: {
      _props: {},
      setProperty(k, v) { this._props[k] = v; },
    },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
    appendChild(child) { this.children.push(child); return child; },
  };
}

const elCache = new Map();
elCache.set("root", makeEl("root", rootAttrs));
const listeners = {};
const document = {
  documentElement: { style: { setProperty() {} } },
  getElementById(id) {
    if (!elCache.has(id)) elCache.set(id, makeEl(id, {}));
    return elCache.get(id);
  },
  createElement(tag) { return makeEl(tag, {}); },
};
const window = {
  __timelines: {},
  addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  dispatchEvent(ev) { (listeners[ev.type] || []).forEach((fn) => fn(ev)); },
};

const fn = new Function("window", "document", scripts.join("\n;\n"));
fn(window, document);

const tl = window.__timelines["main"];
if (!tl || typeof tl.seek !== "function" || typeof tl.duration !== "function") {
  throw new Error("missing_main_timeline");
}
const dur = tl.duration();
if (!(dur > 0)) throw new Error("invalid_duration");

const snapshot = (t) => {
  tl.seek(t);
  const out = {};
  for (const [k, el] of elCache.entries()) {
    out[k] = {
      opacity: el.style.opacity || "",
      transform: el.style.transform || "",
      bg: el.style.background || "",
      text: el.textContent || "",
      childClasses: el.children.map((c) => c.className),
    };
  }
  return JSON.stringify(out);
};

const s0 = snapshot(0);
const sMidA = snapshot(Math.min(dur * 0.45, dur - 0.5));
const sLate = snapshot(Math.max(0, dur - 0.1));
const sMidB = snapshot(Math.min(dur * 0.45, dur - 0.5));
if (sMidA !== sMidB) throw new Error("nondeterministic_seek");
if (s0 === sMidA && sMidA === sLate) throw new Error("static_timeline");

window.dispatchEvent({ type: "hf-seek", detail: { time: Math.min(dur * 0.45, dur - 0.5) } });
if (Math.abs(tl.time() - Math.min(dur * 0.45, dur - 0.5)) > 1e-6) {
  throw new Error("hf_seek_not_applied");
}
console.log(JSON.stringify({ ok: true, duration: dur }));
"""


class TestHyperFramesTemplates(unittest.TestCase):
    def test_all_templates_satisfy_contract(self) -> None:
        for name in rh.VALID_TEMPLATES:
            html_path = rh.TEMPLATES_DIR / name / "index.html"
            self.assertTrue(html_path.is_file(), f"missing template {name}")
            html = html_path.read_text(encoding="utf-8")

            self.assertEqual(rh.validate_prepared_html(html), [])
            self.assertIn('data-fps="30"', html)
            self.assertIn("Plus+Jakarta+Sans", html)
            self.assertIn("Inter", html)
            self.assertIn("Noto+Sans", html)
            self.assertIn("/*__HF_DATA_START__*/", html)
            self.assertIn("/*__HF_DATA_END__*/", html)
            self.assertIn("<!--__HF_BG_MEDIA__-->", html)
            self.assertNotIn("transition:", html)
            self.assertNotIn("fetch(", html)

            structural = re.sub(r"<style\b[^>]*>[\s\S]*?</style>", "<style></style>", html, flags=re.I)
            self.assertLess(len(structural.splitlines()), 280, f"template {name} too many structural lines")

    @unittest.skipUnless(HAS_NODE, "node not available")
    def test_templates_deterministic_seek_in_node(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.cjs"
            harness.write_text(NODE_SEEK_HARNESS, encoding="utf-8")
            for name in rh.VALID_TEMPLATES:
                html_path = rh.TEMPLATES_DIR / name / "index.html"
                p = subprocess.run(["node", str(harness), str(html_path)], text=True, capture_output=True, check=False)
                self.assertEqual(p.returncode, 0, f"{name} failed node seek test: {p.stderr}\n{p.stdout}")
                res = json.loads(p.stdout)
                self.assertTrue(res["ok"])


class TestRenderHyperFramesBuilder(unittest.TestCase):
    def test_prepare_project_all_templates_and_opsec_sanitization(self) -> None:
        vietnamese_spec = {
            "task_id": "test_vn_01",
            "kicker": "CHƯƠNG 01",
            "badge": "NỔI BẬT",
            "title": "Hành trình sáng tạo điện ảnh Việt",
            "subtitle": "Âm thanh chuẩn phát sóng và phụ đề đồng bộ từng từ.",
            "lower_third_title": "Xưởng Dựng Phim",
            "lower_third_subtitle": "Chuẩn 30 khung hình mỗi giây",
            "cta_label": "Khám phá ngay",
            "cta_detail": "Bản dựng chuẩn -14 LUFS",
            "highlights": [
                {"label": "Khung hình", "value": "30 fps"},
                {"label": "Độ lớn", "value": "-14 LUFS"},
                "Hỗ trợ dấu tiếng Việt",
            ],
            "duration": 8,
            "ratio": "16:9",
            "callback_url": "https://example.com/private-hook",
            "target_folder_id": "SENSITIVE_FOLDER_TOKEN_12345",
            "spec_file_id": "SENSITIVE_SPEC_TOKEN_67890",
            "voice_file_id": "SENSITIVE_VOICE_TOKEN_11111",
        }

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            timings_file = base / "timings.json"
            timings_file.write_text(
                json.dumps(
                    {
                        "pause_ms": 220,
                        "per_chunk": [
                            {"text": "Xin chào thế giới sáng tạo", "audio_s": 2.4},
                            {"text": "Chuẩn hình ảnh ba mươi khung hình", "audio_s": 2.8},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            bg_img = base / "poster.png"
            bg_img.write_bytes(b"\x89PNG\r\n\x1a\n")

            for tpl in rh.VALID_TEMPLATES:
                wd = base / f"work_{tpl}"
                plan = rh.prepare_project(
                    vietnamese_spec,
                    wd,
                    template_override=tpl,
                    timings_path=timings_file,
                    bg_media_path=bg_img,
                )
                self.assertEqual(plan["template"], tpl)
                self.assertEqual((plan["width"], plan["height"]), (1920, 1080))
                self.assertEqual(plan["resolution_preset"], "landscape")
                self.assertEqual(plan["cue_count"], 2)
                self.assertTrue(plan["has_bg_media"])

                html = Path(plan["index_html"]).read_text(encoding="utf-8")
                self.assertIn("Hành trình sáng tạo điện ảnh Việt", html)
                self.assertIn('data-width="1920"', html)
                self.assertIn('data-height="1080"', html)
                self.assertIn('data-aspect="landscape"', html)
                self.assertIn('<img id="bg-media" class="clip" src="assets/bg.png"', html)
                self.assertTrue((Path(plan["project_dir"]) / "assets" / "bg.png").is_file())

                # OPSEC: control-plane / Drive keys must NEVER be embedded in generated HTML
                for leaked in (
                    "private-hook",
                    "SENSITIVE_FOLDER_TOKEN_12345",
                    "SENSITIVE_SPEC_TOKEN_67890",
                    "SENSITIVE_VOICE_TOKEN_11111",
                ):
                    self.assertNotIn(leaked, html)

    def test_normalize_timings_word_level_and_fallback(self) -> None:
        words_input = {
            "words": [
                {"text": "Một", "start": 0.1, "end": 0.4},
                {"text": "hai", "start": 0.42, "end": 0.7},
                {"text": "ba.", "start": 0.72, "end": 1.05},
                {"text": "Bốn", "start": 1.4, "end": 1.75},
                {"text": "năm", "start": 1.78, "end": 2.1},
            ]
        }
        norm = rh.normalize_timings(words_input, {}, 6.0)
        self.assertEqual(len(norm["cues"]), 2)
        self.assertEqual(norm["cues"][0]["text"], "Một hai ba.")
        self.assertEqual(norm["cues"][1]["text"], "Bốn năm")

        fb = rh.normalize_timings(None, {"caption_text": "Câu thứ nhất. Câu thứ hai!"}, 6.0)
        self.assertEqual(len(fb["cues"]), 2)
        self.assertGreater(fb["inferred_end"], 5.0)

    def test_pr_r2_omnivoice_timings_interop_and_deep_sanitize(self) -> None:
        pr_r2_timings = {
            "sample_rate": 24000,
            "segments": [
                {
                    "index": 0,
                    "id": "seg_01",
                    "text": "Đoạn lời thoại mở đầu tiếng Việt.",
                    "start_sec": 0.0,
                    "end_sec": 3.2,
                    "duration_sec": 3.2,
                    "pause_after_ms": 220,
                },
                {
                    "index": 1,
                    "id": "seg_02",
                    "start_sec": 3.42,
                    "duration_sec": 2.5,
                    "pause_after_ms": 200,
                },
            ],
        }
        spec = {
            "template_id": "kinetic_caption",
            "scenes": [
                {"file_id": "SENSITIVE_SCENE_FID_01", "overlay": "Ignored because seg_01 has text"},
                {"file_id": "SENSITIVE_SCENE_FID_02", "voice": "Câu thứ hai ghép tự động theo chỉ số."},
            ],
            "cues": [
                {"text": "Safe cue", "file_id": "SENSITIVE_NESTED_FID", "callback_url": "https://example.com/secret"},
            ],
        }
        norm = rh.normalize_timings(pr_r2_timings, spec, 6.0)
        self.assertEqual(len(norm["cues"]), 2)
        self.assertEqual(norm["cues"][0]["start"], 0.0)
        self.assertEqual(norm["cues"][0]["speech_end"], 3.2)
        self.assertAlmostEqual(norm["cues"][0]["end"], 3.42, places=2)
        self.assertEqual(norm["cues"][0]["text"], "Đoạn lời thoại mở đầu tiếng Việt.")
        self.assertEqual(norm["cues"][1]["start"], 3.42)
        self.assertAlmostEqual(norm["cues"][1]["speech_end"], 5.92, places=2)
        self.assertAlmostEqual(norm["cues"][1]["end"], 6.12, places=2)
        self.assertEqual(norm["cues"][1]["text"], "Câu thứ hai ghép tự động theo chỉ số.")

        sanitized = rh.sanitize_spec_for_html(spec)
        self.assertNotIn("scenes", sanitized)
        self.assertEqual(sanitized["template_id"], "kinetic_caption")
        self.assertNotIn("SENSITIVE_SCENE_FID_01", json.dumps(sanitized))
        self.assertNotIn("SENSITIVE_NESTED_FID", json.dumps(sanitized))
        self.assertNotIn("callback_url", json.dumps(sanitized))

    def test_safe_extract_zip_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_zip = Path(td) / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "blocked")
            with self.assertRaises(RuntimeError):
                rh.safe_extract_zip(bad_zip, Path(td) / "out_bad")

            good_zip = Path(td) / "good.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr("nested/index.html", '<div id="root" data-composition-id="main"></div>')
            extracted = rh.safe_extract_zip(good_zip, Path(td) / "out_good")
            self.assertTrue((extracted / "index.html").is_file())

    def test_dry_run_cli_and_audio_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec_p = Path(td) / "spec.json"
            spec_p.write_text(
                json.dumps(
                    {
                        "task_id": "dry_01",
                        "template": "kinetic_caption",
                        "ratio": "9:16",
                        "duration": 6,
                        "title": "Dry Run Check",
                        "caption_text": "Kiểm thử dựng dự án không cần trình duyệt.",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            p = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "render_hyperframes.py"),
                    "--spec",
                    str(spec_p),
                    "--work-dir",
                    str(Path(td) / "work"),
                    "--out-dir",
                    str(Path(td) / "out"),
                    "--ratio",
                    "16:9",
                    "--bgm-volume",
                    "0.18",
                    "--dry-run",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            res = json.loads(p.stdout)
            self.assertEqual(res["status"], "dry_run_ok")
            self.assertEqual(res["template"], "kinetic_caption")
            self.assertEqual((res["width"], res["height"]), (1920, 1080))
            self.assertGreaterEqual(res["cue_count"], 1)

        af = rh.build_audio_mix_filter(12.0, has_voice=True, has_bgm=True, bgm_volume=0.14)
        self.assertIn("loudnorm=I=-14", af)
        self.assertIn("sidechaincompress", af)
        self.assertIn("afade=t=out", af)
        self.assertIn("alimiter=limit=0.95", af)


class TestMuseFilmStitch(unittest.TestCase):
    def test_slug_ass_and_stream_copy_rules(self) -> None:
        self.assertEqual(mfs.safe_slug("Đêm Trường Quay Sáng Tạo!"), "Dem-Truong-Quay-Sang-Tao")
        ass_text, w, h = mfs.build_ass(
            "9:16",
            [{"overlay": "Cảnh mở đầu tiếng Việt"}, {"overlay": "Cảnh kết thúc"}],
            [3.0, 4.0],
        )
        self.assertEqual((w, h), (1080, 1920))
        self.assertIn("Dialogue: 0,0:00:00.15,0:00:02.85", ass_text)
        self.assertIn("Dialogue: 0,0:00:03.15,0:00:06.85", ass_text)

        identical = [
            {
                "codec": "h264",
                "width": 1080,
                "height": 1920,
                "pix_fmt": "yuv420p",
                "fps": "30/1",
                "has_audio": True,
                "audio_codec": "aac",
                "sample_rate": "48000",
                "channels": 2,
            }
        ] * 2
        self.assertTrue(mfs.can_stream_copy(identical, [{}, {}], None))
        self.assertFalse(mfs.can_stream_copy(identical, [{"overlay": "Hi"}, {}], None, overlay_mode="lower_third"))
        self.assertFalse(mfs.can_stream_copy(identical, [{"overlay": "Hi"}, {}], None, overlay_mode="ass_burn"))
        self.assertTrue(mfs.can_stream_copy(identical, [{"overlay": "Hi"}, {}], None, overlay_mode="none"))
        self.assertTrue(mfs.can_stream_copy(identical, [{"overlay": "Hi"}, {}], None, overlay_mode="off"))
        self.assertFalse(mfs.can_stream_copy(identical, [{"duration_sec": 2.0}, {}], None))
        self.assertFalse(mfs.can_stream_copy(identical, [{}, {}], Path("bgm.mp3")))
        self.assertFalse(mfs.can_stream_copy(identical, [{}, {}], None, narration_path=Path("nar.wav")))
        self.assertFalse(mfs.can_stream_copy(identical, [{}, {}], None, scene_voices=[Path("v1.wav"), None]))

        for enabled_mode in ("", "lower_third", "drawtext", "ass_burn", None):
            self.assertTrue(mfs.overlays_enabled(enabled_mode))
        for disabled_mode in ("none", "off", "false"):
            self.assertFalse(mfs.overlays_enabled(disabled_mode))

    def test_master_audio_filter_modes(self) -> None:
        f_rep, nar_i, bgm_i = mfs.build_master_audio_filter(
            10.0,
            has_narration=True,
            narration_mode="replace",
            has_scene_audio=True,
            has_bgm=True,
            bgm_volume=0.16,
        )
        self.assertEqual((nar_i, bgm_i), (1, 2))
        self.assertIn("sidechaincompress", f_rep)
        self.assertIn("loudnorm=I=-14", f_rep)
        self.assertNotIn("[amb_duck]", f_rep)

        f_mix, _, _ = mfs.build_master_audio_filter(
            10.0,
            has_narration=True,
            narration_mode="mix_ambient",
            has_scene_audio=True,
            has_bgm=True,
            bgm_volume=0.16,
            ambient_volume=0.3,
        )
        self.assertIn("[amb_duck]", f_mix)
        self.assertIn("[bgm_duck]", f_mix)

        f_nat_no_nar, nar_i0, bgm_i0 = mfs.build_master_audio_filter(
            10.0,
            has_narration=False,
            narration_mode="native",
            has_scene_audio=True,
            has_bgm=False,
        )
        self.assertEqual((nar_i0, bgm_i0), (-1, -1))
        self.assertIn("[0:a]", f_nat_no_nar)

        f_nat_with_nar, _, _ = mfs.build_master_audio_filter(
            10.0,
            has_narration=True,
            narration_mode="native",
            has_scene_audio=True,
            has_bgm=False,
        )
        self.assertIn("[1:a]", f_nat_with_nar)
        self.assertNotIn("[amb_duck]", f_nat_with_nar)

        with self.assertRaises(ValueError):
            mfs.build_master_audio_filter(5.0, has_narration=True, narration_mode="invalid_mode")

    def test_callback_payload_structure_and_failure_callback(self) -> None:
        payload = mfs.build_callback_payload(
            {
                "film_id": "FILM0042",
                "final_file_id": "FID_OUT",
                "qa_sheet_file_id": "FID_QA",
                "filename": "FINAL_Demo_0042.mp4",
                "duration_sec": 8.0,
                "width": 1080,
                "height": 1920,
                "lufs": -14.1,
                "qa_pass": True,
            },
            run_url="https://example.com/runs/1",
        )
        self.assertEqual(payload["status"], "COMPLETED")
        self.assertEqual(payload["qa_sheet_file_id"], "FID_QA")
        self.assertTrue(payload["qa_pass"])
        self.assertEqual(payload["error"], "")
        self.assertAlmostEqual(payload["lufs"], -14.1)

        fail_payload = mfs.build_callback_payload(
            {"film_id": "FILM0042", "qa_pass": False},
            run_url="https://example.com/runs/2",
            status="FAILED",
            error="stitch_or_qa_failed",
        )
        self.assertEqual(fail_payload["status"], "FAILED")
        self.assertEqual(fail_payload["error"], "stitch_or_qa_failed")
        self.assertFalse(fail_payload["qa_pass"])
        self.assertEqual(fail_payload["film_id"], "FILM0042")

        # Verify lookup_drive_file_id retries 2 attempts via drive.sh lookup (no hardcoded gdrive remote)
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            out = "" if len(calls) == 1 else "FID_LOOKUP_OK\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        with mock.patch.object(mfs, "run", side_effect=fake_run):
            fid = mfs.lookup_drive_file_id("FOLDER_01", "FINAL_Demo.mp4", retries=2, retry_delay=0.0)
        self.assertEqual(fid, "FID_LOOKUP_OK")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ["bash", "scripts/drive.sh", "lookup", "FOLDER_01", "FINAL_Demo.mp4"])

        # Verify non-local failure sends silent FAILED callback before re-raising
        with tempfile.TemporaryDirectory() as td:
            spec_p = Path(td) / "spec.json"
            spec_p.write_text(
                json.dumps(
                    {
                        "film_id": "FILM_FAIL",
                        "callback_url": "https://example.com/hook",
                        "scenes": [{"file_id": "FID_CLIP_1"}],
                    }
                ),
                encoding="utf-8",
            )
            sent: list[tuple[str, str, dict]] = []

            def fake_send(url: str, sec: str, body: dict) -> None:
                sent.append((url, sec, body))

            with (
                mock.patch.object(sys, "argv", ["muse_film_stitch.py", "--spec", str(spec_p), "--work-dir", str(Path(td) / "w")]),
                mock.patch.dict("os.environ", {"MUSE_EXP_CALLBACK_SECRET": "sec", "GITHUB_RUN_URL": "https://example.com/r/9"}),
                mock.patch.object(mfs, "run", side_effect=RuntimeError("qa_gate_failed:lufs")),
                mock.patch.object(mfs, "send_callback", side_effect=fake_send),
            ):
                with self.assertRaises(RuntimeError):
                    mfs.main()

            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "https://example.com/hook")
            self.assertEqual(sent[0][2]["status"], "FAILED")
            self.assertEqual(sent[0][2]["error"], "qa_gate_failed")
            self.assertFalse(sent[0][2]["qa_pass"])

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not installed in VM")
    def test_synthetic_local_only_ffmpeg_e2e_stitch_and_hf_mux(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            clip1 = base / "clip1.mp4"
            clip2 = base / "clip2.mp4"
            nar_wav = base / "narration.wav"
            bgm_wav = base / "bgm.wav"

            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=#102040:s=1080x1920:d=2:r=30",
                    "-f", "lavfi", "-i", "sine=frequency=220:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                    "-shortest", str(clip1),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=#203050:s=1080x1920:d=2:r=30",
                    "-f", "lavfi", "-i", "sine=frequency=260:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                    "-shortest", str(clip2),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4.2",
                    "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(nar_wav),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=330:duration=5",
                    "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(bgm_wav),
                ],
                check=True,
            )

            for nar_mode in ("replace", "mix_ambient"):
                spec_path = base / f"spec_{nar_mode}.json"
                wd = base / f"work_{nar_mode}"
                spec_path.write_text(
                    json.dumps(
                        {
                            "film_id": f"TST_{nar_mode[:4]}",
                            "title": "Synthetic E2E Test",
                            "ratio": "9:16",
                            "narration_local_path": str(nar_wav),
                            "narration_mode": nar_mode,
                            "bgm_local_path": str(bgm_wav),
                            "bgm_volume": 0.14,
                            "scenes": [
                                {"local_path": str(clip1), "overlay": "Cảnh một kiểm thử", "duration_sec": 2.0},
                                {"local_path": str(clip2), "overlay": "Cảnh hai hoàn thiện", "duration_sec": 2.0},
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                p = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "muse_film_stitch.py"),
                        "--spec",
                        str(spec_path),
                        "--work-dir",
                        str(wd),
                        "--local-only",
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, f"{nar_mode} stitch failed: {p.stderr}\n{p.stdout}")
                report = json.loads((wd / f"REPORT_TST_{nar_mode[:4]}.json").read_text(encoding="utf-8"))
                self.assertTrue(report["qa_pass"])
                self.assertEqual((report["width"], report["height"]), (1080, 1920))
                self.assertTrue(Path(report["output_path"]).is_file())
                self.assertTrue(Path(report["qa_sheet_path"]).is_file())
                self.assertIsNotNone(report["lufs"])
                self.assertLessEqual(abs(report["lufs"] - (-14.0)), 1.5)

            # Also verify render_hyperframes.mux_audio_master + run_qa_gate on synthetic clip
            hf_work = base / "hf_mux"
            hf_work.mkdir()
            hf_out = hf_work / "hf_final.mp4"
            lufs_ok = rh.mux_audio_master(
                clip1,
                hf_out,
                hf_work,
                duration=2.0,
                voice_path=nar_wav,
                bgm_path=bgm_wav,
                bgm_volume=0.14,
            )
            self.assertTrue(lufs_ok)
            qa_res = rh.run_qa_gate(
                hf_out,
                hf_work / "hf_qa.json",
                width=1080,
                height=1920,
                fps=30,
                duration=2.0,
                require_audio=True,
                check_lufs=True,
            )
            self.assertTrue(qa_res["pass"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
