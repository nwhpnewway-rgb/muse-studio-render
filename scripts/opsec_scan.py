#!/usr/bin/env python3
"""OPSEC leak scanner for public render worker repository."""

import re
import subprocess
import sys
from pathlib import Path

PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("gas_exec_url", re.compile(r"script\.google\.com/macros/s/[A-Za-z0-9_-]{20,}")),
    ("gdrive_id_url", re.compile(r"(?:drive|docs)\.google\.com/(?:file/d|drive/folders|spreadsheets/d)/[A-Za-z0-9_-]{20,}")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.com\b|users\.noreply\.github\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("tailscale_host", re.compile(r"\.ts\.net\b", re.I)),
    ("yopmail_ref", re.compile(r"yopmail\.com", re.I)),
]

SKIP_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".wav", ".mp3", ".woff2", ".ttf", ".zip"}
SKIP_FILES = {"scripts/opsec_scan.py"}


def tracked_files() -> list[Path]:
    p = subprocess.run(["git", "ls-files"], text=True, capture_output=True, check=True)
    return [Path(line.strip()) for line in p.stdout.splitlines() if line.strip()]


def main() -> None:
    hits = []
    for fp in tracked_files():
        if fp.as_posix() in SKIP_FILES or fp.suffix.lower() in SKIP_EXTS or not fp.is_file():
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, rx in PATTERNS:
                if rx.search(line):
                    hits.append(f"{fp}:{lineno}: [{name}]")
    if hits:
        print("OPSEC_SCAN_FAILED:")
        for h in hits:
            print("  -", h)
        sys.exit(1)
    print("opsec_scan: clean")


if __name__ == "__main__":
    main()
