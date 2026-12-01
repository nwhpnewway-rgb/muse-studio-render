#!/usr/bin/env python3
"""Stateless FFprobe + EBU R128 loudness QA gate for audio and video renders."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def probe_media(path: Path) -> dict:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        text=True,
        capture_output=True,
        check=True,
    )
    data = json.loads(p.stdout or "{}")
    streams = data.get("streams", [])
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    dur = float((vs or {}).get("duration") or (aus or {}).get("duration") or fmt.get("duration") or 0.0)
    fps = 0.0
    if vs and vs.get("r_frame_rate") and "/" in str(vs["r_frame_rate"]):
        num, den = str(vs["r_frame_rate"]).split("/", 1)
        if float(den) > 0:
            fps = float(num) / float(den)
    return {
        "duration": round(dur, 3),
        "size_bytes": path.stat().st_size,
        "video": {
            "codec": vs.get("codec_name", ""),
            "width": int(vs.get("width") or 0),
            "height": int(vs.get("height") or 0),
            "pix_fmt": vs.get("pix_fmt", ""),
            "fps": round(fps, 3),
        } if vs else None,
        "audio": {
            "codec": aus.get("codec_name", ""),
            "sample_rate": int(aus.get("sample_rate") or 0),
            "channels": int(aus.get("channels") or 0),
        } if aus else None,
    }


def measure_lufs(path: Path) -> float | None:
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-filter_complex", "ebur128", "-f", "null", "-"],
        text=True,
        capture_output=True,
        check=False,
    )
    matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", p.stderr or "")
    if not matches:
        return None
    return float(matches[-1])


def check_audio(args) -> dict:
    fp = Path(args.file)
    info = probe_media(fp)
    lufs = measure_lufs(fp)
    errors = []
    au = info.get("audio")
    if not au:
        errors.append("missing_audio_stream")
    else:
        if args.sample_rate and au["sample_rate"] != args.sample_rate:
            errors.append(f"sample_rate={au['sample_rate']} expected={args.sample_rate}")
        if args.channels and au["channels"] != args.channels:
            errors.append(f"channels={au['channels']} expected={args.channels}")
    if args.min_duration and info["duration"] < args.min_duration:
        errors.append(f"duration={info['duration']} < {args.min_duration}")
    if args.lufs is not None:
        if lufs is None:
            errors.append("lufs_unmeasurable")
        elif abs(lufs - args.lufs) > args.lufs_tol:
            errors.append(f"lufs={lufs:.2f} target={args.lufs}+/-{args.lufs_tol}")
    return {"pass": len(errors) == 0, "errors": errors, "lufs": lufs, "probe": info}


def check_video(args) -> dict:
    fp = Path(args.file)
    info = probe_media(fp)
    lufs = measure_lufs(fp) if info.get("audio") else None
    errors = []
    vs = info.get("video")
    if not vs:
        errors.append("missing_video_stream")
    else:
        if args.width and vs["width"] != args.width:
            errors.append(f"width={vs['width']} expected={args.width}")
        if args.height and vs["height"] != args.height:
            errors.append(f"height={vs['height']} expected={args.height}")
        if args.fps and abs(vs["fps"] - args.fps) > 0.5:
            errors.append(f"fps={vs['fps']} expected={args.fps}")
    if args.duration and abs(info["duration"] - args.duration) > args.duration_tol:
        errors.append(f"duration={info['duration']} expected={args.duration}+/-{args.duration_tol}")
    if args.min_duration and info["duration"] < args.min_duration:
        errors.append(f"duration={info['duration']} < {args.min_duration}")
    if args.require_audio and not info.get("audio"):
        errors.append("missing_required_audio")
    if args.lufs is not None and info.get("audio"):
        if lufs is None:
            errors.append("lufs_unmeasurable")
        elif abs(lufs - args.lufs) > args.lufs_tol:
            errors.append(f"lufs={lufs:.2f} target={args.lufs}+/-{args.lufs_tol}")
    return {"pass": len(errors) == 0, "errors": errors, "lufs": lufs, "probe": info}


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "test.wav"
        mp4 = Path(td) / "test.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
            check=True,
        )
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=1080x1920:d=2:r=30", "-i", str(wav), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest", str(mp4)],
            check=True,
        )
        a_res = check_audio(argparse.Namespace(file=str(wav), sample_rate=24000, channels=1, min_duration=1.5, lufs=None, lufs_tol=2.0))
        v_res = check_video(argparse.Namespace(file=str(mp4), width=1080, height=1920, fps=30.0, duration=2.0, duration_tol=0.5, min_duration=1.5, require_audio=True, lufs=None, lufs_tol=2.0))
        assert a_res["pass"], a_res
        assert v_res["pass"], v_res
    print("qa_self_test: ok")
    return 0


def main() -> None:
    if "--self-test" in sys.argv:
        sys.exit(run_self_test())

    ap = argparse.ArgumentParser(description="Media QA Gate")
    sub = ap.add_subparsers(dest="kind", required=True)

    pa = sub.add_parser("audio")
    pa.add_argument("file")
    pa.add_argument("--sample-rate", type=int, default=24000)
    pa.add_argument("--channels", type=int, default=1)
    pa.add_argument("--min-duration", type=float, default=0.5)
    pa.add_argument("--lufs", type=float, default=None)
    pa.add_argument("--lufs-tol", type=float, default=2.0)
    pa.add_argument("--out", default="")

    pv = sub.add_parser("video")
    pv.add_argument("file")
    pv.add_argument("--width", type=int, default=0)
    pv.add_argument("--height", type=int, default=0)
    pv.add_argument("--fps", type=float, default=0.0)
    pv.add_argument("--duration", type=float, default=0.0)
    pv.add_argument("--duration-tol", type=float, default=1.0)
    pv.add_argument("--min-duration", type=float, default=0.5)
    pv.add_argument("--require-audio", action="store_true")
    pv.add_argument("--lufs", type=float, default=None)
    pv.add_argument("--lufs-tol", type=float, default=2.0)
    pv.add_argument("--out", default="")

    args = ap.parse_args()
    res = check_audio(args) if args.kind == "audio" else check_video(args)
    out_json = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(out_json, encoding="utf-8")
    print(out_json)
    sys.exit(0 if res["pass"] else 1)


if __name__ == "__main__":
    main()
