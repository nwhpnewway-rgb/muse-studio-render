#!/usr/bin/env python3
"""Master Film Stitcher: I2V scenes + per-scene/film-wide OmniVoice WAV + ASS/HyperFrames overlays + -14 LUFS BGM ducking + QA gate."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
VALID_NARRATION_MODES = ("replace", "mix_ambient", "native")
OVERLAY_DISABLED_MODES = {"none", "off", "false", "0", "disabled"}


def overlays_enabled(overlay_mode: Any) -> bool:
    if isinstance(overlay_mode, dict):
        raw = overlay_mode.get("overlay_mode")
    else:
        raw = overlay_mode
    mode = str(raw if raw is not None else "lower_third").strip().lower()
    return mode not in OVERLAY_DISABLED_MODES


def run(cmd: list[str], capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=capture, check=check)


def ffprobe_info(path: Path) -> dict[str, Any]:
    p = run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture=True,
    )
    data = json.loads(p.stdout or "{}")
    streams = data.get("streams", [])
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not vs:
        raise RuntimeError("invalid_video_stream")
    dur = float(vs.get("duration") or (data.get("format") or {}).get("duration") or 0.0)
    if dur <= 0.1:
        raise RuntimeError("invalid_duration")
    return {
        "width": int(vs.get("width") or 0),
        "height": int(vs.get("height") or 0),
        "codec": vs.get("codec_name", ""),
        "pix_fmt": vs.get("pix_fmt", ""),
        "fps": vs.get("avg_frame_rate", ""),
        "duration": dur,
        "has_audio": bool(aus),
        "audio_codec": (aus or {}).get("codec_name", ""),
        "sample_rate": (aus or {}).get("sample_rate", ""),
        "channels": int((aus or {}).get("channels") or 0),
        "size_bytes": path.stat().st_size,
    }


def ffprobe_audio_duration(path: Path) -> float:
    p = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture=True,
    )
    dur = float((p.stdout or "0").strip() or 0.0)
    if dur <= 0.05:
        raise RuntimeError("invalid_audio_duration")
    return dur


def safe_slug(text: str, max_len: int = 48) -> str:
    s = unicodedata.normalize("NFD", str(text or "out"))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "D")
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")
    return s[:max_len] or "out"


def ass_escape(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(text or "")).replace("\\", "／").replace("{", "").replace("}", "").strip()


def wrap_caption(text: str, max_chars: int = 34) -> str:
    words = ass_escape(text).split()
    lines = [""]
    for w in words:
        if lines[-1] and len(lines[-1]) + 1 + len(w) > max_chars:
            lines.append(w)
        else:
            lines[-1] = (lines[-1] + " " + w).strip()
    return r"\N".join(lines[:3])


def ass_ts(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    return f"{cs // 360000}:{(cs // 6000) % 60:02d}:{(cs // 100) % 60:02d}.{cs % 100:02d}"


def build_ass(ratio: str, scenes: list[dict[str, Any]], durations: list[float]) -> tuple[str, int, int]:
    if ratio == "16:9":
        w, h, fsize, max_ch = 1920, 1080, 46, 58
    elif ratio == "1:1":
        w, h, fsize, max_ch = 1080, 1080, 42, 36
    else:
        w, h, fsize, max_ch = 1080, 1920, 44, 32

    pos_y = int(round(h * 0.74))
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {w}",
        f"PlayResY: {h}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Caption,Noto Sans,{fsize},&H00FFFFFF,&H000000FF,&H00181818,&H96000000,1,0,0,0,100,100,0,0,3,12,0,8,64,64,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    cur = 0.0
    for sc, dur in zip(scenes, durations):
        txt = (sc.get("overlay") or "").strip()
        if txt and dur > 0.4:
            st = cur + 0.15
            en = max(st + 0.25, cur + dur - 0.15)
            lines.append(
                f"Dialogue: 0,{ass_ts(st)},{ass_ts(en)},Caption,,0,0,0,,{{\\pos({w // 2},{pos_y})\\fad(180,180)}}{wrap_caption(txt, max_ch)}"
            )
        cur += dur
    return "\n".join(lines) + "\n", w, h


def can_stream_copy(
    infos: list[dict[str, Any]],
    scenes: list[dict[str, Any]],
    bgm_path: Path | None,
    narration_path: Path | None = None,
    scene_voices: list[Path | None] | None = None,
    overlay_video_path: Path | None = None,
    overlay_mode: str = "lower_third",
) -> bool:
    has_text_overlays = overlays_enabled(overlay_mode) and any((sc.get("overlay") or "").strip() for sc in scenes)
    if (
        bgm_path is not None
        or narration_path is not None
        or overlay_video_path is not None
        or any(v is not None for v in (scene_voices or []))
        or has_text_overlays
        or any(sc.get("duration_sec") is not None for sc in scenes)
        or not infos
    ):
        return False
    ref = infos[0]
    for info in infos[1:]:
        for k in ("codec", "width", "height", "pix_fmt", "fps", "has_audio", "audio_codec", "sample_rate", "channels"):
            if info.get(k) != ref.get(k):
                return False
    return True


def build_master_audio_filter(
    duration: float,
    *,
    has_narration: bool,
    narration_mode: str = "replace",
    has_scene_audio: bool = False,
    has_bgm: bool = False,
    bgm_volume: float = 0.15,
    ambient_volume: float = 0.28,
) -> tuple[str, int, int]:
    """Build FFmpeg filter_complex yielding [mix_a] for broadcast -14 LUFS mastering.

    Input indices:
      - 0: stitched base video (with scene audio or stereo silence)
      - nar_idx (1 if has_narration else -1): film-wide OmniVoice WAV
      - bgm_idx (next index if has_bgm else -1): looped BGM track
    """
    mode = str(narration_mode or "replace").strip().lower()
    if mode not in VALID_NARRATION_MODES:
        raise ValueError(f"invalid_narration_mode:{mode}")
    effective_mode = "replace" if mode == "native" else mode

    dur = max(0.5, float(duration))
    fade_out_st = max(0.0, dur - 1.5)
    bgm_vol = max(0.04, min(0.5, float(bgm_volume)))
    amb_vol = max(0.05, min(0.8, float(ambient_volume)))

    next_idx = 1
    nar_idx = -1
    bgm_idx = -1
    if has_narration:
        nar_idx = next_idx
        next_idx += 1
    if has_bgm:
        bgm_idx = next_idx

    parts: list[str] = []
    if has_narration:
        if effective_mode == "mix_ambient" and has_scene_audio:
            parts.append(
                f"[{nar_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
                f"asplit=2[nar_mix][nar_sc]"
            )
            parts.append(
                f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,volume={amb_vol:.3f}[amb_pre]"
            )
            parts.append(
                "[amb_pre][nar_sc]sidechaincompress=threshold=0.02:ratio=3:attack=25:release=300[amb_duck]"
            )
            parts.append("[nar_mix][amb_duck]amix=inputs=2:duration=first:normalize=0,asetpts=PTS-STARTPTS[prim_a]")
        else:
            parts.append(
                f"[{nar_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[prim_a]"
            )
    else:
        parts.append(
            f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[prim_a]"
        )

    has_primary_signal = has_narration or has_scene_audio
    if has_bgm and has_primary_signal:
        parts.append(
            "[prim_a]loudnorm=I=-14:TP=-1.5:LRA=9,"
            "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS,"
            "asplit=2[v_mix][v_sc]"
        )
        parts.append(
            f"[{bgm_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=1.0,"
            f"afade=t=out:st={fade_out_st:.3f}:d=1.5,volume={bgm_vol:.3f}[bgm_pre]"
        )
        parts.append(
            "[bgm_pre][v_sc]sidechaincompress=threshold=0.02:ratio=4:attack=25:release=350[bgm_duck]"
        )
        parts.append("[v_mix][bgm_duck]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[mix_a]")
    elif has_bgm:
        parts.append(
            f"[{bgm_idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"atrim=0:{dur:.3f},afade=t=in:st=0:d=1.0,"
            f"afade=t=out:st={fade_out_st:.3f}:d=1.5[mix_a]"
        )
    else:
        parts.append("[prim_a]anull[mix_a]")

    return ";".join(parts), nar_idx, bgm_idx


def _parse_loudnorm_json(stderr_text: str) -> dict[str, str] | None:
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr_text or "", re.DOTALL)
    if not matches:
        return None
    try:
        return json.loads(matches[-1])
    except json.JSONDecodeError:
        return None


def master_audio_two_pass_lufs(
    premix_wav: Path,
    mastered_wav: Path,
    *,
    target_i: float = -14.0,
    target_tp: float = -1.5,
    target_lra: float = 9.0,
) -> bool:
    """Two-pass linear EBU R128 loudnorm targeting -14 LUFS broadcast spec."""
    probe = run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(premix_wav),
            "-af",
            f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json",
            "-f",
            "null",
            "-",
        ],
        capture=True,
        check=False,
    )
    stats = _parse_loudnorm_json(probe.stderr or "")
    if not stats:
        shutil.copy2(premix_wav, mastered_wav)
        return False

    try:
        input_i = float(stats.get("input_i", "-inf"))
    except ValueError:
        input_i = float("-inf")
    if not math.isfinite(input_i) or input_i < -65.0:
        shutil.copy2(premix_wav, mastered_wav)
        return False

    ln_filter = (
        f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:"
        f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
        f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
        f"offset={stats['target_offset']}:linear=true:print_format=summary,"
        f"alimiter=limit=0.95"
    )
    run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(premix_wav),
            "-af",
            ln_filter,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(mastered_wav),
        ]
    )
    return True


def run_qa_video_check(
    video_path: Path,
    qa_out: Path,
    *,
    width: int = 0,
    height: int = 0,
    fps: float = 0.0,
    duration: float = 0.0,
    require_audio: bool = False,
    check_lufs: bool = False,
) -> dict[str, Any]:
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "qa.py"),
        "video",
        str(video_path),
        "--out",
        str(qa_out),
    ]
    if width:
        cmd += ["--width", str(width)]
    if height:
        cmd += ["--height", str(height)]
    if fps:
        cmd += ["--fps", f"{fps:g}"]
    if duration:
        cmd += ["--duration", f"{duration:.3f}", "--duration-tol", "1.5"]
    if require_audio:
        cmd.append("--require-audio")
    if check_lufs:
        cmd += ["--lufs", "-14", "--lufs-tol", "1.5"]

    proc = run(cmd, capture=True, check=False)
    res = json.loads(qa_out.read_text(encoding="utf-8")) if qa_out.is_file() else {"pass": False, "errors": ["qa_missing"]}
    if proc.returncode != 0 or not res.get("pass"):
        raise RuntimeError("qa_gate_failed:" + ",".join(res.get("errors") or ["unknown"]))
    return res


def stitch_film(
    spec: dict[str, Any],
    work_dir: Path,
    local_clips: list[Path],
    bgm_path: Path | None = None,
    *,
    scene_voices: list[Path | None] | None = None,
    narration_path: Path | None = None,
    overlay_video_path: Path | None = None,
    run_qa: bool = True,
) -> dict[str, Any]:
    scenes = spec.get("scenes") or []
    ratio = spec.get("ratio") or "9:16"
    film_id = str(spec.get("film_id") or "JOB")
    title = str(spec.get("title") or film_id)
    bgm_vol = max(0.04, min(0.5, float(spec.get("bgm_volume") if spec.get("bgm_volume") is not None else 0.15)))
    ambient_vol = max(0.05, min(0.8, float(spec.get("ambient_volume") if spec.get("ambient_volume") is not None else 0.28)))
    narration_mode = str(spec.get("narration_mode") or "replace").strip().lower()
    if narration_mode not in VALID_NARRATION_MODES:
        raise ValueError(f"invalid_narration_mode:{narration_mode}")
    overlay_mode = str(spec.get("overlay_mode") if spec.get("overlay_mode") is not None else "lower_third").strip().lower()

    if len(local_clips) != len(scenes) or not local_clips:
        raise RuntimeError("clip_count_mismatch")

    voices: list[Path | None] = list(scene_voices) if scene_voices is not None else [None] * len(scenes)
    if len(voices) != len(scenes):
        raise RuntimeError("scene_voice_count_mismatch")

    infos = [ffprobe_info(p) for p in local_clips]
    out_name = f"FINAL_{safe_slug(title)}_{film_id[-4:]}.mp4"
    out_mp4 = work_dir / out_name
    lufs_mastered = False
    target_w = infos[0]["width"]
    target_h = infos[0]["height"]
    target_fps = 0.0

    if can_stream_copy(infos, scenes, bgm_path, narration_path, voices, overlay_video_path, overlay_mode=overlay_mode):
        durations = [i["duration"] for i in infos]
        total_dur = sum(durations)
        concat_txt = work_dir / "concat.txt"
        concat_txt.write_text(
            "\n".join(
                f"file '{str(p.resolve()).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
                for p in local_clips
            )
            + "\n",
            encoding="utf-8",
        )
        run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
        )
        mode = "stream-copy"
    else:
        _, target_w, target_h = build_ass(ratio, scenes, [i["duration"] for i in infos])
        target_fps = 30.0
        norm_clips: list[Path] = []
        norm_durations: list[float] = []
        has_real_scene_audio = False

        for idx, (clip, info, sc, sc_voice) in enumerate(zip(local_clips, infos, scenes, voices)):
            n_out = work_dir / f"norm_{idx:02d}.mp4"
            explicit_dur = float(sc["duration_sec"]) if sc.get("duration_sec") is not None else 0.0
            target_dur = explicit_dur if explicit_dur > 0.1 else info["duration"]

            if sc_voice and sc_voice.is_file():
                v_dur = ffprobe_audio_duration(sc_voice)
                if explicit_dur <= 0.1 and v_dur > target_dur:
                    target_dur = round(v_dur + 0.15, 3)

            vf = (
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p"
            )
            if target_dur > info["duration"] + 0.04:
                pad_dur = round(target_dur - info["duration"] + 0.1, 3)
                vf += f",tpad=stop_mode=clone:stop_duration={pad_dur:.3f}"

            if sc_voice and sc_voice.is_file():
                has_real_scene_audio = True
                if narration_mode == "mix_ambient" and info["has_audio"]:
                    af_scene = (
                        f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                        f"apad=whole_dur={target_dur:.3f},atrim=0:{target_dur:.3f},asetpts=PTS-STARTPTS,"
                        f"loudnorm=I=-14:TP=-1.5:LRA=9,"
                        f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS,"
                        f"asplit=2[sv_mix][sv_sc];"
                        f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                        f"apad=whole_dur={target_dur:.3f},atrim=0:{target_dur:.3f},asetpts=PTS-STARTPTS,volume={ambient_vol:.3f}[sa_pre];"
                        f"[sa_pre][sv_sc]sidechaincompress=threshold=0.02:ratio=3:attack=25:release=300[sa_duck];"
                        f"[sv_mix][sa_duck]amix=inputs=2:duration=first:normalize=0[sa_out]"
                    )
                    run(
                        [
                            "ffmpeg",
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-i",
                            str(clip),
                            "-i",
                            str(sc_voice),
                            "-filter_complex",
                            f"[0:v]{vf}[sv_out];{af_scene}",
                            "-map",
                            "[sv_out]",
                            "-map",
                            "[sa_out]",
                            "-t",
                            f"{target_dur:.3f}",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "fast",
                            "-crf",
                            "17",
                            "-pix_fmt",
                            "yuv420p",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "192k",
                            "-ar",
                            "48000",
                            "-ac",
                            "2",
                            str(n_out),
                        ]
                    )
                else:
                    run(
                        [
                            "ffmpeg",
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-i",
                            str(clip),
                            "-i",
                            str(sc_voice),
                            "-map",
                            "0:v:0",
                            "-map",
                            "1:a:0",
                            "-vf",
                            vf,
                            "-af",
                            f"aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={target_dur:.3f},atrim=0:{target_dur:.3f}",
                            "-t",
                            f"{target_dur:.3f}",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "fast",
                            "-crf",
                            "17",
                            "-pix_fmt",
                            "yuv420p",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "192k",
                            "-ar",
                            "48000",
                            "-ac",
                            "2",
                            str(n_out),
                        ]
                    )
            elif info["has_audio"]:
                has_real_scene_audio = True
                run(
                    [
                        "ffmpeg",
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(clip),
                        "-vf",
                        vf,
                        "-af",
                        f"aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={target_dur:.3f},atrim=0:{target_dur:.3f}",
                        "-t",
                        f"{target_dur:.3f}",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "17",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        str(n_out),
                    ]
                )
            else:
                run(
                    [
                        "ffmpeg",
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(clip),
                        "-f",
                        "lavfi",
                        "-t",
                        f"{target_dur:.3f}",
                        "-i",
                        "anullsrc=channel_layout=stereo:sample_rate=48000",
                        "-map",
                        "0:v:0",
                        "-map",
                        "1:a:0",
                        "-vf",
                        vf,
                        "-t",
                        f"{target_dur:.3f}",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "17",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        "-shortest",
                        str(n_out),
                    ]
                )
            norm_clips.append(n_out)
            norm_durations.append(target_dur)

        concat_txt = work_dir / "norm_concat.txt"
        concat_txt.write_text("\n".join(f"file '{str(p.resolve())}'" for p in norm_clips) + "\n", encoding="utf-8")
        merged_mp4 = work_dir / "merged_base.mp4"
        run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c",
                "copy",
                str(merged_mp4),
            ]
        )

        merged_info = ffprobe_info(merged_mp4)
        master_dur = merged_info["duration"]
        tail_hold_sec = 0.0

        has_narration = bool(narration_path and narration_path.is_file())
        if has_narration and narration_path is not None:
            nar_dur = ffprobe_audio_duration(narration_path)
            if nar_dur > master_dur + 0.15 and bool(spec.get("fit_video_to_narration", True)):
                target_master = round(nar_dur + 0.35, 3)
                tail_hold_sec = round(target_master - master_dur, 3)
                master_dur = target_master

        total_dur = master_dur

        has_bgm = bool(bgm_path and bgm_path.is_file())
        premix_wav = work_dir / "audio_premix.wav"
        mastered_wav = work_dir / "audio_master.wav"
        af_complex, _, _ = build_master_audio_filter(
            master_dur,
            has_narration=has_narration,
            narration_mode=narration_mode,
            has_scene_audio=has_real_scene_audio,
            has_bgm=has_bgm,
            bgm_volume=bgm_vol,
            ambient_volume=ambient_vol,
        )
        audio_cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(merged_mp4)]
        if has_narration and narration_path is not None:
            audio_cmd += ["-i", str(narration_path)]
        if has_bgm and bgm_path is not None:
            audio_cmd += ["-stream_loop", "-1", "-i", str(bgm_path)]
        audio_cmd += [
            "-filter_complex",
            af_complex,
            "-map",
            "[mix_a]",
            "-t",
            f"{master_dur:.3f}",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(premix_wav),
        ]
        run(audio_cmd)

        lufs_mastered = master_audio_two_pass_lufs(premix_wav, mastered_wav)

        has_overlay_text = overlays_enabled(overlay_mode) and any((sc.get("overlay") or "").strip() for sc in scenes)
        ass_file = work_dir / "captions.ass"
        if has_overlay_text:
            ass_text, _, _ = build_ass(ratio, scenes, norm_durations)
            ass_file.write_text(ass_text, encoding="utf-8")

        has_overlay_video = bool(overlay_video_path and overlay_video_path.is_file())
        v_cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(merged_mp4), "-i", str(mastered_wav)]
        if has_overlay_video and overlay_video_path is not None:
            v_cmd += ["-i", str(overlay_video_path)]

        v_chain: list[str] = []
        if tail_hold_sec > 0.02:
            v_chain.append(f"tpad=stop_mode=clone:stop_duration={tail_hold_sec + 0.1:.3f}")
        if has_overlay_text:
            esc_ass = str(ass_file.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
            v_chain.append(f"ass=filename='{esc_ass}'")

        if has_overlay_video:
            base_in = "[0:v]"
            if v_chain:
                fc = (
                    f"{base_in}{','.join(v_chain)}[v_base];"
                    f"[2:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                    f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=0x00000000[v_ov];"
                    f"[v_base][v_ov]overlay=0:0:shortest=0:eof_action=pass,format=yuv420p[out_v]"
                )
            else:
                fc = (
                    f"[2:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                    f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=0x00000000[v_ov];"
                    f"[0:v][v_ov]overlay=0:0:shortest=0:eof_action=pass,format=yuv420p[out_v]"
                )
            v_cmd += ["-filter_complex", fc, "-map", "[out_v]", "-map", "1:a:0"]
        else:
            v_cmd += ["-map", "0:v:0", "-map", "1:a:0"]
            if v_chain:
                v_cmd += ["-vf", ",".join(v_chain)]

        v_cmd += [
            "-t",
            f"{master_dur:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        run(v_cmd)
        mode = "normalize"

    final_info = ffprobe_info(out_mp4)
    qa_sheet: Path | None = work_dir / f"QA_{film_id}.jpg"
    sample_fps = max(0.2, 6.0 / max(1.0, final_info["duration"]))
    try:
        run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(out_mp4),
                "-vf",
                f"fps={sample_fps:.4f},scale=-2:360,tile=3x2",
                "-frames:v",
                "1",
                "-q:v",
                "3",
                str(qa_sheet),
            ]
        )
    except Exception:
        qa_sheet = None

    qa_report_path = work_dir / f"QA_REPORT_{film_id}.json"
    qa_res: dict[str, Any] = {"pass": True, "lufs": None}
    if run_qa:
        qa_res = run_qa_video_check(
            out_mp4,
            qa_report_path,
            width=target_w,
            height=target_h,
            fps=target_fps,
            duration=total_dur,
            require_audio=bool(final_info["has_audio"] or lufs_mastered),
            check_lufs=lufs_mastered,
        )

    report = {
        "film_id": film_id,
        "title": title,
        "mode": mode,
        "overlay_mode": overlay_mode,
        "narration_mode": narration_mode if narration_path else "",
        "has_narration": bool(narration_path and narration_path.is_file()),
        "has_bgm": bool(bgm_path and bgm_path.is_file()),
        "filename": out_name,
        "output_path": str(out_mp4),
        "qa_sheet_path": str(qa_sheet) if qa_sheet and qa_sheet.exists() else "",
        "qa_report_path": str(qa_report_path) if qa_report_path.exists() else "",
        "qa_pass": bool(qa_res.get("pass")),
        "lufs": qa_res.get("lufs"),
        "scene_count": len(local_clips),
        "expected_duration_sec": round(total_dur, 3),
        "duration_sec": round(final_info["duration"], 3),
        "width": final_info["width"],
        "height": final_info["height"],
        "has_audio": final_info["has_audio"],
        "size_bytes": final_info["size_bytes"],
    }
    (work_dir / f"REPORT_{film_id}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def lookup_drive_file_id(
    folder_id: str,
    filename: str,
    *,
    retries: int = 2,
    retry_delay: float = 2.0,
) -> str:
    """Resolve uploaded Drive file ID via drive.sh auto-detected remote with retry."""
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            p = run(["bash", "scripts/drive.sh", "lookup", folder_id, filename], capture=True, check=False)
            fid = (p.stdout or "").strip()
            if fid:
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    print(f"::add-mask::{fid}", flush=True)
                return fid
        except Exception:
            pass
        if attempt + 1 < attempts and retry_delay > 0:
            time.sleep(retry_delay)
    return ""


def lookup_rclone_file_id(_remote: str, folder_id: str, filename: str) -> str:
    """Backward-compatible alias delegating to drive.sh remote auto-detection."""
    return lookup_drive_file_id(folder_id, filename)


def build_callback_payload(
    report: dict[str, Any],
    *,
    run_url: str = "",
    status: str = "COMPLETED",
    error: str = "",
) -> dict[str, Any]:
    return {
        "film_id": str(report.get("film_id") or ""),
        "status": status,
        "final_file_id": str(report.get("final_file_id") or ""),
        "qa_sheet_file_id": str(report.get("qa_sheet_file_id") or ""),
        "filename": str(report.get("filename") or ""),
        "duration_sec": report.get("duration_sec", 0),
        "width": report.get("width", 0),
        "height": report.get("height", 0),
        "lufs": report.get("lufs"),
        "qa_pass": bool(report.get("qa_pass", status == "COMPLETED")),
        "run_url": run_url,
        "error": str(error or ""),
    }


def _safe_error_code(exc: Exception) -> str:
    msg = str(exc or "")
    for known in (
        "qa_gate_failed",
        "clip_count_mismatch",
        "scene_voice_count_mismatch",
        "invalid_narration_mode",
        "invalid_video_stream",
        "invalid_duration",
        "invalid_audio_duration",
    ):
        if known in msg:
            return known
    return "stitch_or_qa_failed"


def send_callback(callback_url: str, callback_secret: str, payload: dict[str, Any]) -> None:
    if not callback_url or not callback_secret:
        return
    body = dict(payload)
    body["action"] = "gha_stitch_done"
    body["callback_secret"] = callback_secret
    req = urllib.request.Request(
        callback_url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45):
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--work-dir", default="work_stitch")
    ap.add_argument("--local-only", action="store_true")
    ap.add_argument("--skip-qa", action="store_true")
    args = ap.parse_args()

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    film_id = str(spec.get("film_id") or "JOB")
    callback_url = str(spec.get("callback_url") or os.environ.get("MUSE_EXP_CALLBACK_URL") or "").strip()
    callback_secret = os.environ.get("MUSE_EXP_CALLBACK_SECRET", "")
    run_url = os.environ.get("GITHUB_RUN_URL", "")

    scenes = spec.get("scenes") or []
    local_clips: list[Path] = []
    scene_voices: list[Path | None] = []
    bgm_path: Path | None = None
    narration_path: Path | None = None
    overlay_video_path: Path | None = None

    try:
        if args.local_only:
            for sc in scenes:
                local_clips.append(Path(sc["local_path"]))
                scene_voices.append(Path(sc["voice_local_path"]) if sc.get("voice_local_path") else None)
            if spec.get("bgm_local_path"):
                bgm_path = Path(spec["bgm_local_path"])
            if spec.get("narration_local_path"):
                narration_path = Path(spec["narration_local_path"])
            if spec.get("overlay_video_local_path"):
                overlay_video_path = Path(spec["overlay_video_local_path"])
        else:
            for idx, sc in enumerate(scenes):
                dst = work_dir / f"in_scene_{idx + 1:02d}.mp4"
                run(["bash", "scripts/drive.sh", "fetch", sc["file_id"], str(dst)])
                local_clips.append(dst)
                if sc.get("voice_file_id"):
                    vdst = work_dir / f"in_voice_{idx + 1:02d}.wav"
                    run(["bash", "scripts/drive.sh", "fetch", sc["voice_file_id"], str(vdst)])
                    scene_voices.append(vdst)
                else:
                    scene_voices.append(None)
            if spec.get("bgm_file_id"):
                bgm_path = work_dir / "bgm_track.audio"
                run(["bash", "scripts/drive.sh", "fetch", spec["bgm_file_id"], str(bgm_path)])
            if spec.get("narration_file_id"):
                narration_path = work_dir / "narration.wav"
                run(["bash", "scripts/drive.sh", "fetch", spec["narration_file_id"], str(narration_path)])
            if spec.get("overlay_video_file_id"):
                overlay_video_path = work_dir / "overlay_video.webm"
                run(["bash", "scripts/drive.sh", "fetch", spec["overlay_video_file_id"], str(overlay_video_path)])

        report = stitch_film(
            spec,
            work_dir,
            local_clips,
            bgm_path,
            scene_voices=scene_voices,
            narration_path=narration_path,
            overlay_video_path=overlay_video_path,
            run_qa=not args.skip_qa,
        )

        if not args.local_only:
            target_folder_id = str(spec.get("target_folder_id") or os.environ.get("RESULTS_FOLDER_ID") or "").strip()
            if target_folder_id:
                env = dict(os.environ, RESULTS_FOLDER_ID=target_folder_id)
                upload_paths = [
                    Path(report["output_path"]),
                    work_dir / f"REPORT_{report['film_id']}.json",
                ]
                if report.get("qa_sheet_path") and Path(report["qa_sheet_path"]).exists():
                    upload_paths.append(Path(report["qa_sheet_path"]))
                if report.get("qa_report_path") and Path(report["qa_report_path"]).exists():
                    upload_paths.append(Path(report["qa_report_path"]))
                for fp in upload_paths:
                    if fp.exists():
                        subprocess.run(["bash", "scripts/drive.sh", "upload", str(fp), fp.name], env=env, check=True)
                report["final_file_id"] = lookup_drive_file_id(target_folder_id, report["filename"])
                if report.get("qa_sheet_path") and Path(report["qa_sheet_path"]).exists():
                    report["qa_sheet_file_id"] = lookup_drive_file_id(
                        target_folder_id, Path(report["qa_sheet_path"]).name
                    )

            send_callback(
                callback_url,
                callback_secret,
                build_callback_payload(report, run_url=run_url, status="COMPLETED", error=""),
            )
    except Exception as exc:
        if not args.local_only:
            try:
                send_callback(
                    callback_url,
                    callback_secret,
                    build_callback_payload(
                        {"film_id": film_id, "qa_pass": False},
                        run_url=run_url,
                        status="FAILED",
                        error=_safe_error_code(exc),
                    ),
                )
            except Exception:
                pass
        raise
    print("done", flush=True)


if __name__ == "__main__":
    main()
