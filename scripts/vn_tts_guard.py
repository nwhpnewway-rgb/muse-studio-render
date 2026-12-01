#!/usr/bin/env python3
"""Strict Vietnamese Broadcast TTS Guard and Normalizer for OmniVoice.

Enforces clean, unambiguous Vietnamese narration text before synthesis:
1. 0% raw Arabic digits [0-9] in Vietnamese narration text.
2. Uses phonetic "phảy" instead of "phẩy" for decimal separators so k2-fsa/OmniVoice
   never drops the decimal word before units such as "phần trăm".
3. Flags raw hyphen/dash numeric ranges (e.g. "4-6", "4.500-6.000").
4. Flags raw "%" and word-joining "/" symbols.
5. Flags common un-phoneticized uppercase acronyms (e.g. USD, GDP, AI, API, CEO, TEU)
   and arbitrary standalone ASCII all-caps acronyms.
6. Flags suspicious digit-by-digit slurring phrases (e.g. "hai bốn tám").
7. Provides number/decimal/fraction/range normalizer (--normalize) and broadcast
   word-rate checks.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# ---------- Vietnamese Number-to-Words Helpers ----------

DIGITS_VI = [
    "không",
    "một",
    "hai",
    "ba",
    "bốn",
    "năm",
    "sáu",
    "bảy",
    "tám",
    "chín",
]


def _read_three_digits(n: int, full: bool = False) -> str:
    """Read an integer in 0..999 as Vietnamese words."""
    if n < 0 or n > 999:
        raise ValueError(f"Expected 0..999, got {n}")
    if n == 0:
        return "không trăm" if full else "không"
    h, rem = divmod(n, 100)
    t, u = divmod(rem, 10)
    out: List[str] = []
    if h > 0 or full:
        out.append(f"{DIGITS_VI[h]} trăm")
        if t == 0 and u > 0:
            out.append("lẻ")
    if t > 1:
        out.append(f"{DIGITS_VI[t]} mươi")
        if u == 1:
            out.append("mốt")
        elif u == 4:
            out.append("bốn")
        elif u == 5:
            out.append("lăm")
        elif u > 0:
            out.append(DIGITS_VI[u])
    elif t == 1:
        out.append("mười")
        if u == 5:
            out.append("lăm")
        elif u > 0:
            out.append(DIGITS_VI[u])
    elif u > 0:
        out.append(DIGITS_VI[u])
    return " ".join(out)


def vn_int_to_words(n: int, thousand_word: str = "ngàn") -> str:
    """Convert an integer to natural Vietnamese broadcast words.

    Examples:
      24845 -> "hai mươi bốn ngàn, tám trăm bốn mươi lăm"
      4500  -> "bốn ngàn năm trăm"
      12000 -> "mười hai ngàn"
      500   -> "năm trăm"
    """
    if n < 0:
        return "âm " + vn_int_to_words(-n, thousand_word=thousand_word)
    if n == 0:
        return "không"

    units = ["", thousand_word, "triệu", "tỷ", f"{thousand_word} tỷ", "triệu tỷ"]
    groups: List[int] = []
    x = n
    while x > 0:
        groups.append(x % 1000)
        x //= 1000

    parts: List[str] = []
    for idx in range(len(groups) - 1, -1, -1):
        g = groups[idx]
        if g == 0:
            continue
        is_highest = idx == len(groups) - 1
        chunk = _read_three_digits(g, full=not is_highest)
        unit = units[idx] if idx < len(units) else f"{thousand_word} tỷ"
        parts.append(f"{chunk} {unit}".strip())

    # Insert a gentle broadcast pause before non-zero hundreds when the thousands group
    # is >= 10 so TTS never slurs long 5+ digit numbers such as 24.845.
    if len(parts) >= 2 and len(groups) >= 2 and groups[1] >= 10 and groups[0] > 0:
        return " ".join(parts[:-1]) + ", " + parts[-1]
    return " ".join(parts)


def vn_decimal_to_words(raw: str, thousand_word: str = "ngàn") -> str:
    """Convert a decimal string (e.g. '2,7', '1,07', '357,5', '3.14') to Vietnamese words.

    Always uses phonetic 'phảy' instead of 'phẩy' so k2-fsa/OmniVoice articulates
    the decimal separator cleanly without dropping it.
    """
    s = raw.strip()
    if not s:
        raise ValueError("Empty decimal string")
    neg = False
    if s.startswith("-"):
        neg = True
        s = s[1:].strip()

    if "," in s:
        int_s, frac_s = s.split(",", 1)
        int_s = int_s.replace(".", "")
    elif "." in s:
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
            word = vn_int_to_words(int(s.replace(".", "")), thousand_word=thousand_word)
            return f"âm {word}" if neg else word
        int_s, frac_s = s.split(".", 1)
    else:
        word = vn_int_to_words(int(s), thousand_word=thousand_word)
        return f"âm {word}" if neg else word

    if not int_s.isdigit() or not frac_s.isdigit():
        raise ValueError(f"Invalid decimal value: {raw!r}")

    int_words = vn_int_to_words(int(int_s), thousand_word=thousand_word)
    if len(frac_s) == 1 or frac_s.startswith("0") or len(frac_s) > 2:
        frac_words = " ".join(DIGITS_VI[int(c)] for c in frac_s)
    else:
        frac_words = _read_three_digits(int(frac_s), full=False)

    out = f"{int_words} phảy {frac_words}"
    return f"âm {out}" if neg else out


def vn_fraction_to_words(raw: str) -> str:
    """Convert a fraction like '3/4' -> 'ba phần tư', '2/3' -> 'hai phần ba'."""
    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", raw)
    if not m:
        raise ValueError(f"Invalid fraction: {raw!r}")
    num, den = int(m.group(1)), int(m.group(2))
    if den == 0:
        raise ValueError(f"Zero denominator in fraction: {raw!r}")
    num_w = vn_int_to_words(num)
    den_w = "tư" if den == 4 else vn_int_to_words(den)
    return f"{num_w} phần {den_w}"


def _is_decimal_token(raw: str) -> bool:
    s = raw.strip()
    if "," in s:
        return True
    if "." in s and not re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        return True
    return False


def vn_range_to_words(low_raw: str, high_raw: str, thousand_word: str = "ngàn") -> str:
    """Convert a numeric range such as ('4', '6'), ('4', '500'), ('4.500', '6.000'), or ('2,5', '3,5')."""
    lo_s = low_raw.strip()
    hi_s = high_raw.strip()

    if _is_decimal_token(lo_s) or _is_decimal_token(hi_s):
        lo_w = vn_decimal_to_words(lo_s, thousand_word=thousand_word)
        hi_w = vn_decimal_to_words(hi_s, thousand_word=thousand_word)
        return f"từ {lo_w} đến {hi_w}"

    lo = int(lo_s.replace(".", ""))
    hi = int(hi_s.replace(".", ""))

    # Expand Vietnamese shorthand ranges like "4-500" -> 400..500 or "12-15.000" -> 12000..15000.
    if lo < 10 and hi >= 100 and hi % 100 == 0 and lo < hi // 100 and "." not in lo_s and "." not in hi_s:
        lo *= 100
    elif lo < 100 and hi >= 1000 and hi % 1000 == 0 and lo < hi // 1000 and "." not in lo_s:
        lo *= 1000

    lo_w = vn_int_to_words(lo, thousand_word=thousand_word)
    hi_w = vn_int_to_words(hi, thousand_word=thousand_word)
    sep = ", đến " if lo >= 1000 else " đến "
    return f"từ {lo_w}{sep}{hi_w}"


# ---------- Broadcast Audit & Acronym Rules ----------

# Common uppercase acronyms and abbreviations mapped to clean Vietnamese spoken forms.
ACRONYM_MAP: Dict[str, str] = {
    "TP.HCM": "Thành phố Hồ Chí Minh",
    "TP. HCM": "Thành phố Hồ Chí Minh",
    "TPHCM": "Thành phố Hồ Chí Minh",
    "ĐBSCL": "Đồng bằng sông Cửu Long",
    "UBND": "Ủy ban nhân dân",
    "UNESCO": "iu nét cô",
    "UNICEF": "iu ni xép",
    "ASEAN": "a sê an",
    "NATO": "na tô",
    "NASA": "na sa",
    "GRDP": "tổng sản phẩm trên địa bàn",
    "USTR": "Đại diện Thương mại Hoa Kỳ",
    "HTML": "hát tê em eo",
    "JSON": "giây sần",
    "OLED": "ô lét",
    "GDP": "gi đi pi",
    "USD": "đô la Mỹ",
    "VND": "việt nam đồng",
    "EUR": "ơ rô",
    "WTO": "tổ chức thương mại thế giới",
    "WHO": "tổ chức y tế thế giới",
    "IMF": "quỹ tiền tệ quốc tế",
    "FDI": "ép đi ai",
    "CPI": "xi pi ai",
    "KPI": "kây pi ai",
    "ROI": "a ô ai",
    "ESG": "i ét gi",
    "CEO": "xi i ô",
    "CFO": "xi ép ô",
    "CTO": "xi ti ô",
    "API": "ây pi ai",
    "GPU": "gi pi u",
    "CPU": "xi pi u",
    "LLM": "eo eo em",
    "TTS": "ti ti ét",
    "FPS": "ép pi ét",
    "HDR": "hát đê rờ",
    "LED": "lét",
    "SMS": "ét em ét",
    "URL": "u rờ eo",
    "PDF": "pê đê ép",
    "SQL": "ét quy eo",
    "TEU": "tiu",
    "FEU": "ép i u",
    "FOB": "ép ô bê",
    "CIF": "xi ai ép",
    "NPK": "nờ pê ka",
    "DAP": "đê a pê",
    "KKT": "khu kinh tế",
    "IoT": "ai ô ti",
    "KCl": "ka li clo rua",
    "B2B": "bi tu bi",
    "B2C": "bi tu xi",
    "AI": "ây ai",
    "EU": "Liên minh châu Âu",
    "UN": "Liên Hợp Quốc",
    "EV": "xe điện",
    "IT": "ai ti",
    "QR": "quy rờ",
    "TW": "Trung ương",
}

# Pre-compiled acronym patterns sorted longest-first for deterministic matching.
_SORTED_ACRONYMS: List[Tuple[str, str, re.Pattern]] = [
    (
        acr,
        spoken,
        re.compile(rf"(?<!\w){re.escape(acr)}(?!\w)"),
    )
    for acr, spoken in sorted(ACRONYM_MAP.items(), key=lambda kv: len(kv[0]), reverse=True)
]

_GENERIC_ACRONYM_RE = re.compile(r"(?<!\w)[A-Z]{2,8}(?!\w)")
_HYPHEN_RANGE_RE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)*\s*[-–—]\s*\d+(?:[.,]\d+)*(?!\w)")
_RAW_DIGITS_RE = re.compile(r"\d+(?:[.,/\-–—]\d+)*%?")
_PHAY_WRONG_RE = re.compile(r"(?<!\w)phẩy(?!\w)", re.IGNORECASE)
_RAW_SLASH_RE = re.compile(r"(?<!\w)\w+/\w+(?!\w)")
_TE_E_U_RE = re.compile(r"(?<!\w)Tê\s+E\s+U(?!\w)", re.IGNORECASE)

SINGLE_DIGITS_RE = r"(?:không|một|hai|ba|bốn|tư|năm|sáu|bảy|tám|chín)"
_TRIPLE_DIGIT_SLUR_RE = re.compile(
    rf"(?<!\w)({SINGLE_DIGITS_RE})\s+({SINGLE_DIGITS_RE})\s+({SINGLE_DIGITS_RE})(?!\w)",
    re.IGNORECASE,
)
_DATE_PREFIX_RE = re.compile(r"(?:tháng|quý)\s+$", re.IGNORECASE)
_YEAR_SUFFIX_RE = re.compile(r"^\s+(?:ngàn|nghìn)\b", re.IGNORECASE)

DIGIT_SLUR_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (
        re.compile(
            rf"(?<!\w)(?:mười\s+{SINGLE_DIGITS_RE}|{SINGLE_DIGITS_RE})\s+không\s+(?:đến|tới|ngàn|nghìn)(?!\w)",
            re.IGNORECASE,
        ),
        "digit_slur: suspected truncated thousands reading (e.g. 'mười hai không đến')",
    ),
    (
        re.compile(
            rf"(?<!\w){SINGLE_DIGITS_RE}\s+{SINGLE_DIGITS_RE}\s+(?:đến|tới)\s+{SINGLE_DIGITS_RE}\s+(?:ngàn|nghìn)(?!\w)",
            re.IGNORECASE,
        ),
        "digit_slur: suspected missing thousands unit in range (e.g. 'bốn năm đến sáu ngàn')",
    ),
]


def count_words(text: str) -> int:
    """Count spoken words in text."""
    return len(re.findall(r"[^\W_]+", text or "", flags=re.UNICODE))


def estimate_vn_duration_sec(text: str, words_per_min: float = 155.0) -> float:
    """Estimate natural Vietnamese broadcast narration duration in seconds."""
    if words_per_min <= 0:
        raise ValueError("words_per_min must be positive")
    wc = count_words(text)
    if wc == 0:
        return 0.0
    return (wc / words_per_min) * 60.0


def check_word_rate(
    text: str,
    duration_sec: float,
    min_wpm: float = 100.0,
    max_wpm: float = 220.0,
) -> Dict[str, Any]:
    """Validate narration speaking rate (words per minute) against broadcast bounds."""
    wc = count_words(text)
    errors: List[str] = []
    if duration_sec <= 0:
        errors.append("invalid_duration: duration_sec must be positive")
        wpm = 0.0
    else:
        wpm = round((wc / duration_sec) * 60.0, 2)
        if wc == 0:
            errors.append("empty_text: zero spoken words")
        elif wpm < min_wpm:
            errors.append(f"word_rate_too_slow: {wpm:.1f} wpm < {min_wpm:.1f} wpm")
        elif wpm > max_wpm:
            errors.append(f"word_rate_too_fast: {wpm:.1f} wpm > {max_wpm:.1f} wpm")
    return {
        "pass": len(errors) == 0,
        "errors": errors,
        "word_count": wc,
        "duration_sec": round(duration_sec, 3),
        "wpm": wpm,
        "bounds_wpm": [min_wpm, max_wpm],
    }


def check_vn_tts(text: str, max_clause_words: int = 45) -> Dict[str, Any]:
    """Audit Vietnamese narration text against strict OmniVoice broadcast TTS rules.

    Returns:
        {
            "pass": bool,
            "errors": list[str],
            "warnings": list[str],
            "stats": {"char_count": int, "word_count": int, "estimated_duration_sec": float},
        }
    """
    errors: List[str] = []
    warnings: List[str] = []
    cleaned = (text or "").strip()

    if not cleaned:
        return {
            "pass": False,
            "errors": ["empty_text: narration text is empty"],
            "warnings": [],
            "stats": {"char_count": 0, "word_count": 0, "estimated_duration_sec": 0.0},
        }

    # 1. Raw hyphen/dash numeric ranges (e.g. 4-6, 4.500-6.000, 2,5–3,5)
    ranges = _HYPHEN_RANGE_RE.findall(cleaned)
    if ranges:
        errors.append(
            f"raw_hyphen_range: found {ranges} — spell out numeric ranges as 'từ ... đến ...'"
        )

    # 2. ZERO bare Arabic digits [0-9]
    digits = _RAW_DIGITS_RE.findall(cleaned)
    if digits:
        errors.append(
            f"raw_digits: found {digits} — Vietnamese narration must contain 0% digits [0-9]"
        )

    # 3. Forbidden "phẩy" (must be phonetic "phảy" for clean OmniVoice decimal pronunciation)
    phay_hits = _PHAY_WRONG_RE.findall(cleaned)
    if phay_hits:
        errors.append(
            f"decimal_phay: found {phay_hits} — use phonetic 'phảy' instead of 'phẩy' so OmniVoice does not drop decimals"
        )

    # 4. Raw "%" or "/" symbols
    if "%" in cleaned:
        errors.append("raw_percent: found '%' — spell out as 'phần trăm'")
    slashes = _RAW_SLASH_RE.findall(cleaned)
    if slashes:
        errors.append(
            f"raw_slash: found {slashes} — spell out fractions or phrases (e.g. 'phần tư', 'trên mỗi')"
        )

    # 5. Known un-phoneticized uppercase acronyms + generic standalone ALL-CAPS acronyms
    flagged_acronyms = set()
    for acr, spoken, rx in _SORTED_ACRONYMS:
        if rx.search(cleaned):
            flagged_acronyms.add(acr)
            errors.append(
                f"acronym: found {acr!r} — expand or phoneticize as {spoken!r}"
            )
    if _TE_E_U_RE.search(cleaned):
        errors.append("acronym: found 'Tê E U' — phoneticize as 'tiu'")

    extra_caps: List[str] = []
    for m in _GENERIC_ACRONYM_RE.finditer(cleaned):
        tok = m.group(0)
        if tok not in flagged_acronyms and tok not in extra_caps:
            # Skip sub-tokens of already-flagged dotted acronyms such as "TP" / "HCM" in "TP.HCM"
            if any(tok in fa for fa in flagged_acronyms):
                continue
            extra_caps.append(tok)
    if extra_caps:
        errors.append(
            f"uppercase_acronym: found un-phoneticized uppercase tokens {extra_caps} — expand or write Vietnamese phonetics"
        )

    # 6. Digit-by-digit slurring patterns
    for m in _TRIPLE_DIGIT_SLUR_RE.finditer(cleaned):
        # Exclude Vietnamese calendar phrases where "năm" means "year" (e.g. "tháng ba năm hai ngàn")
        if m.group(2).lower() == "năm":
            before = cleaned[: m.start()]
            after = cleaned[m.end() :]
            if _DATE_PREFIX_RE.search(before) or _YEAR_SUFFIX_RE.search(after):
                continue
        errors.append(
            f"digit_slur: suspected digit-by-digit reading (e.g. 'hai bốn tám') — read full place values (matched: {m.group(0)!r})"
        )
        break

    for rx, msg in DIGIT_SLUR_PATTERNS:
        m = rx.search(cleaned)
        if m:
            errors.append(f"{msg} (matched: {m.group(0)!r})")

    # 7. Pacing / breath-length warning for overly long unpunctuated clauses
    for clause in re.split(r"[.!?,;:…\n]+", cleaned):
        c_words = count_words(clause)
        if c_words > max_clause_words:
            warnings.append(
                f"long_clause: clause has {c_words} words without punctuation (>{max_clause_words}); consider adding a comma or period"
            )

    wc = count_words(cleaned)
    return {
        "pass": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "stats": {
            "char_count": len(cleaned),
            "word_count": wc,
            "estimated_duration_sec": round(estimate_vn_duration_sec(cleaned), 2),
        },
    }


def check_segments(segments: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Audit a sequence of {id, text} segments with per-segment error reporting."""
    all_errors: List[str] = []
    all_warnings: List[str] = []
    total_chars = 0
    total_words = 0
    seg_count = 0

    for idx, seg in enumerate(segments, 1):
        seg_count += 1
        seg_id = str(seg.get("id") or f"seg_{idx:02d}")
        text = str(seg.get("text") or "")
        res = check_vn_tts(text)
        total_chars += res["stats"]["char_count"]
        total_words += res["stats"]["word_count"]
        for err in res["errors"]:
            all_errors.append(f"[{seg_id}] {err}")
        for warn in res["warnings"]:
            all_warnings.append(f"[{seg_id}] {warn}")

    if seg_count == 0:
        all_errors.append("empty_segments: no narration segments provided")

    return {
        "pass": len(all_errors) == 0,
        "errors": all_errors,
        "warnings": all_warnings,
        "segment_count": seg_count,
        "stats": {
            "char_count": total_chars,
            "word_count": total_words,
            "estimated_duration_sec": round((total_words / 155.0) * 60.0, 2) if total_words else 0.0,
        },
    }


