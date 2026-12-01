#!/usr/bin/env python3
import argparse
import json
import os
import re
import subprocess
import unicodedata
import urllib.request
from pathlib import Path


def run(cmd: list[str], capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=capture, check=check)


def ffprobe_info(path: Path) -> dict:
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


def build_ass(ratio: str, scenes: list[dict], durations: list[float]) -> tuple[str, int, int]:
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


def can_stream_copy(infos: list[dict], scenes: list[dict], bgm_path: Path | None) -> bool:
    if bgm_path is not None or any((sc.get("overlay") or "").strip() for sc in scenes) or not infos:
        return False
    ref = infos[0]
    for info in infos[1:]:
        for k in ("codec", "width", "height", "pix_fmt", "fps", "has_audio", "audio_codec", "sample_rate", "channels"):
            if info.get(k) != ref.get(k):
                return False
    return True


def stitch_film(spec: dict, work_dir: Path, local_clips: list[Path], bgm_path: Path | None) -> dict:
    scenes = spec.get("scenes") or []
    ratio = spec.get("ratio") or "9:16"
    film_id = spec.get("film_id") or "JOB"
    title = spec.get("title") or film_id
    bgm_vol = max(0.05, min(0.6, float(spec.get("bgm_volume") or 0.16)))

    if len(local_clips) != len(scenes) or not local_clips:
        raise RuntimeError("clip_count_mismatch")

    infos = [ffprobe_info(p) for p in local_clips]
    durations = [i["duration"] for i in infos]
    total_dur = sum(durations)
    out_name = f"FINAL_{safe_slug(title)}_{film_id[-4:]}.mp4"
    out_mp4 = work_dir / out_name

    if can_stream_copy(infos, scenes, bgm_path):
        concat_txt = work_dir / "concat.txt"
        concat_txt.write_text(
            "\n".join(f"file '{str(p.resolve()).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in local_clips) + "\n",
            encoding="utf-8",
        )
        run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-c", "copy", "-movflags", "+faststart", str(out_mp4)
        ])
        mode = "stream-copy"
    else:
        ass_text, w, h = build_ass(ratio, scenes, durations)
        has_overlay = any((sc.get("overlay") or "").strip() for sc in scenes)
        ass_file = work_dir / "captions.ass"
        if has_overlay:
            ass_file.write_text(ass_text, encoding="utf-8")

        norm_clips = []
        for idx, (clip, info) in enumerate(zip(local_clips, infos)):
            n_out = work_dir / f"norm_{idx:02d}.mp4"
            vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p"
            if info["has_audio"]:
                run([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(clip), "-vf", vf,
                    "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
                    "-af", "aresample=48000,aformat=channel_layouts=stereo",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    str(n_out)
                ])
            else:
                run([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(clip),
                    "-f", "lavfi", "-t", f"{info['duration']:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-map", "0:v:0", "-map", "1:a:0", "-vf", vf,
                    "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest",
                    str(n_out)
                ])
            norm_clips.append(n_out)

        concat_txt = work_dir / "norm_concat.txt"
        concat_txt.write_text("\n".join(f"file '{str(p.resolve())}'" for p in norm_clips) + "\n", encoding="utf-8")
        merged_mp4 = work_dir / "merged_base.mp4"
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged_mp4)])

        merged_info = ffprobe_info(merged_mp4)
        fade_out_st = max(0.0, merged_info["duration"] - 1.5)
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(merged_mp4)]
        if bgm_path:
            cmd += ["-stream_loop", "-1", "-i", str(bgm_path)]

        v_filter = None
        if has_overlay:
            esc_ass = str(ass_file.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
            v_filter = f"ass=filename='{esc_ass}'"

        if bgm_path:
            af = (
                f"[0:a]loudnorm=I=-16:TP=-1.5:LRA=9[v_a];"
                f"[1:a]atrim=0:{merged_info['duration']:.3f},afade=t=in:st=0:d=1.0,"
                f"afade=t=out:st={fade_out_st:.3f}:d=1.5,volume={bgm_vol:.3f}[bgm_a];"
                f"[v_a][bgm_a]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.95[out_a]"
            )
            if v_filter:
                cmd += ["-filter_complex", f"[0:v]{v_filter}[out_v];{af}", "-map", "[out_v]", "-map", "[out_a]"]
            else:
                cmd += ["-filter_complex", af, "-map", "0:v:0", "-map", "[out_a]"]
        else:
            cmd += ["-map", "0:v:0", "-map", "0:a:0"]
            if v_filter:
                cmd += ["-vf", v_filter]
            cmd += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=9"]

        cmd += [
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", str(out_mp4)
        ]
        run(cmd)
        mode = "normalize"

    final_info = ffprobe_info(out_mp4)
    qa_sheet = work_dir / f"QA_{film_id}.jpg"
    sample_fps = max(0.2, 6.0 / max(1.0, final_info["duration"]))
    try:
        run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(out_mp4),
            "-vf", f"fps={sample_fps:.4f},scale=-2:360,tile=3x2",
            "-frames:v", "1", "-q:v", "3", str(qa_sheet)
        ])
    except Exception:
        qa_sheet = None

    report = {
        "film_id": film_id,
        "title": title,
        "mode": mode,
        "filename": out_name,
        "output_path": str(out_mp4),
        "qa_sheet_path": str(qa_sheet) if qa_sheet and qa_sheet.exists() else "",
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


def lookup_rclone_file_id(remote: str, folder_id: str, filename: str) -> str:
    try:
        p = run(["bash", "scripts/drive.sh", "lookup", folder_id, filename], capture=True)
        return (p.stdout or "").strip()
    except Exception:
        return ""


def send_callback(callback_url: str, callback_secret: str, payload: dict) -> None:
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
    args = ap.parse_args()

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    scenes = spec.get("scenes") or []
    local_clips: list[Path] = []
    bgm_path: Path | None = None

    if args.local_only:
        for sc in scenes:
            local_clips.append(Path(sc["local_path"]))
        if spec.get("bgm_local_path"):
            bgm_path = Path(spec["bgm_local_path"])
    else:
        for idx, sc in enumerate(scenes):
            dst = work_dir / f"in_scene_{idx + 1:02d}.mp4"
            run(["bash", "scripts/drive.sh", "fetch", sc["file_id"], str(dst)])
            local_clips.append(dst)
        if spec.get("bgm_file_id"):
            bgm_path = work_dir / "bgm_track.audio"
            run(["bash", "scripts/drive.sh", "fetch", spec["bgm_file_id"], str(bgm_path)])

    report = stitch_film(spec, work_dir, local_clips, bgm_path)

    if not args.local_only:
        target_folder_id = spec.get("target_folder_id") or os.environ.get("RESULTS_FOLDER_ID", "")
        if target_folder_id:
            env = dict(os.environ, RESULTS_FOLDER_ID=target_folder_id)
            for fp in [Path(report["output_path"]), work_dir / f"REPORT_{report['film_id']}.json"]:
                if fp.exists():
                    subprocess.run(["bash", "scripts/drive.sh", "upload", str(fp), fp.name], env=env, check=True)
            if report.get("qa_sheet_path") and Path(report["qa_sheet_path"]).exists():
                qp = Path(report["qa_sheet_path"])
                subprocess.run(["bash", "scripts/drive.sh", "upload", str(qp), qp.name], env=env, check=True)
            report["final_file_id"] = lookup_rclone_file_id(os.environ.get("RCLONE_REMOTE", "gdrive"), target_folder_id, report["filename"])

        send_callback(
            spec.get("callback_url") or os.environ.get("MUSE_EXP_CALLBACK_URL", ""),
            os.environ.get("MUSE_EXP_CALLBACK_SECRET", ""),
            {
                "film_id": report["film_id"],
                "status": "COMPLETED",
                "final_file_id": report.get("final_file_id", ""),
                "filename": report["filename"],
                "duration_sec": report["duration_sec"],
                "width": report["width"],
                "height": report["height"],
                "run_url": os.environ.get("GITHUB_RUN_URL", ""),
            },
        )
    print("done", flush=True)


if __name__ == "__main__":
    main()
