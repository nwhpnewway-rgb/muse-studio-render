#!/usr/bin/env python3
"""Prepare, validate, render, audio-master (-14 LUFS), and QA-gate HyperFrames projects."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates" / "hyperframes"
VALID_TEMPLATES = ("clean_cinema", "kinetic_caption", "promo_card")
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

SAFE_SPEC_KEYS = {
    "kicker",
    "badge",
    "title",
    "subtitle",
    "lower_third_title",
    "lower_third_subtitle",
    "cta_label",
    "cta_detail",
    "highlights",
    "accent_color",
    "accent_ink",
    "caption_text",
    "cues",
    "duration",
    "fps",
    "ratio",
    "width",
    "height",
    "template",
    "template_id",
}

DATA_BLOCK_RE = re.compile(
    r"/\*__HF_DATA_START__\*/.*?/\*__HF_DATA_END__\*/",
    re.DOTALL,
)


def run_cmd(
    cmd: list[str],
    *,
    capture: bool = False,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    merged_env.setdefault("DO_NOT_TRACK", "1")
    if env:
        merged_env.update(env)
    return subprocess.run(cmd, text=True, capture_output=capture, check=check, env=merged_env)


def resolve_dimensions(spec: dict[str, Any]) -> tuple[int, int, str]:
    raw_w = int(spec.get("width") or 0)
    raw_h = int(spec.get("height") or 0)
    if raw_w > 0 and raw_h > 0:
        if raw_w > raw_h:
            aspect = "landscape"
        elif raw_w == raw_h:
            aspect = "square"
        else:
            aspect = "portrait"
        return raw_w, raw_h, aspect

    ratio = str(spec.get("ratio") or "9:16").strip()
    if ratio == "16:9":
        return 1920, 1080, "landscape"
    if ratio == "1:1":
        return 1080, 1080, "square"
    return 1080, 1920, "portrait"


def resolution_preset(width: int, height: int) -> str:
    if (width, height) == (1080, 1920):
        return "portrait"
    if (width, height) == (1920, 1080):
        return "landscape"
    if (width, height) == (1080, 1080):
        return "square"
    return ""


def probe_duration(path: Path) -> float:
    p = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture=True,
        check=True,
    )
    val = float((p.stdout or "0").strip() or 0.0)
    if val <= 0.05:
        raise RuntimeError("invalid_media_duration")
    return val


def _strip_sensitive_nested(val: Any) -> Any:
    if isinstance(val, dict):
        cleaned: dict[str, Any] = {}
        for k, v in val.items():
            kl = str(k).lower()
            if (
                kl == "file_id"
                or kl.endswith("_file_id")
                or kl.endswith("_folder_id")
                or kl.endswith("_secret")
                or kl.endswith("_token")
                or kl == "callback_url"
            ):
                continue
            cleaned[k] = _strip_sensitive_nested(v)
        return cleaned
    if isinstance(val, list):
        return [_strip_sensitive_nested(item) for item in val]
    return val


def sanitize_spec_for_html(spec: dict[str, Any]) -> dict[str, Any]:
    """Keep only visual composition properties and strip any Drive/secret fields recursively."""
    return {k: _strip_sensitive_nested(v) for k, v in spec.items() if k in SAFE_SPEC_KEYS}


def _distribute_words(text: str, start: float, speech_end: float) -> list[dict[str, Any]]:
    tokens = [tok for tok in re.split(r"\s+", str(text or "").strip()) if tok]
    if not tokens:
        return []
    span = max(0.15, speech_end - start)
    weights = [max(2, len(tok)) for tok in tokens]
    total_w = float(sum(weights))
    cursor = start
    words: list[dict[str, Any]] = []
    for idx, tok in enumerate(tokens):
        dur = (weights[idx] / total_w) * span
        st = round(cursor, 4)
        en = round(speech_end if idx == len(tokens) - 1 else cursor + dur, 4)
        cursor = en
        words.append({"text": tok, "start": st, "end": en})
    return words


def _group_words_into_cues(words: list[dict[str, Any]], max_words: int = 5) -> list[dict[str, Any]]:
    clean_words: list[dict[str, Any]] = []
    for item in words:
        txt = str(item.get("text") or item.get("word") or "").strip()
        if not txt:
            continue
        st = max(0.0, float(item.get("start") or 0.0))
        en = max(st + 0.06, float(item.get("end") or (st + 0.25)))
        clean_words.append({"text": txt, "start": round(st, 4), "end": round(en, 4)})
    if not clean_words:
        return []

    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for w in clean_words:
        if current:
            gap = w["start"] - current[-1]["end"]
            prev_ends_sentence = bool(re.search(r"[.?!…;:]$", current[-1]["text"]))
            if len(current) >= max_words or gap >= 0.18 or prev_ends_sentence:
                groups.append(current)
                current = []
        current.append(w)
    if current:
        groups.append(current)

    cues: list[dict[str, Any]] = []
    for idx, grp in enumerate(groups):
        st = grp[0]["start"]
        sp_end = grp[-1]["end"]
        next_st = groups[idx + 1][0]["start"] if idx + 1 < len(groups) else sp_end + 0.35
        en = max(sp_end + 0.05, min(sp_end + 0.45, next_st))
        cues.append(
            {
                "start": round(st, 4),
                "speech_end": round(sp_end, 4),
                "end": round(en, 4),
                "text": " ".join(w["text"] for w in grp),
                "words": grp,
            }
        )
    return cues


def normalize_timings(
    raw_timings: Any,
    spec: dict[str, Any],
    fallback_duration: float,
) -> dict[str, Any]:
    """Normalize timings.json or OmniVoice tts_meta.json into canonical cue blocks."""
    cues: list[dict[str, Any]] = []

    if isinstance(raw_timings, dict):
        if isinstance(raw_timings.get("cues"), list) and raw_timings["cues"]:
            for item in raw_timings["cues"]:
                if not isinstance(item, dict):
                    continue
                st = max(0.0, float(item.get("start") or 0.0))
                en = max(st + 0.2, float(item.get("end") or (st + 2.0)))
                sp = max(st + 0.15, min(en, float(item.get("speech_end") or item.get("speechEnd") or en)))
                txt = str(item.get("text") or "").strip()
                raw_w = item.get("words")
                words = (
                    [
                        {
                            "text": str(w.get("text") or w.get("word") or "").strip(),
                            "start": round(float(w.get("start") or st), 4),
                            "end": round(float(w.get("end") or sp), 4),
                        }
                        for w in raw_w
                        if isinstance(w, dict) and str(w.get("text") or w.get("word") or "").strip()
                    ]
                    if isinstance(raw_w, list) and raw_w
                    else _distribute_words(txt, st, sp)
                )
                if words:
                    cues.append(
                        {
                            "start": round(st, 4),
                            "speech_end": round(sp, 4),
                            "end": round(en, 4),
                            "text": txt or " ".join(w["text"] for w in words),
                            "words": words,
                        }
                    )
        elif isinstance(raw_timings.get("per_chunk"), list) and raw_timings["per_chunk"]:
            pause_s = max(0.0, float(raw_timings.get("pause_ms") or 220.0) / 1000.0)
            cursor = 0.0
            chunks = raw_timings["per_chunk"]
            for idx, ch in enumerate(chunks):
                if not isinstance(ch, dict):
                    continue
                audio_s = max(0.25, float(ch.get("audio_s") or ch.get("duration") or 1.5))
                txt = str(ch.get("text") or "").strip()
                st = round(cursor, 4)
                sp_end = round(cursor + audio_s, 4)
                en = round(sp_end + (pause_s if idx < len(chunks) - 1 else 0.4), 4)
                cursor = en
                words = _distribute_words(txt, st, sp_end)
                if words:
                    cues.append(
                        {
                            "start": st,
                            "speech_end": sp_end,
                            "end": en,
                            "text": txt,
                            "words": words,
                        }
                    )
        elif isinstance(raw_timings.get("words"), list) and raw_timings["words"]:
            cues = _group_words_into_cues(raw_timings["words"])
        elif isinstance(raw_timings.get("segments"), list) and raw_timings["segments"]:
            scenes_list = spec.get("scenes") if isinstance(spec.get("scenes"), list) else []
            raw_segs = [s for s in raw_timings["segments"] if isinstance(s, dict)]
            for idx, seg in enumerate(raw_segs):
                raw_st = seg.get("start_sec") if seg.get("start_sec") is not None else seg.get("start")
                st = max(0.0, float(raw_st if raw_st is not None else 0.0))

                raw_en = seg.get("end_sec") if seg.get("end_sec") is not None else seg.get("end")
                if raw_en is None:
                    raw_dur = seg.get("duration_sec") if seg.get("duration_sec") is not None else seg.get("duration")
                    raw_en = st + max(0.2, float(raw_dur if raw_dur is not None else 2.0))
                en_speech = max(st + 0.2, float(raw_en))

                raw_sp = seg.get("speech_end") if seg.get("speech_end") is not None else seg.get("speechEnd")
                sp = max(st + 0.15, float(raw_sp if raw_sp is not None else en_speech))

                pause_s = max(0.0, float(seg.get("pause_after_ms") or 0.0) / 1000.0)
                en = max(sp, en_speech + pause_s)
                if idx + 1 < len(raw_segs):
                    nxt_raw = (
                        raw_segs[idx + 1].get("start_sec")
                        if raw_segs[idx + 1].get("start_sec") is not None
                        else raw_segs[idx + 1].get("start")
                    )
                    if nxt_raw is not None:
                        nxt_st = float(nxt_raw)
                        if nxt_st > sp:
                            en = min(en, nxt_st)

                txt = str(seg.get("text") or "").strip()
                if not txt and scenes_list:
                    pair_idx = seg["index"] if isinstance(seg.get("index"), int) else idx
                    if 0 <= pair_idx < len(scenes_list) and isinstance(scenes_list[pair_idx], dict):
                        sc = scenes_list[pair_idx]
                        txt = str(sc.get("overlay") or sc.get("voice") or sc.get("text") or "").strip()

                seg_words = seg.get("words")
                if isinstance(seg_words, list) and seg_words:
                    cues.extend(_group_words_into_cues(seg_words))
                else:
                    words = _distribute_words(txt, st, sp)
                    if words:
                        cues.append(
                            {
                                "start": round(st, 4),
                                "speech_end": round(sp, 4),
                                "end": round(en, 4),
                                "text": txt,
                                "words": words,
                            }
                        )
    elif isinstance(raw_timings, list) and raw_timings:
        if all(isinstance(x, dict) and ("word" in x or (len(str(x.get("text") or "").split()) <= 2)) for x in raw_timings):
            cues = _group_words_into_cues(raw_timings)
        else:
            cues = normalize_timings({"segments": raw_timings}, spec, fallback_duration)["cues"]

    if not cues:
        fallback_text = str(spec.get("caption_text") or "").strip()
        if not fallback_text and isinstance(spec.get("scenes"), list):
            parts = [str(s.get("overlay") or "").strip() for s in spec["scenes"] if isinstance(s, dict)]
            fallback_text = " ".join(p for p in parts if p)
        if fallback_text:
            sentences = [s.strip() for s in re.split(r"(?<=[.?!…])\s+|\n+", fallback_text) if s.strip()]
            if sentences:
                usable = max(1.0, fallback_duration - 0.5)
                weights = [max(4, len(s)) for s in sentences]
                total_w = float(sum(weights))
                cursor = 0.2
                for idx, sent in enumerate(sentences):
                    dur = (weights[idx] / total_w) * usable
                    st = round(cursor, 4)
                    en = round(cursor + dur, 4)
                    sp = round(max(st + 0.2, en - 0.15), 4)
                    cursor = en
                    words = _distribute_words(sent, st, sp)
                    if words:
                        cues.append(
                            {
                                "start": st,
                                "speech_end": sp,
                                "end": en,
                                "text": sent,
                                "words": words,
                            }
                        )

    inferred_end = max((float(c["end"]) for c in cues), default=0.0)
    return {"cues": cues, "inferred_end": round(inferred_end, 4)}


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Safely extract custom HyperFrames template zip preventing Zip Slip traversal."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            name = member.filename
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError("unsafe_zip_entry")
            target = (dest_dir / name).resolve()
            if dest_resolved != target and dest_resolved not in target.parents:
                raise RuntimeError("unsafe_zip_entry")
        zf.extractall(dest_dir)

    if (dest_dir / "index.html").is_file():
        return dest_dir
    nested = [p.parent for p in dest_dir.rglob("index.html") if p.is_file()]
    if not nested:
        raise RuntimeError("missing_index_html_in_zip")
    nested.sort(key=lambda p: len(p.parts))
    return nested[0]


def _js_safe_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def patch_template_html(
    html: str,
    *,
    width: int,
    height: int,
    aspect: str,
    duration: float,
    fps: int,
    spec_for_html: dict[str, Any],
    timings_payload: dict[str, Any],
    bg_media_tag: str = "",
) -> str:
    dur_str = f"{duration:g}"
    out = re.sub(
        r'<meta\s+name="viewport"\s+content="[^"]*"\s*/?>',
        f'<meta name="viewport" content="width={width}, height={height}" />',
        html,
        count=1,
    )
    out = re.sub(r"--canvas-w:\s*\d+px;", f"--canvas-w: {width}px;", out, count=1)
    out = re.sub(r"--canvas-h:\s*\d+px;", f"--canvas-h: {height}px;", out, count=1)
    out = re.sub(r'data-width="\d+"', f'data-width="{width}"', out, count=1)
    out = re.sub(r'data-height="\d+"', f'data-height="{height}"', out, count=1)
    out = re.sub(r'data-duration="\d+(?:\.\d+)?"', f'data-duration="{dur_str}"', out, count=1)
    out = re.sub(r'data-fps="\d+"', f'data-fps="{fps}"', out, count=1)
    out = re.sub(r'data-aspect="[^"]+"', f'data-aspect="{aspect}"', out, count=1)

    if "<!--__HF_BG_MEDIA__-->" in out:
        out = out.replace("<!--__HF_BG_MEDIA__-->", bg_media_tag, 1)

    data_replacement = (
        "/*__HF_DATA_START__*/\n"
        f"      window.__HF_SPEC__ = {_js_safe_json(spec_for_html)};\n"
        f"      window.__HF_TIMINGS__ = {_js_safe_json(timings_payload)};\n"
        "      /*__HF_DATA_END__*/"
    )
    if DATA_BLOCK_RE.search(out):
        out = DATA_BLOCK_RE.sub(lambda _m: data_replacement, out, count=1)
    return out


def validate_prepared_html(html: str) -> list[str]:
    errors: list[str] = []
    if 'id="root"' not in html:
        errors.append("missing_root_id")
    if 'data-composition-id="main"' not in html:
        errors.append("missing_composition_id")
    if "window.__timelines" not in html:
        errors.append("missing_timeline_registry")
    if "hf-seek" not in html:
        errors.append("missing_hf_seek_listener")
    for banned in ("Date.now(", "Math.random(", "requestAnimationFrame(", "setInterval(", "setTimeout("):
        if banned in html:
            errors.append(f"banned_nondeterministic:{banned}")
    return errors


def prepare_project(
    spec: dict[str, Any],
    work_dir: Path,
    *,
    template_override: str = "",
    custom_zip: Path | None = None,
    timings_path: Path | None = None,
    bg_media_path: Path | None = None,
    voice_duration: float | None = None,
    fps_override: int | None = None,
    quality_override: str = "",
    workers_override: str = "",
) -> dict[str, Any]:
    """Prepare a deterministic HyperFrames project directory from template + spec."""
    project_root = work_dir / "project"
    if project_root.exists():
        shutil.rmtree(project_root)

    width, height, aspect = resolve_dimensions(spec)
    fps = int(fps_override or spec.get("fps") or 30)
    quality = str(quality_override or spec.get("quality") or "high").strip()
    workers = str(workers_override or spec.get("workers") or "auto").strip()
    start_sec = max(0.0, float(spec.get("start") or 0.0))
    tail_pad = max(0.0, float(spec.get("tail_pad_sec") if spec.get("tail_pad_sec") is not None else 0.8))

    raw_timings: Any = None
    if timings_path and timings_path.is_file():
        raw_timings = json.loads(timings_path.read_text(encoding="utf-8"))
    elif spec.get("timings"):
        raw_timings = spec.get("timings")

    base_dur = float(spec.get("duration") or 0.0)
    if base_dur <= 0.0 and spec.get("end") is not None:
        base_dur = max(0.0, float(spec["end"]) - start_sec)

    norm_timings = normalize_timings(raw_timings, spec, base_dur if base_dur > 0 else 10.0)
    inferred_dur = max(base_dur, norm_timings["inferred_end"])
    if voice_duration is not None and voice_duration > 0.1:
        voice_target = float(math.ceil(voice_duration + tail_pad))
        if not spec.get("lock_duration"):
            inferred_dur = max(inferred_dur, voice_target)
    duration = round(max(1.0, inferred_dur if inferred_dur > 0 else 10.0), 3)
    end_sec = round(start_sec + duration, 3)

    if custom_zip and custom_zip.is_file():
        project_dir = safe_extract_zip(custom_zip, project_root)
        template_name = "custom_zip"
    else:
        template_name = str(
            template_override or spec.get("template_id") or spec.get("template") or "clean_cinema"
        ).strip()
        if template_name not in VALID_TEMPLATES:
            raise ValueError(f"unsupported_template:{template_name}")
        src_dir = TEMPLATES_DIR / template_name
        if not (src_dir / "index.html").is_file():
            raise FileNotFoundError(f"template_not_found:{template_name}")
        shutil.copytree(src_dir, project_root)
        project_dir = project_root

    bg_media_tag = ""
    if bg_media_path and bg_media_path.is_file():
        ext = bg_media_path.suffix.lower() or ".mp4"
        assets_dir = project_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        dst_media = assets_dir / f"bg{ext}"
        shutil.copy2(bg_media_path, dst_media)
        dur_str = f"{duration:g}"
        if ext in IMAGE_EXTS:
            bg_media_tag = (
                f'<img id="bg-media" class="clip" src="assets/bg{ext}" alt="" '
                f'data-start="0" data-duration="{dur_str}" data-track-index="0" />'
            )
        else:
            bg_media_tag = (
                f'<video id="bg-media" class="clip" src="assets/bg{ext}" muted playsinline '
                f'data-start="0" data-duration="{dur_str}" data-track-index="0"></video>'
            )

    index_html = project_dir / "index.html"
    spec_for_html = sanitize_spec_for_html(spec)
    spec_for_html["duration"] = duration
    spec_for_html["fps"] = fps
    spec_for_html["width"] = width
    spec_for_html["height"] = height

    if template_name != "custom_zip":
        patched = patch_template_html(
            index_html.read_text(encoding="utf-8"),
            width=width,
            height=height,
            aspect=aspect,
            duration=duration,
            fps=fps,
            spec_for_html=spec_for_html,
            timings_payload={"cues": norm_timings["cues"]},
            bg_media_tag=bg_media_tag,
        )
        index_html.write_text(patched, encoding="utf-8")
        html_errors = validate_prepared_html(patched)
        if html_errors:
            raise RuntimeError("invalid_prepared_html:" + ",".join(html_errors))

    plan = {
        "template": template_name,
        "project_dir": str(project_dir),
        "index_html": str(index_html),
        "width": width,
        "height": height,
        "aspect": aspect,
        "resolution_preset": resolution_preset(width, height),
        "fps": fps,
        "start": start_sec,
        "end": end_sec,
        "duration": duration,
        "quality": quality,
        "workers": workers,
        "cue_count": len(norm_timings["cues"]),
        "has_bg_media": bool(bg_media_tag),
    }
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "render_plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    return plan


def resolve_hyperframes_cmd() -> list[str]:
    direct = shutil.which("hyperframes")
    if direct:
        return [direct]
    return ["npx", "--no-install", "hyperframes"]


def build_audio_mix_filter(
    duration: float,
    *,
    has_voice: bool,
    has_bgm: bool,
    bgm_volume: float = 0.15,
) -> str:
    """Build FFmpeg filter_complex for voice / BGM mix prior to two-pass -14 LUFS mastering."""
    dur = max(0.5, float(duration))
    fade_out_st = max(0.0, dur - 1.5)
    vol = max(0.04, min(0.45, float(bgm_volume)))

    if has_voice and has_bgm:
        return (
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},"
            f"loudnorm=I=-14:TP=-1.5:LRA=9,"
            f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS,"
            f"asplit=2[v_mix][v_sc];"
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"atrim=0:{dur:.3f},afade=t=in:st=0:d=1.0,"
            f"afade=t=out:st={fade_out_st:.3f}:d=1.5,volume={vol:.3f}[bgm_pre];"
            f"[bgm_pre][v_sc]sidechaincompress=threshold=0.02:ratio=4:attack=25:release=350[bgm_duck];"
            f"[v_mix][bgm_duck]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[mix_a]"
        )
    if has_voice:
        return (
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f}[mix_a]"
        )
    if has_bgm:
        return (
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"atrim=0:{dur:.3f},afade=t=in:st=0:d=1.0,"
            f"afade=t=out:st={fade_out_st:.3f}:d=1.5[mix_a]"
        )
    raise ValueError("at_least_one_audio_input_required")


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
    """Two-pass linear EBU R128 loudnorm to reliably hit -14 LUFS broadcast spec."""
    probe = run_cmd(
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
    run_cmd(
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


def mux_audio_master(
    silent_mp4: Path,
    output_mp4: Path,
    work_dir: Path,
    *,
    duration: float,
    voice_path: Path | None = None,
    bgm_path: Path | None = None,
    bgm_volume: float = 0.15,
) -> bool:
    """Mix optional OmniVoice WAV + BGM at -14 LUFS and mux onto rendered MP4."""
    has_voice = bool(voice_path and voice_path.is_file())
    has_bgm = bool(bgm_path and bgm_path.is_file())
    if not has_voice and not has_bgm:
        shutil.copy2(silent_mp4, output_mp4)
        return False

    premix_wav = work_dir / "audio_premix.wav"
    mastered_wav = work_dir / "audio_master.wav"
    af = build_audio_mix_filter(
        duration,
        has_voice=has_voice,
        has_bgm=has_bgm,
        bgm_volume=bgm_volume,
    )

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if has_voice and has_bgm:
        cmd += ["-i", str(voice_path), "-stream_loop", "-1", "-i", str(bgm_path)]
    elif has_voice:
        cmd += ["-i", str(voice_path)]
    else:
        cmd += ["-stream_loop", "-1", "-i", str(bgm_path)]

    cmd += [
        "-filter_complex",
        af,
        "-map",
        "[mix_a]",
        "-t",
        f"{duration:.3f}",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        str(premix_wav),
    ]
    run_cmd(cmd)

    normalized = master_audio_two_pass_lufs(premix_wav, mastered_wav)
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(silent_mp4),
            "-i",
            str(mastered_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
    )
    return normalized


def build_contact_sheet(video_path: Path, qa_sheet: Path, duration: float) -> bool:
    sample_fps = max(0.2, 6.0 / max(1.0, duration))
    p = run_cmd(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vf",
            f"fps={sample_fps:.4f},scale=-2:360,tile=3x2",
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(qa_sheet),
        ],
        check=False,
    )
    return p.returncode == 0 and qa_sheet.is_file()


def send_callback(callback_url: str, callback_secret: str, payload: dict[str, Any]) -> None:
    if not callback_url or not callback_secret:
        return
    body = dict(payload)
    body["action"] = "gha_hyperframes_done"
    body["callback_secret"] = callback_secret
    req = urllib.request.Request(
        callback_url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45):
        pass


def run_qa_gate(
    video_path: Path,
    qa_out: Path,
    *,
    width: int,
    height: int,
    fps: int,
    duration: float,
    require_audio: bool,
    check_lufs: bool,
) -> dict[str, Any]:
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "qa.py"),
        "video",
        str(video_path),
        "--width",
        str(width),
        "--height",
        str(height),
        "--fps",
        str(fps),
        "--duration",
        f"{duration:.3f}",
        "--duration-tol",
        "1.2",
        "--out",
        str(qa_out),
    ]
    if require_audio:
        cmd.append("--require-audio")
    if check_lufs:
        cmd += ["--lufs", "-14", "--lufs-tol", "1.5"]

    proc = run_cmd(cmd, capture=True, check=False)
    res = json.loads(qa_out.read_text(encoding="utf-8")) if qa_out.is_file() else {"pass": False, "errors": ["qa_missing"]}
    if proc.returncode != 0 or not res.get("pass"):
        raise RuntimeError("qa_gate_failed:" + ",".join(res.get("errors") or ["unknown"]))
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description="Render deterministic HyperFrames video with optional -14 LUFS audio master")
    ap.add_argument("--spec", required=True, help="Path to composition spec JSON")
    ap.add_argument("--task-id", default="", help="Sanitized task identifier")
    ap.add_argument("--work-dir", default="work_hf")
    ap.add_argument("--out-dir", default="out_hf")
    ap.add_argument("--template", default="", help="Template override: clean_cinema | kinetic_caption | promo_card")
    ap.add_argument("--ratio", default="", help="Aspect ratio override: 9:16 | 16:9 | 1:1")
    ap.add_argument("--bgm-volume", type=float, default=None, help="BGM volume override (0.04..0.45)")
    ap.add_argument("--custom-zip", default="", help="Optional custom HyperFrames project zip")
    ap.add_argument("--voice", default="", help="Optional OmniVoice WAV narration")
    ap.add_argument("--timings", default="", help="Optional timings.json or tts_meta.json")
    ap.add_argument("--bgm", default="", help="Optional BGM track")
    ap.add_argument("--bg-media", default="", help="Optional background video or image")
    ap.add_argument("--fps", type=int, default=0)
    ap.add_argument("--quality", default="")
    ap.add_argument("--workers", default="")
    ap.add_argument("--skip-check", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="Prepare and verify HyperFrames project without rendering")
    args = ap.parse_args()

    work_dir = Path(args.work_dir)
    out_dir = Path(args.out_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    if args.ratio:
        spec["ratio"] = args.ratio
        spec.pop("width", None)
        spec.pop("height", None)
    if args.bgm_volume is not None:
        spec["bgm_volume"] = args.bgm_volume
    raw_task_id = args.task_id or str(spec.get("task_id") or "hf_job")
    task_id = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_task_id).strip("_") or "hf_job"

    voice_path = Path(args.voice) if args.voice else None
    timings_path = Path(args.timings) if args.timings else None
    bgm_path = Path(args.bgm) if args.bgm else None
    bg_media_path = Path(args.bg_media) if args.bg_media else None
    custom_zip = Path(args.custom_zip) if args.custom_zip else None

    voice_dur: float | None = None
    if voice_path and voice_path.is_file() and not args.dry_run:
        voice_dur = probe_duration(voice_path)

    plan = prepare_project(
        spec,
        work_dir,
        template_override=args.template,
        custom_zip=custom_zip,
        timings_path=timings_path,
        bg_media_path=bg_media_path,
        voice_duration=voice_dur,
        fps_override=args.fps or None,
        quality_override=args.quality,
        workers_override=args.workers,
    )

    if args.dry_run:
        summary = {
            "status": "dry_run_ok",
            "task_id": task_id,
            "template": plan["template"],
            "width": plan["width"],
            "height": plan["height"],
            "fps": plan["fps"],
            "duration": plan["duration"],
            "cue_count": plan["cue_count"],
            "has_bg_media": plan["has_bg_media"],
        }
        (out_dir / f"{task_id}__report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(json.dumps(summary))
        return

    hf_cmd = resolve_hyperframes_cmd()
    project_dir = Path(plan["project_dir"])

    if not args.skip_check:
        check_proc = run_cmd([*hf_cmd, "check", str(project_dir), "--json"], capture=True, check=False)
        (work_dir / "hyperframes_check.json").write_text(check_proc.stdout or "{}", encoding="utf-8")
        if check_proc.returncode != 0:
            raise RuntimeError(f"hyperframes_check_failed:rc={check_proc.returncode}")

    has_audio_inputs = bool((voice_path and voice_path.is_file()) or (bgm_path and bgm_path.is_file()))
    final_mp4 = out_dir / f"{task_id}__video.mp4"
    render_target = work_dir / "silent.mp4" if has_audio_inputs else final_mp4

    render_cmd = [
        *hf_cmd,
        "render",
        str(project_dir),
        "-o",
        str(render_target),
        "--fps",
        str(plan["fps"]),
        "--start",
        f"{plan['start']:.3f}",
        "--end",
        f"{plan['end']:.3f}",
        "--quality",
        plan["quality"],
        "--workers",
        plan["workers"],
    ]
    if plan["resolution_preset"]:
        render_cmd += ["--resolution", plan["resolution_preset"]]

    run_cmd(render_cmd)

    lufs_checked = False
    if has_audio_inputs:
        bgm_vol = float(spec.get("bgm_volume") if spec.get("bgm_volume") is not None else 0.15)
        lufs_checked = mux_audio_master(
            render_target,
            final_mp4,
            work_dir,
            duration=plan["duration"],
            voice_path=voice_path,
            bgm_path=bgm_path,
            bgm_volume=bgm_vol,
        )

    qa_sheet = out_dir / f"QA_{task_id}.jpg"
    has_qa_sheet = build_contact_sheet(final_mp4, qa_sheet, plan["duration"])

    qa_out = out_dir / f"{task_id}__qa.json"
    qa_res = run_qa_gate(
        final_mp4,
        qa_out,
        width=plan["width"],
        height=plan["height"],
        fps=plan["fps"],
        duration=plan["duration"],
        require_audio=has_audio_inputs,
        check_lufs=lufs_checked,
    )

    probe = qa_res.get("probe") or {}
    video_meta = probe.get("video") or {}
    report = {
        "status": "COMPLETED",
        "task_id": task_id,
        "template": plan["template"],
        "filename": final_mp4.name,
        "output_path": str(final_mp4),
        "qa_sheet_path": str(qa_sheet) if has_qa_sheet else "",
        "qa_json_path": str(qa_out),
        "qa_pass": bool(qa_res.get("pass")),
        "lufs": qa_res.get("lufs"),
        "duration_sec": probe.get("duration", plan["duration"]),
        "width": video_meta.get("width", plan["width"]),
        "height": video_meta.get("height", plan["height"]),
        "fps": video_meta.get("fps", plan["fps"]),
        "has_audio": bool(probe.get("audio")),
        "size_bytes": probe.get("size_bytes", final_mp4.stat().st_size),
    }
    (out_dir / f"{task_id}__report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"status": "ok", "qa_pass": report["qa_pass"], "duration_sec": report["duration_sec"]}), flush=True)


if __name__ == "__main__":
    main()