# ---------- Normalizer ----------

_DATE_DMY_RE = re.compile(r"(?<!\w)(?:ngày\s+)?(\d{1,2})/(\d{1,2})/(\d{4})(?!\w)", re.IGNORECASE)
_NORM_RANGE_RE = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)*)\s*[-–—]\s*(\d+(?:[.,]\d+)*)\s*(%)?(?!\w)")
_NORM_FRAC_RE = re.compile(r"(?<!\w)(\d+)\s*/\s*(\d+)(?!\w)")
_NORM_THOUSANDS_RE = re.compile(r"(?<!\w)(\d{1,3}(?:\.\d{3})+)\s*(%)?(?!\w)")
_NORM_DECIMAL_RE = re.compile(r"(?<!\w)(\d+(?:\.\d{3})*,\d+|\d+\.\d+)\s*(%)?(?!\w)")
_NORM_INT_RE = re.compile(r"(?<!\w)(\d+)\s*(%)?(?!\w)")


def normalize_vn_tts(text: str, thousand_word: str = "ngàn") -> str:
    """Normalize Vietnamese narration text into broadcast-ready OmniVoice prose.

    Converts:
      - 'phẩy' -> 'phảy'
      - Known uppercase acronyms (TP.HCM, ĐBSCL, USD, GDP, AI, API, CEO, TEU, ...)
      - Dates dd/mm/yyyy -> 'ngày ... tháng ... năm ...'
      - Hyphen/dash ranges (4-6, 4.500-6.000, 2,5-3,5%) -> 'từ ... đến ...'
      - Fractions (3/4) -> 'ba phần tư'
      - Thousands-grouped integers (24.845), decimals (2,7%), and integers (2026)
      - Stray '%' -> 'phần trăm'
    """
    out = (text or "").replace("\r\n", "\n").replace("\r", "\n")

    # 1. Replace 'phẩy' -> 'phảy' preserving initial capitalization.
    out = _PHAY_WRONG_RE.sub(
        lambda m: "Phảy" if m.group(0)[0].isupper() else "phảy",
        out,
    )

    # 2. Replace known uppercase acronyms (longest first, before digit expansion so B2B/B2C expand cleanly).
    for _, spoken, rx in _SORTED_ACRONYMS:
        out = rx.sub(spoken, out)
    out = _TE_E_U_RE.sub("tiu", out)

    # 3. Expand dd/mm/yyyy dates (avoiding duplicated "ngày ngày").
    def _repl_date(m: re.Match) -> str:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= d <= 31 and 1 <= mo <= 12:
            prefix = "Ngày" if m.group(0).startswith("N") else "ngày"
            return (
                f"{prefix} {vn_int_to_words(d, thousand_word=thousand_word)} "
                f"tháng {vn_int_to_words(mo, thousand_word=thousand_word)} "
                f"năm {vn_int_to_words(y, thousand_word=thousand_word)}"
            )
        return m.group(0)

    out = _DATE_DMY_RE.sub(_repl_date, out)

    # 4. Expand numeric ranges with optional trailing '%'.
    def _repl_range(m: re.Match) -> str:
        words = vn_range_to_words(m.group(1), m.group(2), thousand_word=thousand_word)
        return f"{words} phần trăm" if m.group(3) else words

    out = _NORM_RANGE_RE.sub(_repl_range, out)

    # 5. Expand fractions (e.g. 3/4 -> ba phần tư).
    def _repl_frac(m: re.Match) -> str:
        if int(m.group(2)) == 0:
            return m.group(0)
        return vn_fraction_to_words(m.group(0))

    out = _NORM_FRAC_RE.sub(_repl_frac, out)

    # 6. Expand Vietnamese thousands-grouped integers (e.g. 24.845, 1.200.000).
    def _repl_thousands(m: re.Match) -> str:
        words = vn_int_to_words(int(m.group(1).replace(".", "")), thousand_word=thousand_word)
        return f"{words} phần trăm" if m.group(2) else words

    out = _NORM_THOUSANDS_RE.sub(_repl_thousands, out)

    # 7. Expand decimals (e.g. 2,7%, 1,07, 3.14).
    def _repl_decimal(m: re.Match) -> str:
        words = vn_decimal_to_words(m.group(1), thousand_word=thousand_word)
        return f"{words} phần trăm" if m.group(2) else words

    out = _NORM_DECIMAL_RE.sub(_repl_decimal, out)

    # 8. Expand remaining bare integers (with optional '%').
    def _repl_int(m: re.Match) -> str:
        words = vn_int_to_words(int(m.group(1)), thousand_word=thousand_word)
        return f"{words} phần trăm" if m.group(2) else words

    out = _NORM_INT_RE.sub(_repl_int, out)

    # 9. Replace any stray '%' symbol.
    out = out.replace("%", " phần trăm ")

    # 10. Clean horizontal whitespace while keeping intentional line breaks.
    lines = []
    for line in out.split("\n"):
        cleaned_line = re.sub(r"[ \t]{2,}", " ", line).strip()
        cleaned_line = re.sub(r"\s+([,.;:!?])", r"\1", cleaned_line)
        lines.append(cleaned_line)
    return "\n".join(lines).strip()


