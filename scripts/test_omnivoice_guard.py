#!/usr/bin/env python3
"""Unit tests for scripts/vn_tts_guard.py and scripts/omnivoice_tts.py."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import omnivoice_tts as ov  # noqa: E402
import vn_tts_guard as guard  # noqa: E402


class TestVnNumberToWords(unittest.TestCase):
    def test_integers(self) -> None:
        self.assertEqual(guard.vn_int_to_words(0), "không")
        self.assertEqual(guard.vn_int_to_words(-7), "âm bảy")
        self.assertEqual(guard.vn_int_to_words(15), "mười lăm")
        self.assertEqual(guard.vn_int_to_words(21), "hai mươi mốt")
        self.assertEqual(guard.vn_int_to_words(24), "hai mươi bốn")
        self.assertEqual(guard.vn_int_to_words(25), "hai mươi lăm")
        self.assertEqual(guard.vn_int_to_words(105), "một trăm lẻ năm")
        self.assertEqual(guard.vn_int_to_words(1005), "một ngàn không trăm lẻ năm")
        self.assertEqual(guard.vn_int_to_words(4500), "bốn ngàn năm trăm")
        self.assertEqual(guard.vn_int_to_words(12000), "mười hai ngàn")
        self.assertEqual(
            guard.vn_int_to_words(24845),
            "hai mươi bốn ngàn, tám trăm bốn mươi lăm",
        )
        self.assertEqual(
            guard.vn_int_to_words(1_250_000),
            "một triệu hai trăm năm mươi ngàn",
        )
        self.assertEqual(
            guard.vn_int_to_words(1_024_845),
            "một triệu không trăm hai mươi bốn ngàn, tám trăm bốn mươi lăm",
        )
        self.assertEqual(guard.vn_int_to_words(3_000_000_000), "ba tỷ")

    def test_decimals_use_phay(self) -> None:
        self.assertEqual(guard.vn_decimal_to_words("2,7"), "hai phảy bảy")
        self.assertEqual(guard.vn_decimal_to_words("1,07"), "một phảy không bảy")
        self.assertEqual(guard.vn_decimal_to_words("357,5"), "ba trăm năm mươi bảy phảy năm")
        self.assertEqual(guard.vn_decimal_to_words("0,25"), "không phảy hai mươi lăm")
        self.assertEqual(guard.vn_decimal_to_words("3.14"), "ba phảy mười bốn")
        self.assertEqual(guard.vn_decimal_to_words("-1,5"), "âm một phảy năm")
        self.assertEqual(guard.vn_decimal_to_words("1.250,5"), "một ngàn hai trăm năm mươi phảy năm")
        self.assertEqual(guard.vn_decimal_to_words("4.500"), "bốn ngàn năm trăm")
        self.assertNotIn("phẩy", guard.vn_decimal_to_words("2,7"))

    def test_fractions(self) -> None:
        self.assertEqual(guard.vn_fraction_to_words("3/4"), "ba phần tư")
        self.assertEqual(guard.vn_fraction_to_words("1/4"), "một phần tư")
        self.assertEqual(guard.vn_fraction_to_words("2/3"), "hai phần ba")
        self.assertEqual(guard.vn_fraction_to_words("1/2"), "một phần hai")
        with self.assertRaises(ValueError):
            guard.vn_fraction_to_words("3/0")
        with self.assertRaises(ValueError):
            guard.vn_fraction_to_words("invalid")

    def test_ranges(self) -> None:
        self.assertEqual(guard.vn_range_to_words("4", "6"), "từ bốn đến sáu")
        self.assertEqual(guard.vn_range_to_words("4", "500"), "từ bốn trăm đến năm trăm")
        self.assertEqual(
            guard.vn_range_to_words("4.500", "6.000"),
            "từ bốn ngàn năm trăm, đến sáu ngàn",
        )
        self.assertEqual(
            guard.vn_range_to_words("12.000", "18.000"),
            "từ mười hai ngàn, đến mười tám ngàn",
        )
        self.assertEqual(
            guard.vn_range_to_words("2,5", "3,5"),
            "từ hai phảy năm đến ba phảy năm",
        )


class TestVnTtsGuard(unittest.TestCase):
    def test_clean_vietnamese_broadcast_passes(self) -> None:
        text = (
            "Tại Thành phố Hồ Chí Minh, tăng trưởng đạt hai phảy bảy phần trăm, "
            "tương đương hai mươi bốn ngàn, tám trăm bốn mươi lăm tỷ đồng, "
            "đạt ba phần tư kế hoạch từ bốn ngàn năm trăm, đến sáu ngàn tiu."
        )
        res = guard.check_vn_tts(text)
        self.assertTrue(res["pass"], res)
        self.assertEqual(res["errors"], [])
        self.assertGreater(res["stats"]["word_count"], 20)

    def test_clean_vietnamese_diacritic_capitals_no_false_positive(self) -> None:
        text = "Ở Hà Nội và Đà Nẵng, Việt Nam ghi nhận tín hiệu tích cực trong quý đầu tiên. Ý kiến chuyên gia rất lạc quan."
        res = guard.check_vn_tts(text)
        self.assertTrue(res["pass"], res)

    def test_rejects_raw_digits(self) -> None:
        res = guard.check_vn_tts("Sản lượng năm 2026 tăng 15 phần trăm.")
        self.assertFalse(res["pass"])
        self.assertTrue(any("raw_digits" in e for e in res["errors"]), res)

    def test_rejects_phay_with_hoi_tone(self) -> None:
        res = guard.check_vn_tts("Tỷ lệ tăng hai phẩy bảy phần trăm.")
        self.assertFalse(res["pass"])
        self.assertTrue(any("decimal_phay" in e for e in res["errors"]), res)

    def test_rejects_hyphen_ranges(self) -> None:
        for sample in ("Dự báo tăng 4-6 phần trăm.", "Từ 4.500–6.000 tấn."):
            res = guard.check_vn_tts(sample)
            self.assertFalse(res["pass"])
            self.assertTrue(any("raw_hyphen_range" in e for e in res["errors"]), res)

    def test_rejects_raw_percent_and_slash(self) -> None:
        res_pct = guard.check_vn_tts("Mức tăng hai phảy năm% rất ổn định.")
        self.assertFalse(res_pct["pass"])
        self.assertTrue(any("raw_percent" in e for e in res_pct["errors"]), res_pct)

        res_slash = guard.check_vn_tts("Tốc độ đạt năm mét/giây trong thử nghiệm.")
        self.assertFalse(res_slash["pass"])
        self.assertTrue(any("raw_slash" in e for e in res_slash["errors"]), res_slash)

    def test_rejects_unphoneticized_acronyms(self) -> None:
        res_known = guard.check_vn_tts("Doanh thu tính theo USD tăng mạnh nhờ ứng dụng AI và API tại TP.HCM.")
        self.assertFalse(res_known["pass"])
        joined = " ".join(res_known["errors"])
        for acr in ("USD", "AI", "API", "TP.HCM"):
            self.assertIn(acr, joined)

        res_generic = guard.check_vn_tts("Hệ thống dùng giao thức HTTP kết nối máy chủ.")
        self.assertFalse(res_generic["pass"])
        self.assertTrue(any("HTTP" in e for e in res_generic["errors"]), res_generic)

    def test_rejects_digit_slurring(self) -> None:
        for sample in (
            "Tổng vốn hai bốn tám tỷ đồng.",
            "Sức chứa mười hai không đến mười tám ngàn tiu.",
            "Công suất bốn năm đến sáu ngàn đơn vị.",
        ):
            res = guard.check_vn_tts(sample)
            self.assertFalse(res["pass"], sample)
            self.assertTrue(any("digit_slur" in e for e in res["errors"]), res)

    def test_rejects_empty_text(self) -> None:
        res = guard.check_vn_tts("   \n\t  ")
        self.assertFalse(res["pass"])
        self.assertTrue(any("empty_text" in e for e in res["errors"]))

    def test_check_segments_reports_ids(self) -> None:
        segs = [
            {"id": "intro", "text": "Xin chào quý vị đến với bản tin hôm nay."},
            {"id": "stats", "text": "Tăng trưởng đạt 3,5% theo USD."},
        ]
        res = guard.check_segments(segs)
        self.assertFalse(res["pass"])
        self.assertTrue(any("[stats]" in e for e in res["errors"]), res)
        self.assertFalse(any("[intro]" in e for e in res["errors"]), res)

    def test_word_rate_bounds(self) -> None:
        sample = " ".join(["từ"] * 150)
        ok = guard.check_word_rate(sample, duration_sec=60.0)
        self.assertTrue(ok["pass"], ok)
        self.assertEqual(ok["wpm"], 150.0)

        slow = guard.check_word_rate(sample, duration_sec=180.0)
        self.assertFalse(slow["pass"])
        self.assertTrue(any("word_rate_too_slow" in e for e in slow["errors"]))

        fast = guard.check_word_rate(sample, duration_sec=20.0)
        self.assertFalse(fast["pass"])
        self.assertTrue(any("word_rate_too_fast" in e for e in fast["errors"]))

    def test_normalize_vn_tts_passes_guard(self) -> None:
        raw = (
            "Tại TP.HCM, tăng trưởng GDP đạt 2,7%, ước tính 4-6% tương đương "
            "24.845 triệu USD, đạt 3/4 mục tiêu ngày 15/03/2026 và hai phẩy năm điểm."
        )
        normalized = guard.normalize_vn_tts(raw)
        self.assertNotIn("phẩy", normalized)
        self.assertNotIn("ngày ngày", normalized)
        self.assertIn("ngày mười lăm tháng ba năm hai ngàn không trăm hai mươi sáu", normalized)
        self.assertIn("hai phảy bảy phần trăm", normalized)
        self.assertIn("từ bốn đến sáu phần trăm", normalized)
        self.assertIn("ba phần tư", normalized)
        self.assertIn("Thành phố Hồ Chí Minh", normalized)
        self.assertIn("đô la Mỹ", normalized)
        audit = guard.check_vn_tts(normalized)
        self.assertTrue(audit["pass"], f"normalized={normalized!r} audit={audit}")

    def test_vietnamese_month_year_no_slur_false_positive(self) -> None:
        text = "Kế hoạch triển khai từ quý một năm hai ngàn không trăm hai mươi sáu đến tháng ba năm hai ngàn không trăm hai mươi bảy."
        res = guard.check_vn_tts(text)
        self.assertTrue(res["pass"], res)

    def test_cli_check_and_normalize(self) -> None:
        script = str(SCRIPTS_DIR / "vn_tts_guard.py")
        p_ok = subprocess.run(
            [sys.executable, script, "--text", "Tăng hai phảy năm phần trăm trong quý một.", "--json"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        self.assertTrue(json.loads(p_ok.stdout)["pass"])

        p_bad = subprocess.run(
            [sys.executable, script, "--text", "Tăng 4-6% trong năm 2026."],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(p_bad.returncode, 1)

        p_norm = subprocess.run(
            [sys.executable, script, "--text", "Tăng 4-6% và hai phẩy năm.", "--normalize"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(p_norm.returncode, 0, p_norm.stderr)
        self.assertIn("từ bốn đến sáu phần trăm", p_norm.stdout)
        self.assertIn("hai phảy năm", p_norm.stdout)


class TestOmniVoiceHelpers(unittest.TestCase):
    def test_split_text_respects_max_chars_and_paragraphs(self) -> None:
        text = (
            "Câu thứ nhất rất ngắn gọn. Câu thứ hai tiếp nối tự nhiên.\n\n"
            "Đoạn hai có một câu dài, nhiều mệnh đề phụ, cần tách hợp lý để mô hình đọc mượt mà và không bị hụt hơi."
        )
        chunks = ov.split_text(text, max_chars=65)
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks:
            self.assertLessEqual(len(ch), 65)

    def test_load_script_segments_formats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)

            # 1. JSON list of {id, text, pause_after_ms} in extensionless file (as fetched from Drive)
            j_input = d / "script.input"
            j_input.write_text(
                json.dumps(
                    [
                        {"id": "hook", "text": "Chào mừng quý vị.", "pause_after_ms": 300},
                        {"id": "body", "text": "Bản tin hôm nay rất đáng chú ý."},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            segs = ov.load_script_segments(j_input)
            self.assertEqual([s["id"] for s in segs], ["hook", "body"])
            self.assertEqual(segs[0]["pause_after_ms"], 300)

            # 2. JSON object with "segments" key
            j_obj = d / "script_obj.json"
            j_obj.write_text(
                json.dumps({"segments": [{"id": "s1", "text": "Đoạn một."}, {"id": "s2", "text": "Đoạn hai."}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            segs_obj = ov.load_script_segments(j_obj)
            self.assertEqual([s["id"] for s in segs_obj], ["s1", "s2"])

            # 3. Plain text file
            txt_file = d / "plain.txt"
            txt_file.write_text("Đoạn một ngắn.\nĐoạn hai ngắn.", encoding="utf-8")
            segs_txt = ov.load_script_segments(txt_file, max_chars=200)
            self.assertEqual(len(segs_txt), 2)
            self.assertEqual(segs_txt[0]["id"], "seg_01")

            # 4. Plain text starting with '[' in non-.json file falls back cleanly
            bracket_txt = d / "notes.input"
            bracket_txt.write_text("[Mở đầu] Xin chào quý vị khán giả.", encoding="utf-8")
            segs_b = ov.load_script_segments(bracket_txt)
            self.assertEqual(len(segs_b), 1)
            self.assertIn("Xin chào", segs_b[0]["text"])

            # 5. Broken .json raises ValueError
            bad_json = d / "broken.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ValueError):
                ov.load_script_segments(bad_json)

            # 6. Empty segment text raises ValueError
            empty_seg = d / "empty_seg.json"
            empty_seg.write_text(json.dumps([{"id": "a", "text": "   "}]), encoding="utf-8")
            with self.assertRaises(ValueError):
                ov.load_script_segments(empty_seg)

    def test_compute_segment_timings_sample_exact(self) -> None:
        segments = [
            {"id": "s1", "text": "Xin chào quý vị."},
            {"id": "s2", "text": "Đây là phần chính.", "pause_after_ms": 500},
            {"id": "s3", "text": "Cảm ơn đã theo dõi."},
        ]
        # 1.0s, 2.5s, 1.5s at 24000 Hz
        sample_counts = [24000, 60000, 36000]
        timings = ov.compute_segment_timings(
            segments=segments,
            sample_counts=sample_counts,
            sample_rate=24000,
            default_pause_ms=250,
        )
        self.assertEqual(timings["sample_rate"], 24000)
        self.assertEqual(timings["channels"], 1)
        self.assertEqual(timings["segment_count"], 3)

        s1, s2, s3 = timings["segments"]
        # s1: [0, 24000), pause 250ms = 6000 samples -> next starts at 30000
        self.assertEqual(s1["text"], "Xin chào quý vị.")
        self.assertEqual(s1["start_sample"], 0)
        self.assertEqual(s1["end_sample"], 24000)
        self.assertEqual(s1["pause_samples"], 6000)
        self.assertAlmostEqual(s1["start_sec"], 0.0, places=4)
        self.assertAlmostEqual(s1["end_sec"], 1.0, places=4)

        # s2: [30000, 90000), custom pause 500ms = 12000 samples -> next starts at 102000
        self.assertEqual(s2["text"], "Đây là phần chính.")
        self.assertEqual(s2["start_sample"], 30000)
        self.assertEqual(s2["end_sample"], 90000)
        self.assertEqual(s2["pause_samples"], 12000)
        self.assertAlmostEqual(s2["start_sec"], 1.25, places=4)
        self.assertAlmostEqual(s2["end_sec"], 3.75, places=4)
        self.assertAlmostEqual(s2["duration_sec"], 2.5, places=4)

        # s3: [102000, 138000), last segment default pause 0
        self.assertEqual(s3["text"], "Cảm ơn đã theo dõi.")
        self.assertEqual(s3["start_sample"], 102000)
        self.assertEqual(s3["end_sample"], 138000)
        self.assertEqual(s3["pause_samples"], 0)
        self.assertAlmostEqual(s3["start_sec"], 4.25, places=4)
        self.assertAlmostEqual(s3["end_sec"], 5.75, places=4)

        self.assertEqual(timings["total_samples"], 138000)
        self.assertAlmostEqual(timings["total_duration_sec"], 5.75, places=4)

    def test_loudnorm_parsing_and_commands(self) -> None:
        sample_stderr = """
        [Parsed_loudnorm_0 @ 0x55d8]
        {
            "input_i" : "-18.42",
            "input_tp" : "-1.15",
            "input_lra" : "6.40",
            "input_thresh" : "-28.80",
            "output_i" : "-14.02",
            "output_tp" : "-1.50",
            "output_lra" : "6.10",
            "output_thresh" : "-24.30",
            "normalization_type" : "dynamic",
            "target_offset" : "0.02"
        }
        """
        stats = ov.parse_loudnorm_stats(sample_stderr)
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats["input_i"], "-18.42")
        self.assertEqual(stats["target_offset"], "0.02")

        cmd1 = ov.build_loudnorm_pass1_cmd(Path("raw.wav"), target_lufs=-14.0)
        self.assertIn("loudnorm=I=-14.0:TP=-1.5:LRA=11.0:print_format=json", cmd1)

        cmd2 = ov.build_loudnorm_pass2_cmd(Path("raw.wav"), Path("out.wav"), stats=stats, target_lufs=-14.0)
        af_val = cmd2[cmd2.index("-af") + 1]
        self.assertIn("measured_I=-18.42", af_val)
        self.assertIn("linear=true", af_val)
        self.assertEqual(cmd2[cmd2.index("-ar") + 1], "24000")
        self.assertEqual(cmd2[cmd2.index("-ac") + 1], "1")
        self.assertEqual(cmd2[cmd2.index("-c:a") + 1], "pcm_s16le")

        # Infinite measurement (silent audio) gracefully falls back to single-pass loudnorm.
        inf_stderr = '{"input_i": "-inf", "input_tp": "-inf", "input_lra": "0.0", "input_thresh": "-inf", "target_offset": "inf"}'
        self.assertIsNone(ov.parse_loudnorm_stats(inf_stderr))
        cmd_fb = ov.build_loudnorm_pass2_cmd(Path("raw.wav"), Path("out.wav"), stats=None, target_lufs=-14.0)
        self.assertEqual(cmd_fb[cmd_fb.index("-af") + 1], "loudnorm=I=-14.0:TP=-1.5:LRA=11.0")

    def test_resolve_ref_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rf = Path(td) / "ref.txt"
            rf.write_text("  Mẫu giọng đọc chuẩn. \n", encoding="utf-8")
            self.assertEqual(ov.resolve_ref_text(str(rf)), "Mẫu giọng đọc chuẩn.")
        self.assertEqual(ov.resolve_ref_text("Inline transcript"), "Inline transcript")
        self.assertEqual(ov.resolve_ref_text(""), "")

    def test_cli_dry_run_guard_and_timings(self) -> None:
        script = str(SCRIPTS_DIR / "omnivoice_tts.py")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            clean_json = d / "clean.json"
            clean_json.write_text(
                json.dumps(
                    [
                        {"id": "intro", "text": "Xin chào quý vị đến với bản tin tổng hợp."},
                        {"id": "detail", "text": "Mức tăng đạt hai phảy năm phần trăm trong quý một."},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            out_wav = d / "voice.wav"
            out_timings = d / "voice__timings.json"

            p_ok = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--lang",
                    "vi",
                    "--script-file",
                    str(clean_json),
                    "--speed",
                    "1.0",
                    "--num-step",
                    "32",
                    "--target-lufs",
                    "-14.0",
                    "--enforce-vn-guard",
                    "--out-wav",
                    str(out_wav),
                    "--out-timings",
                    str(out_timings),
                    "--dry-run",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
            self.assertTrue(out_timings.is_file())
            timings = json.loads(out_timings.read_text(encoding="utf-8"))
            self.assertTrue(timings["dry_run"])
            self.assertEqual(timings["segment_count"], 2)
            self.assertEqual([s["id"] for s in timings["segments"]], ["intro", "detail"])
            self.assertEqual(
                [s["text"] for s in timings["segments"]],
                [
                    "Xin chào quý vị đến với bản tin tổng hợp.",
                    "Mức tăng đạt hai phảy năm phần trăm trong quý một.",
                ],
            )
            self.assertNotIn("Xin chào quý vị", p_ok.stdout + p_ok.stderr)
            self.assertGreater(timings["total_duration_sec"], 0.5)

            # Dirty Vietnamese narration fails fast under --enforce-vn-guard
            dirty_json = d / "dirty.json"
            dirty_json.write_text(
                json.dumps([{"id": "bad", "text": "Tăng 4-6% và hai phẩy bảy theo USD."}], ensure_ascii=False),
                encoding="utf-8",
            )
            p_fail = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--lang",
                    "vi",
                    "--script-file",
                    str(dirty_json),
                    "--enforce-vn-guard",
                    "--out-wav",
                    str(out_wav),
                    "--dry-run",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_fail.returncode, 1)
            self.assertIn("VN_TTS_GUARD_FAIL", p_fail.stderr)

            # English narration skips Vietnamese guard even when --enforce-vn-guard is passed
            en_txt = d / "en.txt"
            en_txt.write_text("Growth reached 4.5% in 2026 across 12 markets.", encoding="utf-8")
            p_en = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--lang",
                    "en",
                    "--script-file",
                    str(en_txt),
                    "--enforce-vn-guard",
                    "--out-wav",
                    str(out_wav),
                    "--dry-run",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_en.returncode, 0, p_en.stderr)

    def test_opsec_silent_redacts_guard_errors(self) -> None:
        script = str(SCRIPTS_DIR / "omnivoice_tts.py")
        segs = [
            {"id": "clean_seg", "text": "Xin chào quý vị đến với bản tin hôm nay."},
            {
                "id": "private_scene_id",
                "text": "Dự án QZXW đạt 4-6 phần trăm năm 2026, tốc độ alpha/beta tăng hai phẩy năm.",
            },
        ]
        guard_res = guard.check_segments(segs)
        self.assertFalse(guard_res["pass"])

        # Verbose mode preserves detailed local diagnostics
        verbose_msg = ov.format_guard_failure(guard_res, opsec_silent=False)
        self.assertIn("private_scene_id", verbose_msg)
        self.assertIn("QZXW", verbose_msg)

        # Redacted mode prints only counts and rule codes (zero raw script tokens or custom segment IDs)
        redacted_msg = ov.format_guard_failure(guard_res, opsec_silent=True)
        self.assertIn("VN_TTS_GUARD_FAIL:", redacted_msg)
        self.assertIn("segments=2", redacted_msg)
        self.assertIn("failing_segments=1", redacted_msg)
        self.assertIn("codes=", redacted_msg)
        for code in ("raw_hyphen_range", "raw_digits", "decimal_phay", "raw_slash", "uppercase_acronym"):
            self.assertIn(code, redacted_msg)
        for forbidden in ("QZXW", "alpha/beta", "2026", "4-6", "phẩy", "private_scene_id"):
            self.assertNotIn(forbidden, redacted_msg)

        # CLI end-to-end check with --opsec-silent
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            dirty = d / "dirty.json"
            dirty.write_text(json.dumps(segs, ensure_ascii=False), encoding="utf-8")
            out_wav = d / "voice.wav"

            p = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--lang",
                    "vi",
                    "--script-file",
                    str(dirty),
                    "--enforce-vn-guard",
                    "--opsec-silent",
                    "--out-wav",
                    str(out_wav),
                    "--dry-run",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p.returncode, 1)
            self.assertEqual(p.stdout, "")
            self.assertIn("VN_TTS_GUARD_FAIL:", p.stderr)
            self.assertIn("codes=", p.stderr)
            self.assertIn("uppercase_acronym", p.stderr)
            combined = p.stdout + p.stderr
            for forbidden in ("QZXW", "alpha/beta", "2026", "4-6", "phẩy", "private_scene_id"):
                self.assertNotIn(forbidden, combined)

            # Malformed JSON under --opsec-silent emits only generic error code
            broken = d / "broken.json"
            broken.write_text('{"secret_key": "QZXW"', encoding="utf-8")
            p_bad = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--lang",
                    "vi",
                    "--script-file",
                    str(broken),
                    "--opsec-silent",
                    "--out-wav",
                    str(out_wav),
                    "--dry-run",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_bad.returncode, 2)
            self.assertIn("ERROR: invalid_script_input", p_bad.stderr)
            self.assertNotIn("QZXW", p_bad.stderr)

    def test_zero_gtts_dependency(self) -> None:
        src = (SCRIPTS_DIR / "omnivoice_tts.py").read_text(encoding="utf-8").lower()
        self.assertNotIn("import gtts", src)
        self.assertNotIn("from gtts", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
