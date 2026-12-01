#!/usr/bin/env python3
"""Stateless 24 kHz PCM Mono OmniVoice TTS runner (CPU-friendly, 0% gTTS).

Features:
- Accepts plain-text scripts OR JSON segment lists ([{\"id\": ..., \"text\": ...}]).
- Optional strict Vietnamese Broadcast TTS Guard (--enforce-vn-guard) before model load.
- Synthesizes speech via k2-fsa/OmniVoice voice cloning (24,000 Hz mono).
- Concatenates segments with deterministic sample-exact per-segment timings (__timings.json).
- Normalizes loudness via FFmpeg 2-pass EBU R128 loudnorm (-14 LUFS, 24 kHz, 16-bit PCM Mono).
- Supports --dry-run and unit-testable parsing/timing/loudnorm helpers without heavy deps.
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from vn_tts_guard import check_segments, estimate_vn_duration_sec, normalize_vn_tts
except ImportError:
    from scripts.vn_tts_guard import check_segments, estimate_vn_duration_sec, normalize_vn_tts

SAMPLE_RATE = 24000
CHANNELS = 1
DEFAULT_MODEL = "k2-fsa/OmniVoice"
DEFAULT_TARGET_LUFS = -14.0
DEFAULT_TRUE_PEAK = -1.5
DEFAULT_LRA = 11.0
DEFAULT_PAUSE_MS = 220
DEFAULT_SUBCHUNK_PAUSE_MS = 120
DEFAULT_MAX_CHARS = 220

_LOUDNORM_REQUIRED_KEYS = (
    "input_i",
    "input_tp",
    "input_lra",
    "input_thresh",
    "target_offset",
)


# ---------- Text Splitting & Script Parsing ----------

def _split_long_sentence(sentence: str, max_chars: int) -> List[str]:
    """Split a single sentence exceeding max_chars along commas, then words."""
    if len(sentence) <= max_chars:
        return [sentence]

    clauses = [c.strip() for c in re.split(r"(?<=,)\s+", sentence) if c.strip()]
    parts: List[str] = []
    buf = ""
    for clause in clauses:
        if len(clause) > max_chars:
            if buf:
                parts.append(buf)
                buf = ""
            words = clause.split()
            wbuf = ""
            for w in words:
                if wbuf and len(wbuf) + 1 + len(w) > max_chars:
                    parts.append(wbuf)
                    wbuf = w
                else:
                    wbuf = f"{wbuf} {w}".strip()
            if wbuf:
                parts.append(wbuf)
        elif buf and len(buf) + 1 + len(clause) > max_chars:
            parts.append(buf)
            buf = clause
        else:
            buf = f"{buf} {clause}".strip()
    if buf:
        parts.append(buf)
    return parts


def split_text(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> List[str]:
    """Split script text into sentence-grouped chunks safe for OmniVoice synthesis."""
    if max_chars < 20:
        raise ValueError("max_chars must be >= 20")
    cleaned = re.sub(r"[ \t]+", " ", (text or "").replace("\r", "")).strip()
    if not cleaned:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", cleaned) if p.strip()]
    chunks: List[str] = []
    for para in paragraphs:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?…;:])\s+", para) if s.strip()]
        buf = ""
        for sent in sentences:
            if len(sent) > max_chars:
                if buf:
                    chunks.append(buf)
                    buf = ""
                chunks.extend(_split_long_sentence(sent, max_chars))
            elif buf and len(buf) + 1 + len(sent) > max_chars:
                chunks.append(buf)
                buf = sent
            else:
                buf = f"{buf} {sent}".strip()
        if buf:
            chunks.append(buf)
    return chunks


def _parse_json_segment_list(items: List[Any]) -> List[Dict[str, Any]]:
    segments: List[Dict[str, Any]] = []
    for idx, item in enumerate(items, 1):
        default_id = f"seg_{idx:02d}"
        if isinstance(item, dict):
            raw_id = str(item.get("id") or "").strip() or default_id
            raw_text = item.get("text")
            if raw_text is None:
                raw_text = item.get("tts")
            text = re.sub(r"[ \t]+", " ", str(raw_text or "").replace("\r", "")).strip()
            if not text:
                raise ValueError(f"Segment {raw_id!r} has empty text")
            seg: Dict[str, Any] = {"id": raw_id, "text": text}
            if item.get("pause_after_ms") is not None:
                pause_ms = int(item["pause_after_ms"])
                if pause_ms < 0:
                    raise ValueError(f"Segment {raw_id!r} has negative pause_after_ms")
                seg["pause_after_ms"] = pause_ms
            segments.append(seg)
        elif isinstance(item, str):
            text = re.sub(r"[ \t]+", " ", item.replace("\r", "")).strip()
            if not text:
                raise ValueError(f"Segment {default_id!r} has empty text")
            segments.append({"id": default_id, "text": text})
        else:
            raise ValueError(f"Unsupported segment item type at index {idx - 1}: {type(item).__name__}")
    return segments


def load_script_segments(
    script_file: Path,
    max_chars: int = DEFAULT_MAX_CHARS,
    one_per_line: bool = False,
) -> List[Dict[str, Any]]:
    """Load narration segments from a plain-text file OR JSON segment specification.

    Supported JSON formats:
      1. [{\"id\": \"seg_01\", \"text\": \"...\", \"pause_after_ms\": 250}, ...]
      2. [\"First line.\", \"Second line.\"]
      3. {\"segments\": [{\"id\": \"seg_01\", \"text\": \"...\"}, ...]}
      4. {\"text\": \"Plain text inside JSON object.\"}
    """
    raw = script_file.read_text(encoding="utf-8-sig")
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Empty script file")

    is_json_ext = script_file.suffix.lower() == ".json"
    if is_json_ext or stripped.startswith(("[", "{")):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            if is_json_ext:
                raise ValueError(f"Invalid JSON script file: {exc}") from exc
            data = None

        if isinstance(data, list):
            segs = _parse_json_segment_list(data)
            if not segs:
                raise ValueError("JSON segment list is empty")
            return segs
        if isinstance(data, dict):
            if isinstance(data.get("segments"), list):
                segs = _parse_json_segment_list(data["segments"])
                if not segs:
                    raise ValueError("JSON segments array is empty")
                return segs
            if isinstance(data.get("text"), str):
                stripped = data["text"].strip()
                if not stripped:
                    raise ValueError("JSON text field is empty")
            else:
                raise ValueError("Unsupported JSON script object: expected 'segments' or 'text'")

    if one_per_line:
        chunks = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    else:
        chunks = split_text(stripped, max_chars=max_chars)

    if not chunks:
        raise ValueError("Empty script text after splitting")

    return [{"id": f"seg_{idx:02d}", "text": chunk} for idx, chunk in enumerate(chunks, 1)]


def resolve_ref_text(ref_txt_arg: str) -> str:
    """Resolve --voice-ref-txt from either a file path or an inline transcript string."""
    val = (ref_txt_arg or "").strip()
    if not val:
        return ""
    candidate = Path(val)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8-sig").strip()
    return val


# ---------- Timing Computation ----------

def compute_segment_timings(
    segments: List[Dict[str, Any]],
    sample_counts: List[int],
    sample_rate: int = SAMPLE_RATE,
    default_pause_ms: int = DEFAULT_PAUSE_MS,
) -> Dict[str, Any]:
    """Compute exact per-segment timing offsets from synthesized sample counts."""
    if len(segments) != len(sample_counts):
        raise ValueError(
            f"Segment/sample_count mismatch: {len(segments)} segments vs {len(sample_counts)} counts"
        )
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")

    entries: List[Dict[str, Any]] = []
    cursor = 0
    last_idx = len(segments) - 1

    for idx, (seg, raw_samples) in enumerate(zip(segments, sample_counts)):
        n_samples = int(raw_samples)
        if n_samples < 0:
            raise ValueError(f"Negative sample count for segment {seg['id']!r}: {n_samples}")

        if seg.get("pause_after_ms") is not None:
            pause_ms = max(0, int(seg["pause_after_ms"]))
        else:
            pause_ms = 0 if idx == last_idx else max(0, int(default_pause_ms))

        pause_samples = int(round(sample_rate * pause_ms / 1000.0))
        start_sample = cursor
        end_sample = cursor + n_samples

        entries.append(
            {
                "index": idx,
                "id": str(seg["id"]),
                "text": seg["text"],
                "char_count": len(seg["text"]),
                "word_count": len(re.findall(r"[^\W_]+", seg["text"], flags=re.UNICODE)),
                "start_sample": start_sample,
                "end_sample": end_sample,
                "start_sec": round(start_sample / sample_rate, 4),
                "end_sec": round(end_sample / sample_rate, 4),
                "duration_sec": round(n_samples / sample_rate, 4),
                "pause_after_ms": pause_ms,
                "pause_samples": pause_samples,
            }
        )
        cursor = end_sample + pause_samples

    return {
        "sample_rate": sample_rate,
        "channels": CHANNELS,
        "pause_ms": default_pause_ms,
        "segment_count": len(entries),
        "total_samples": cursor,
        "total_duration_sec": round(cursor / sample_rate, 4),
        "segments": entries,
    }


def estimate_dry_run_sample_counts(
    segments: List[Dict[str, Any]],
    lang: str = "vi",
    speed: float = 1.0,
    sample_rate: int = SAMPLE_RATE,
) -> List[int]:
    """Estimate sample counts per segment for --dry-run timing previews."""
    eff_speed = max(0.25, float(speed or 1.0))
    base_wpm = 155.0 if lang == "vi" else 150.0
    counts: List[int] = []
    for seg in segments:
        est_sec = max(0.3, estimate_vn_duration_sec(seg["text"], words_per_min=base_wpm) / eff_speed)
        counts.append(int(round(est_sec * sample_rate)))
    return counts


# ---------- FFmpeg EBU R128 Loudness Normalization ----------

def parse_loudnorm_stats(stderr_text: str) -> Optional[Dict[str, str]]:
    """Extract FFmpeg pass-1 loudnorm JSON measurements from stderr."""
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr_text or "", flags=re.DOTALL)
    if not matches:
        return None
    try:
        parsed = json.loads(matches[-1])
    except json.JSONDecodeError:
        return None

    stats: Dict[str, str] = {}
    for key in _LOUDNORM_REQUIRED_KEYS:
        raw_val = parsed.get(key)
        if raw_val is None:
            return None
        try:
            fval = float(raw_val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fval):
            return None
        stats[key] = str(raw_val)
    return stats


def build_loudnorm_pass1_cmd(
    in_wav: Path,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak: float = DEFAULT_TRUE_PEAK,
    lra: float = DEFAULT_LRA,
) -> List[str]:
    """Build FFmpeg pass-1 EBU R128 loudness measurement command."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i",
        str(in_wav),
        "-af",
        f"loudnorm=I={target_lufs}:TP={true_peak}:LRA={lra}:print_format=json",
        "-f",
        "null",
        "-",
    ]


def build_loudnorm_pass2_cmd(
    in_wav: Path,
    out_wav: Path,
    stats: Optional[Dict[str, str]],
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak: float = DEFAULT_TRUE_PEAK,
    lra: float = DEFAULT_LRA,
    sample_rate: int = SAMPLE_RATE,
) -> List[str]:
    """Build FFmpeg pass-2 EBU R128 linear loudnorm command outputting 24 kHz 16-bit PCM Mono."""
    if stats and all(k in stats for k in _LOUDNORM_REQUIRED_KEYS):
        af = (
            f"loudnorm=I={target_lufs}:TP={true_peak}:LRA={lra}"
            f":measured_I={stats['input_i']}"
            f":measured_TP={stats['input_tp']}"
            f":measured_LRA={stats['input_lra']}"
            f":measured_thresh={stats['input_thresh']}"
            f":offset={stats['target_offset']}"
            f":linear=true"
        )
    else:
        af = f"loudnorm=I={target_lufs}:TP={true_peak}:LRA={lra}"

    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(in_wav),
        "-af",
        af,
        "-ar",
        str(sample_rate),
        "-ac",
        str(CHANNELS),
        "-c:a",
        "pcm_s16le",
        str(out_wav),
    ]


def normalize_loudness(
    in_wav: Path,
    out_wav: Path,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak: float = DEFAULT_TRUE_PEAK,
    lra: float = DEFAULT_LRA,
    sample_rate: int = SAMPLE_RATE,
) -> Dict[str, Any]:
    """Apply 2-pass FFmpeg EBU R128 loudnorm and write 24 kHz 16-bit PCM Mono WAV."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    p1 = subprocess.run(
        build_loudnorm_pass1_cmd(in_wav, target_lufs=target_lufs, true_peak=true_peak, lra=lra),
        text=True,
        capture_output=True,
        check=True,
    )
    stats = parse_loudnorm_stats(p1.stderr)
    p2_cmd = build_loudnorm_pass2_cmd(
        in_wav,
        out_wav,
        stats=stats,
        target_lufs=target_lufs,
        true_peak=true_peak,
        lra=lra,
        sample_rate=sample_rate,
    )
    subprocess.run(p2_cmd, text=True, capture_output=True, check=True)
    if not out_wav.is_file() or out_wav.stat().st_size == 0:
        raise RuntimeError("loudnorm produced empty output wav")
    return {
        "mode": "two_pass_linear" if stats else "single_pass_fallback",
        "target_lufs": target_lufs,
        "true_peak": true_peak,
        "lra": lra,
        "measured": stats or {},
    }


# ---------- OmniVoice Synthesis ----------

def _to_mono_float32(raw_audio: Any, np_mod: Any) -> Any:
    if hasattr(raw_audio, "detach"):
        raw_audio = raw_audio.detach().cpu().numpy()
    arr = np_mod.asarray(raw_audio, dtype=np_mod.float32)
    if arr.ndim > 1:
        axis = 0 if arr.shape[0] < arr.shape[-1] else -1
        arr = arr.mean(axis=axis)
    return arr.reshape(-1)


def synthesize_segments(
    segments: List[Dict[str, Any]],
    voice_ref_wav: Path,
    voice_ref_txt: str,
    lang: str,
    speed: float,
    num_step: int,
    max_chars: int,
    pause_ms: int,
    subchunk_pause_ms: int,
    model_id: str,
    target_lufs: float,
    true_peak: float,
    lra: float,
    out_wav: Path,
    chunks_dir: Optional[Path] = None,
    opsec_silent: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Synthesize all segments with k2-fsa/OmniVoice, write normalized WAV, return (timings, meta)."""
    import numpy as np
    import soundfile as sf
    import torch
    from omnivoice import OmniVoice

    if not voice_ref_wav.is_file():
        raise FileNotFoundError(f"Voice reference WAV not found: {voice_ref_wav}")

    torch.set_num_threads(max(1, torch.get_num_threads()))

    t0 = time.time()
    model = OmniVoice.from_pretrained(
        model_id,
        device_map="cpu",
        dtype=torch.float32,
        asr_device="cpu",
    )
    t_load = time.time() - t0

    t1 = time.time()
    prompt = model.create_voice_clone_prompt(
        ref_audio=str(voice_ref_wav),
        ref_text=voice_ref_txt.strip() or None,
    )
    t_prompt = time.time() - t1

    sub_pause = np.zeros(int(round(SAMPLE_RATE * max(0, subchunk_pause_ms) / 1000.0)), dtype=np.float32)
    segment_audios: List[Any] = []
    sample_counts: List[int] = []
    per_segment_meta: List[Dict[str, Any]] = []

    if chunks_dir:
        chunks_dir.mkdir(parents=True, exist_ok=True)

    t2 = time.time()
    for idx, seg in enumerate(segments, 1):
        seg_id = str(seg["id"])
        subchunks = split_text(seg["text"], max_chars=max_chars)
        if not subchunks:
            raise ValueError(f"Segment {seg_id!r} produced zero synthesis chunks")

        t_seg = time.time()
        sub_pieces: List[Any] = []
        for sub_text in subchunks:
            raw_out = model.generate(
                text=sub_text,
                language=lang or None,
                voice_clone_prompt=prompt,
                speed=speed,
                num_step=num_step,
            )[0]
            mono = _to_mono_float32(raw_out, np)
            if sub_pieces and len(sub_pause) > 0:
                sub_pieces.append(sub_pause)
            sub_pieces.append(mono)

        seg_wav = np.concatenate(sub_pieces) if len(sub_pieces) > 1 else sub_pieces[0]
        dt = time.time() - t_seg
        n_samples = int(len(seg_wav))
        segment_audios.append(seg_wav)
        sample_counts.append(n_samples)

        per_segment_meta.append(
            {
                "index": idx - 1,
                "id": seg_id,
                "chars": len(seg["text"]),
                "subchunks": len(subchunks),
                "audio_s": round(n_samples / SAMPLE_RATE, 3),
                "gen_s": round(dt, 2),
            }
        )

        if chunks_dir:
            safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", seg_id).strip("_") or f"seg_{idx:02d}"
            pk = float(np.max(np.abs(seg_wav))) if n_samples else 0.0
            clipped = (seg_wav / pk * 0.95) if pk > 0.95 else seg_wav
            sf.write(str(chunks_dir / f"{idx:02d}_{safe_id}.wav"), clipped, SAMPLE_RATE, subtype="PCM_16")

        # OPSEC-silent progress line (never prints narration text; omits custom seg_id when opsec_silent=True).
        if opsec_silent:
            print(
                f"[{idx}/{len(segments)}] chars={len(seg['text'])} "
                f"subchunks={len(subchunks)} audio_s={n_samples / SAMPLE_RATE:.2f} gen_s={dt:.1f}",
                flush=True,
            )
        else:
            print(
                f"[{idx}/{len(segments)}] id={seg_id} chars={len(seg['text'])} "
                f"subchunks={len(subchunks)} audio_s={n_samples / SAMPLE_RATE:.2f} gen_s={dt:.1f}",
                flush=True,
            )

    t_gen = time.time() - t2

    timings = compute_segment_timings(
        segments=segments,
        sample_counts=sample_counts,
        sample_rate=SAMPLE_RATE,
        default_pause_ms=pause_ms,
    )

    pieces: List[Any] = []
    for seg_wav, entry in zip(segment_audios, timings["segments"]):
        pieces.append(seg_wav)
        p_samples = int(entry["pause_samples"])
        if p_samples > 0:
            pieces.append(np.zeros(p_samples, dtype=np.float32))

    full_wav = np.concatenate(pieces) if len(pieces) > 1 else pieces[0]
    peak = float(np.max(np.abs(full_wav))) if len(full_wav) else 0.0
    if peak > 0.99:
        full_wav = full_wav / peak * 0.99

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="omnivoice_") as td:
        raw_wav = Path(td) / "raw_concat.wav"
        sf.write(str(raw_wav), full_wav, SAMPLE_RATE, subtype="FLOAT")

        # Release model/audio memory prior to invoking FFmpeg loudnorm.
        del pieces, segment_audios, full_wav, prompt, model
        gc.collect()

        loudnorm_info = normalize_loudness(
            raw_wav,
            out_wav,
            target_lufs=target_lufs,
            true_peak=true_peak,
            lra=lra,
            sample_rate=SAMPLE_RATE,
        )

    dur = float(timings["total_duration_sec"])
    meta = {
        "engine": "omnivoice",
        "model": model_id,
        "device": "cpu",
        "lang": lang,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "speed": speed,
        "num_step": num_step,
        "pause_ms": pause_ms,
        "target_lufs": target_lufs,
        "segment_count": len(segments),
        "total_chars": sum(len(s["text"]) for s in segments),
        "audio_duration_sec": round(dur, 3),
        "load_s": round(t_load, 2),
        "prompt_s": round(t_prompt, 2),
        "generate_s": round(t_gen, 2),
        "rtf": round(t_gen / dur, 3) if dur > 0 else None,
        "loudnorm": loudnorm_info,
        "per_segment": per_segment_meta,
    }
    return timings, meta


# ---------- Guard Error Redaction (OPSEC) ----------

_GUARD_SEG_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\s*")
_GUARD_CODE_RE = re.compile(r"^([a-z][a-z0-9_]*)\s*:")


def extract_guard_error_codes(errors: List[str]) -> List[str]:
    """Extract deduplicated rule codes from vn_tts_guard error strings without leaking script tokens."""
    codes: List[str] = []
    for err in errors:
        body = _GUARD_SEG_PREFIX_RE.sub("", str(err or "").strip())
        m = _GUARD_CODE_RE.match(body)
        code = m.group(1) if m else "vn_tts_violation"
        if code not in codes:
            codes.append(code)
    return codes


def format_guard_failure(guard_res: Dict[str, Any], opsec_silent: bool = False) -> str:
    """Format VN TTS guard failures either verbosely (local CLI) or redacted (public CI)."""
    errors = list(guard_res.get("errors") or [])
    if not opsec_silent:
        return "\n".join(f"VN_TTS_GUARD_FAIL: {err}" for err in errors)

    failing_segs = set()
    for err in errors:
        m = _GUARD_SEG_PREFIX_RE.match(str(err or "").strip())
        if m:
            failing_segs.add(m.group(1))
    seg_count = int(guard_res.get("segment_count") or 0)
    codes = extract_guard_error_codes(errors)
    codes_str = ",".join(codes) if codes else "vn_tts_violation"
    return (
        f"VN_TTS_GUARD_FAIL: segments={seg_count} failing_segments={len(failing_segs)} "
        f"errors={len(errors)} codes={codes_str}"
    )


# ---------- CLI Entrypoint ----------

def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Stateless 24 kHz PCM Mono OmniVoice TTS runner (0% gTTS)"
    )
    ap.add_argument("--voice-ref-wav", default="", help="Path to 24 kHz reference voice WAV")
    ap.add_argument(
        "--voice-ref-txt",
        default="",
        help="Optional path to reference transcript .txt file or inline transcript string",
    )
    ap.add_argument("--lang", choices=["vi", "en"], default="vi", help="Narration language")
    ap.add_argument(
        "--script-file",
        required=True,
        help="Path to plain-text script or JSON list of {id, text} segments",
    )
    ap.add_argument("--speed", type=float, default=1.0, help="Speech rate multiplier")
    ap.add_argument("--num-step", type=int, default=32, help="OmniVoice diffusion steps")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="Max chars per synthesis chunk")
    ap.add_argument("--pause-ms", type=int, default=DEFAULT_PAUSE_MS, help="Silence gap between segments (ms)")
    ap.add_argument(
        "--subchunk-pause-ms",
        type=int,
        default=DEFAULT_SUBCHUNK_PAUSE_MS,
        help="Silence gap between sub-chunks inside one segment (ms)",
    )
    ap.add_argument("--target-lufs", type=float, default=DEFAULT_TARGET_LUFS, help="Target EBU R128 loudness (LUFS)")
    ap.add_argument("--true-peak", type=float, default=DEFAULT_TRUE_PEAK, help="True peak ceiling (dBTP)")
    ap.add_argument("--lra", type=float, default=DEFAULT_LRA, help="Loudness range target (LU)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="HuggingFace model ID")
    ap.add_argument(
        "--enforce-vn-guard",
        action="store_true",
        help="Enforce strict vn_tts_guard checks when --lang=vi (fails fast on violations)",
    )
    ap.add_argument(
        "--auto-normalize-vn",
        action="store_true",
        help="Auto-normalize Vietnamese segments before guard check when --lang=vi",
    )
    ap.add_argument(
        "--opsec-silent",
        "--redact-guard-errors",
        dest="opsec_silent",
        action="store_true",
        help="Redact raw script tokens and segment IDs from stdout/stderr (for public CI logs)",
    )
    ap.add_argument("--out-wav", required=True, help="Output path for 24 kHz 16-bit PCM Mono WAV")
    ap.add_argument("--out-timings", default="", help="Output path for per-segment timings JSON")
    ap.add_argument("--out-meta", default="", help="Optional output path for synthesis metadata JSON")
    ap.add_argument("--chunks-dir", default="", help="Optional directory to save individual segment WAVs")
    ap.add_argument("--one-per-line", action="store_true", help="Treat each non-empty line of plain text as one segment")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate script, run guard, and emit estimated timings without loading OmniVoice or running FFmpeg",
    )
    return ap