# ---------- CLI Entrypoint ----------

def _load_cli_input(path: Path) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
    raw = path.read_text(encoding="utf-8-sig")
    stripped = raw.strip()
    if path.suffix.lower() == ".json" or stripped.startswith(("[", "{")):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            if path.suffix.lower() == ".json":
                raise
            return raw, None
        if isinstance(data, list):
            segs: List[Dict[str, Any]] = []
            for idx, item in enumerate(data, 1):
                if isinstance(item, dict):
                    segs.append({
                        "id": str(item.get("id") or f"seg_{idx:02d}"),
                        "text": str(item.get("text") if item.get("text") is not None else item.get("tts") or ""),
                    })
                elif isinstance(item, str):
                    segs.append({"id": f"seg_{idx:02d}", "text": item})
            return raw, segs
        if isinstance(data, dict):
            if isinstance(data.get("segments"), list):
                segs = [
                    {
                        "id": str(it.get("id") or f"seg_{i:02d}") if isinstance(it, dict) else f"seg_{i:02d}",
                        "text": str(it.get("text") or it.get("tts") or "") if isinstance(it, dict) else str(it),
                    }
                    for i, it in enumerate(data["segments"], 1)
                ]
                return raw, segs
            if isinstance(data.get("text"), str):
                return data["text"], None
    return raw, None


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Vietnamese Broadcast TTS Guard & Normalizer")
    ap.add_argument("input_file", nargs="?", help="Path to plain-text or JSON segment script")
    ap.add_argument("--text", default="", help="Inline Vietnamese text to check or normalize")
    ap.add_argument("--normalize", action="store_true", help="Normalize input text and verify guard compliance")
    ap.add_argument("--out", default="", help="Optional output path when used with --normalize")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON audit result")
    args = ap.parse_args(argv)

    if not args.input_file and not args.text:
        ap.error("Provide an input_file or --text")

    segments: Optional[List[Dict[str, Any]]] = None
    if args.text:
        raw_text = args.text
    else:
        raw_text, segments = _load_cli_input(Path(args.input_file))

    if args.normalize:
        if segments is not None:
            norm_segs = [{"id": s["id"], "text": normalize_vn_tts(s["text"])} for s in segments]
            res = check_segments(norm_segs)
            rendered = json.dumps(norm_segs, ensure_ascii=False, indent=2)
        else:
            norm_text = normalize_vn_tts(raw_text)
            res = check_vn_tts(norm_text)
            rendered = norm_text

        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(rendered + "\n", encoding="utf-8")
        elif args.json:
            print(json.dumps({"normalized": rendered, "audit": res}, ensure_ascii=False, indent=2))
        else:
            print(rendered)
        sys.exit(0 if res["pass"] else 1)

    res = check_segments(segments) if segments is not None else check_vn_tts(raw_text)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for err in res["errors"]:
            print(f"VN_TTS_ERROR: {err}", file=sys.stderr)
        for warn in res["warnings"]:
            print(f"VN_TTS_WARN: {warn}", file=sys.stderr)
        print(
            f"VN_TTS_GUARD: {'PASS' if res['pass'] else 'FAIL'} "
            f"errors={len(res['errors'])} warnings={len(res['warnings'])}"
        )
    sys.exit(0 if res["pass"] else 1)


if __name__ == "__main__":
    main()