def main(argv: Optional[List[str]] = None) -> None:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    script_path = Path(args.script_file)
    if not script_path.is_file():
        print(f"ERROR: script file not found: {script_path}", file=sys.stderr)
        sys.exit(2)

    try:
        segments = load_script_segments(
            script_path,
            max_chars=args.max_chars,
            one_per_line=args.one_per_line,
        )
    except ValueError:
        if args.opsec_silent:
            print("ERROR: invalid_script_input", file=sys.stderr)
            sys.exit(2)
        raise

    if args.lang == "vi" and args.auto_normalize_vn:
        segments = [{**seg, "text": normalize_vn_tts(seg["text"])} for seg in segments]

    if args.enforce_vn_guard and args.lang == "vi":
        guard_res = check_segments(segments)
        if not guard_res["pass"]:
            print(format_guard_failure(guard_res, opsec_silent=args.opsec_silent), file=sys.stderr)
            sys.exit(1)

    if args.dry_run:
        est_samples = estimate_dry_run_sample_counts(segments, lang=args.lang, speed=args.speed)
        timings = compute_segment_timings(
            segments=segments,
            sample_counts=est_samples,
            sample_rate=SAMPLE_RATE,
            default_pause_ms=args.pause_ms,
        )
        timings["dry_run"] = True
        if args.out_timings:
            tp = Path(args.out_timings)
            tp.parent.mkdir(parents=True, exist_ok=True)
            tp.write_text(json.dumps(timings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary = {
            "dry_run": True,
            "lang": args.lang,
            "segment_count": timings["segment_count"],
            "estimated_duration_sec": timings["total_duration_sec"],
            "target_lufs": args.target_lufs,
            "vn_guard_checked": bool(args.enforce_vn_guard and args.lang == "vi"),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return

    if not args.voice_ref_wav:
        ap.error("--voice-ref-wav is required unless --dry-run is set")

    ref_wav = Path(args.voice_ref_wav)
    ref_txt = resolve_ref_text(args.voice_ref_txt)
    out_wav = Path(args.out_wav)
    chunks_dir = Path(args.chunks_dir) if args.chunks_dir else None

    timings, meta = synthesize_segments(
        segments=segments,
        voice_ref_wav=ref_wav,
        voice_ref_txt=ref_txt,
        lang=args.lang,
        speed=args.speed,
        num_step=args.num_step,
        max_chars=args.max_chars,
        pause_ms=args.pause_ms,
        subchunk_pause_ms=args.subchunk_pause_ms,
        model_id=args.model,
        target_lufs=args.target_lufs,
        true_peak=args.true_peak,
        lra=args.lra,
        out_wav=out_wav,
        chunks_dir=chunks_dir,
        opsec_silent=args.opsec_silent,
    )

    if args.out_timings:
        tp = Path(args.out_timings)
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(json.dumps(timings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.out_meta:
        mp = Path(args.out_meta)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {k: v for k, v in meta.items() if k != "per_segment"},
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
