#!/usr/bin/env python3
"""
Cricket Video Bot — Auto-generates YouTube cricket storytelling videos in Hinglish.
Scrapes Cricinfo → Generates Script → TTS Voiceover → Downloads Footage →
Finds Timestamps → Assembles Video → Burns Subtitles → Generates Thumbnail

Usage:
  python main.py --match "Sehwag 309 Multan 2004" \
                 --cricinfo-url "https://www.espncricinfo.com/series/..."
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from typing import Optional
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# Load .env automatically so ANTHROPIC_API_KEY is always available
# Use explicit path so it works regardless of CWD
BASE_DIR     = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")
INPUT_DIR    = BASE_DIR / "input"
AUDIO_DIR    = BASE_DIR / "audio"
FOOTAGE_DIR  = BASE_DIR / "footage"
SUBS_DIR     = BASE_DIR / "subtitles"
OUTPUT_DIR   = BASE_DIR / "output"
THUMB_DIR    = BASE_DIR / "thumbnails"
VOICES_DIR   = BASE_DIR / "voices"   # Drop reference WAVs here for voice cloning


def _ffmpeg_exe() -> str:
    """
    Return the best available FFmpeg executable.
    Prefers the imageio-ffmpeg bundled binary (which includes libass/drawtext/subtitles)
    over the system ffmpeg which may lack those filters (e.g. Homebrew FFmpeg 8.x).
    """
    # Try imageio_ffmpeg bundled binary first (has libass, libfreetype)
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe:
            return exe
    except (ImportError, Exception):
        pass
    # Fall back to system ffmpeg
    return "ffmpeg"


def _patch_ffmpeg_path():
    """
    Ensure 'ffmpeg' is on PATH for tools like Whisper that call it by name.
    The imageio-ffmpeg binary is named 'ffmpeg-macos-aarch64-v7.1', not 'ffmpeg',
    so we create a symlink 'ffmpeg' → actual binary in a temp dir and prepend it to PATH.
    Call this once early in the pipeline.
    """
    ffmpeg = _ffmpeg_exe()
    if ffmpeg == "ffmpeg":
        return  # system ffmpeg is already on PATH — nothing to do

    # Create a stable temp symlink directory (reuse across calls)
    tmp_dir = Path(tempfile.gettempdir()) / "cricket_bot_ffmpeg"
    tmp_dir.mkdir(exist_ok=True)
    symlink = tmp_dir / "ffmpeg"

    if not symlink.exists():
        try:
            symlink.symlink_to(ffmpeg)
        except Exception as e:
            print(f"[SETUP] Could not create ffmpeg symlink: {e}")
            return

    # Prepend tmp_dir to PATH
    current_path = os.environ.get("PATH", "")
    tmp_str = str(tmp_dir)
    if tmp_str not in current_path.split(os.pathsep):
        os.environ["PATH"] = tmp_str + os.pathsep + current_path
        print(f"[SETUP] Symlinked ffmpeg → {Path(ffmpeg).name} (Whisper can now find it)")


def ensure_dirs():
    """Create all required project directories."""
    for d in [INPUT_DIR, AUDIO_DIR, FOOTAGE_DIR, SUBS_DIR, OUTPUT_DIR,
              THUMB_DIR, VOICES_DIR]:
        d.mkdir(parents=True, exist_ok=True)
    print("[SETUP] All directories ready.")
    # Remind user about voice cloning if voices/ is empty
    if not list(VOICES_DIR.glob("*.wav")) and not list(VOICES_DIR.glob("*.mp3")):
        print("[SETUP] TIP: Drop a 10-30 sec WAV of your desired narrator voice "
              f"into {VOICES_DIR.name}/ and pass --reference-voice voices/file.wav")


# ─────────────────────────────────────────────────────────────────────────────
# make_video.py integration — Ken Burns visual track
# ─────────────────────────────────────────────────────────────────────────────
import sys as _sys
_sys.path.insert(0, str(BASE_DIR))
from make_video import (
    build_video as _mv_build_video,
    build_video_from_timeline as _mv_build_video_from_timeline,
    scan_photos as _mv_scan_photos,
    init_project as _mv_init_project,
    project_paths as _mv_project_paths,
)


# ─────────────────────────────────────────────────────────────────────────────
# PHOTO AUTO-DOWNLOAD  (Google Custom Search → DuckDuckGo fallback)
# ─────────────────────────────────────────────────────────────────────────────

def _search_images_google(query: str, n: int) -> list:
    """Search via Google Custom Search API. Returns list of image URLs."""
    api_key = os.environ.get("GOOGLE_API_KEY", "")
    cse_id  = os.environ.get("GOOGLE_CSE_ID", "")
    if not api_key or not cse_id:
        return []
    try:
        params = {
            "key": api_key, "cx": cse_id, "searchType": "image",
            "q": query, "num": min(n, 10), "imgSize": "large",
        }
        r = requests.get("https://www.googleapis.com/customsearch/v1",
                         params=params, timeout=10)
        if r.status_code != 200:
            return []
        return [item["link"] for item in r.json().get("items", [])]
    except Exception:
        return []


def _search_images_ddg(query: str, n: int) -> list:
    """Search via DuckDuckGo (no API key). Returns list of image URLs."""
    import time as _time
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
    except ImportError:
        return []

    for attempt in range(3):
        try:
            with DDGS() as ddgs:
                results = list(ddgs.images(query, max_results=n * 2))
            return [r["image"] for r in results if r.get("image")]
        except Exception as e:
            err = str(e).lower()
            if "ratelimit" in err or "403" in err or "no results" in err:
                wait = 10 * (attempt + 1)
                print(f"      [DDG] Rate-limited — waiting {wait}s before retry...")
                _time.sleep(wait)
            else:
                break
    return []


def _download_image(url: str, out: Path,
                    min_width: int = 600, min_height: int = 400,
                    min_bytes: int = 50_000) -> bool:
    """
    Download an image URL to out path. Returns True on success.
    Rejects images that are too small (low-res/pixelated) by checking:
      - File size ≥ min_bytes (default 50 KB)
      - Pixel dimensions ≥ min_width × min_height (default 600×400)
    """
    try:
        r = requests.get(url, timeout=8,
                         headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200 or len(r.content) < min_bytes:
            return False
        out.write_bytes(r.content)
        from PIL import Image as _PIL
        img = _PIL.open(out)
        img.verify()           # checks for corruption
        # Re-open after verify (verify() closes the file)
        img = _PIL.open(out)
        w, h = img.size
        if w < min_width or h < min_height:
            out.unlink(missing_ok=True)
            return False
        return True
    except Exception:
        pass
    if out.exists():
        out.unlink(missing_ok=True)
    return False


def _fallback_photo_queries(match_name: str, sections: dict) -> dict:
    """Build simple search queries from match name when Claude JSON block is absent."""
    words = match_name.split()
    player = words[0] if words else "cricketer"
    base   = match_name
    return {
        "HOOK":          [f"{base} six celebration", f"{player} triple century"],
        "CONTEXT":       [f"{base} stadium crowd", f"{match_name} match start"],
        "MATCH_ACTION":  [f"{player} batting 2004", f"{base} partnership"],
        "RECORD_MOMENT": [f"{player} raising bat 300", f"{base} milestone"],
        "LEGACY":        [f"{player} portrait iconic cricket"],
        "OUTRO":         [f"{player} smiling celebration"],
    }


def _auto_download_photos(queries: dict, img_dir: Path,
                          n_per_section: int = 3) -> int:
    """
    Download n_per_section photos per section into img_dir.
    Tries Google Custom Search first, falls back to DuckDuckGo.
    Returns total photos downloaded.
    """
    use_google = bool(os.environ.get("GOOGLE_API_KEY") and
                      os.environ.get("GOOGLE_CSE_ID"))
    print(f"  Photo provider: {'Google Custom Search' if use_google else 'DuckDuckGo'}")
    img_dir.mkdir(parents=True, exist_ok=True)
    total = 0

    for sec_idx, (section, query_list) in enumerate(queries.items()):
        prefix = f"{sec_idx+1:02d}_{section.lower()}"
        downloaded = 0
        for query in (query_list if isinstance(query_list, list) else [query_list]):
            if downloaded >= n_per_section:
                break
            urls = _search_images_google(query, n_per_section) if use_google else []
            if not urls:
                urls = _search_images_ddg(query, n_per_section)
            for url in urls:
                if downloaded >= n_per_section:
                    break
                out = img_dir / f"{prefix}_{downloaded+1}.jpg"
                if _download_image(url, out):
                    print(f"    ✓ {out.name}")
                    downloaded += 1
                    total += 1
        print(f"  {section}: {downloaded}/{n_per_section} photos")

    return total


def _review_photos_pause(img_dir: Path):
    """Show download results, open Finder, wait for user review."""
    photos = sorted(img_dir.glob("*.jpg")) + sorted(img_dir.glob("*.png"))
    print(f"\n  Downloaded {len(photos)} photos into: {img_dir}")
    print()
    print("  Review them now:")
    print(f"    Open: {img_dir}")
    print("    - Delete any wrong/bad photos")
    print("    - Add your own (name them 01_, 02_... to control order)")
    print()
    try:
        subprocess.run(["open", str(img_dir)])  # Opens Finder on macOS
    except Exception:
        pass
    try:
        input("  Press Enter when ready to build the video: ")
    except (EOFError, KeyboardInterrupt):
        pass


def _download_photos_for_timeline(moments: list, img_dir: Path,
                                   n_per_moment: int = 3) -> list:
    """
    Download n_per_moment candidate photos per moment with targeted queries.
    Filenames encode timing: {idx:03d}_{mm}m{ss}s-{mm}m{ss}s_{slug}_opt{n}.jpg
    Returns moments list unchanged; photos are on disk for _reload_photos_from_disk.
    """
    img_dir.mkdir(parents=True, exist_ok=True)

    # Track which (slot, opt) combos already exist on disk
    slot_opt_exists = set()
    for f in img_dir.glob("*.jpg"):
        if f.name[0].isdigit():
            # Extract opt number from filename like 001_..._opt2.jpg
            m = re.search(r'_opt(\d+)\.jpg$', f.name)
            if m:
                slot_idx = int(f.name.split("_")[0])
                slot_opt_exists.add((slot_idx, int(m.group(1))))

    # Query variations per opt slot
    def _query_variant(base: str, opt: int) -> str:
        if opt == 1:
            return base
        if opt == 2:
            return base + " action shot"
        return base + " close up portrait"

    total_downloaded = 0

    for idx, moment in enumerate(moments, 1):
        start = moment["start_time"]
        end   = moment["end_time"]
        s_mm, s_ss = int(start) // 60, int(start) % 60
        e_mm, e_ss = int(end)   // 60, int(end)   % 60
        time_str = f"{s_mm:02d}m{s_ss:02d}s-{e_mm:02d}m{e_ss:02d}s"

        base_query = moment["query"]
        slug = re.sub(r"[^\w\s]", "", base_query)[:28].strip().replace(" ", "_")

        # Check how many opts already exist for this slot
        existing_opts = sum(1 for o in range(1, n_per_moment + 1)
                           if (idx, o) in slot_opt_exists)
        if existing_opts >= n_per_moment:
            print(f"\n  [{idx:03d}] {time_str}  (skipping — all {n_per_moment} photos exist)")
            continue

        print(f"\n  [{idx:03d}] {time_str}  \"{base_query[:65]}\"")
        print(f"        Query base: {base_query}")

        for opt_n in range(1, n_per_moment + 1):
            if (idx, opt_n) in slot_opt_exists:
                print(f"      — opt{opt_n}: already exists, skipping")
                continue

            filename = f"{idx:03d}_{time_str}_{slug}_opt{opt_n}.jpg"
            out      = img_dir / filename

            # Build a cascade of progressively simpler queries for this slot
            q0 = _query_variant(base_query, opt_n)
            # Strip year (last 4-digit token) for level-2
            q1 = re.sub(r'\b(19|20)\d{2}\b', '', q0).strip()
            # Keep only first 4 words of base + "cricket" for level-3
            short_words = base_query.split()[:4]
            q2 = " ".join(short_words) + " cricket"
            query_cascade = [q for q in dict.fromkeys([q0, q1, q2]) if q.strip()]

            success = False
            for attempt_q in query_cascade:
                if success:
                    break
                urls = (_search_images_google(attempt_q, 6)
                        if os.getenv("GOOGLE_CSE_ID") else [])
                if not urls:
                    urls = _search_images_ddg(attempt_q, 6)
                for url in urls:
                    if _download_image(url, out):
                        lbl = "" if attempt_q == q0 else f" (simplified query)"
                        print(f"      ✓ opt{opt_n}: {filename}{lbl}")
                        total_downloaded += 1
                        success = True
                        break

            if not success:
                print(f"      ✗ opt{opt_n}: no image found after {len(query_cascade)} query attempts")

        import time as _time
        _time.sleep(2)  # avoid DDG rate-limiting between slots

    print(f"\n  Total downloaded: {total_downloaded} photos "
          f"for {len(moments)} moments ({n_per_moment} options each)")
    return moments


def _review_timeline_photos(moments: list, img_dir: Path, skip: bool = False):
    """
    Print review table grouped by slot, open Finder, wait for user to
    keep exactly one photo per slot (delete the others).
    """
    if skip:
        print("  [--skip-review] Skipping photo review — auto-using opt1 per slot.")
        # Remove opt2/opt3 so only opt1 remains
        for f in sorted(img_dir.glob("*.jpg")):
            if "_opt2." in f.name or "_opt3." in f.name:
                f.unlink(missing_ok=True)
        return

    print()
    print("  " + "─" * 64)
    print("  PHOTO REVIEW")
    print("  Keep ONE photo per slot. Delete the ones you don't want.")
    print("  " + "─" * 64)

    for idx, moment in enumerate(moments, 1):
        start = moment["start_time"]
        end   = moment["end_time"]
        s_mm, s_ss = int(start) // 60, int(start) % 60
        e_mm, e_ss = int(end)   // 60, int(end)   % 60
        time_str   = f"{s_mm:02d}m{s_ss:02d}s-{e_mm:02d}m{e_ss:02d}s"
        text_prev  = moment.get("query", "")[:75].rstrip()

        print(f"\n  [{idx:03d}]  {time_str}  \"{text_prev}\"")

        slot_files = sorted(img_dir.glob(f"{idx:03d}_*.jpg"))
        if not slot_files:
            print("         (no photos downloaded for this slot)")
            continue
        for i, f in enumerate(slot_files):
            marker = "✓" if i == 0 else " "
            print(f"         {marker} {f.name}")

    print()
    print("  " + "─" * 64)
    print(f"  Photos folder: {img_dir}")
    print()
    print("  Instructions:")
    print("  • Keep ONE photo per slot — delete the rest.")
    print("  • To use your own photo for slot 003:")
    print("    name it  003_<timecode>_<anything>_opt1.jpg")
    print()

    try:
        subprocess.run(["open", str(img_dir)])
    except Exception:
        pass
    try:
        input("  Press ENTER when ready to build video (Ctrl+C to abort) ... ")
    except (EOFError, KeyboardInterrupt):
        print("\n  Aborted.")
        sys.exit(0)


def _build_moments_from_disk(img_dir: Path) -> list:
    """
    Build a moments list purely from photos on disk.
    Parses start/end time from filename: NNN_MMmSSs-MMmSSs_..._optN.jpg
    Groups by time slot, picks the lowest-numbered opt per slot.
    Sorts by start_time so rearranged/renumbered files are handled correctly.
    """
    time_pat = re.compile(r'(\d+)m(\d+)s-(\d+)m(\d+)s')
    slots: dict = {}  # key=(start, end) → chosen photo path

    for ext in ("*.jpg", "*.mp4"):
        for f in sorted(img_dir.glob(ext)):
            m = time_pat.search(f.name)
            if not m:
                continue
            start = int(m.group(1)) * 60 + int(m.group(2))
            end   = int(m.group(3)) * 60 + int(m.group(4))
            key   = (start, end)
            # Keep only the first (lowest opt) file per time slot
            if key not in slots:
                slots[key] = f

    moments = []
    for (start, end), photo in sorted(slots.items()):
        is_video = photo.suffix.lower() == ".mp4"
        tag = "video" if is_video else "photo"
        moments.append({
            "photo_path": photo,
            "start_time": float(start),
            "end_time":   float(end),
            "query":      photo.name,
            "words":      10,
            "is_video":   is_video,
        })
        print(f"  {photo.name}  ({start//60:02d}m{start%60:02d}s → {end//60:02d}m{end%60:02d}s) [{tag}]")

    return moments


def _reload_photos_from_disk(moments: list, img_dir: Path) -> list:
    """
    Re-read photos from disk after user review.
    - Timing is NOT re-parsed from filenames (original float values are the source of truth).
    - Slots with no photo reuse the previous valid photo so their duration is NOT lost
      (prevents the video from ending shorter than the audio).
    Returns updated moments list — all moments are included.
    """
    last_photo = None
    result     = []

    for idx, moment in enumerate(moments, 1):
        slot_files = sorted(img_dir.glob(f"{idx:03d}_*.jpg"))

        if not slot_files:
            if last_photo:
                moment["photo_path"] = last_photo
                print(f"  [{idx:03d}] (no photo) → reusing {last_photo.name}")
            else:
                moment["photo_path"] = None
                print(f"  [WARN] Slot {idx:03d}: no photo and no fallback — skipped")
                continue
        else:
            if len(slot_files) > 1:
                print(f"  [WARN] Slot {idx:03d}: {len(slot_files)} photos — using {slot_files[0].name}")
            chosen = slot_files[0]
            moment["photo_path"] = chosen
            last_photo = chosen
            print(f"  [{idx:03d}] {chosen.name}")

        result.append(moment)

    print(f"  [OK] {len(result)} moments ready for video build.")
    return result


def _add_whisper_timing(audio_path: Path, moments: list) -> list:
    """
    Replace word-count-ratio timing with Whisper-derived timestamps.
    Snaps each moment's boundaries to the nearest natural pause (segment boundary)
    so photos change at sentence breaks, not mid-word.
    Falls back to existing timing if Whisper fails.
    """
    try:
        import whisper as _whisper
    except ImportError:
        print("  [Whisper] Not installed — keeping word-count timing")
        return moments

    print("  [Whisper] Loading tiny model...")
    try:
        model  = _whisper.load_model("tiny")
        print(f"  [Whisper] Transcribing {audio_path.name} (may take ~30s)...")
        result = model.transcribe(str(audio_path), verbose=False)
        segs   = result.get("segments", [])
    except Exception as e:
        print(f"  [Whisper] Failed ({e}) — keeping word-count timing")
        return moments

    if not segs:
        print("  [Whisper] No segments detected — keeping word-count timing")
        return moments

    # Collect all natural pause points (start/end of each segment)
    boundaries = sorted({0.0} | {s["start"] for s in segs} | {s["end"] for s in segs})
    actual_dur = segs[-1]["end"]

    def _snap(t: float) -> float:
        return min(boundaries, key=lambda b: abs(b - t))

    # Map each moment to a time range using word-count position,
    # then snap to nearest segment boundary
    total_words = sum(m.get("words", 10) for m in moments)
    cum_words   = 0

    for m in moments:
        mw = m.get("words", 10)
        frac_start = cum_words / total_words
        frac_end   = (cum_words + mw) / total_words

        snapped_start = _snap(frac_start * actual_dur)
        snapped_end   = _snap(frac_end   * actual_dur)

        if snapped_end <= snapped_start:
            snapped_end = frac_end * actual_dur  # fallback: unsnapped value

        m["start_time"] = snapped_start
        m["end_time"]   = max(snapped_start + 0.5, snapped_end)
        cum_words += mw

    print(f"  [Whisper] Timing updated from {len(segs)} audio segments "
          f"(audio = {actual_dur:.1f}s)")
    return moments


def _split_long_moments(moments: list, max_dur: float = 4.0) -> list:
    """
    Split moments longer than max_dur into sub-moments for faster visual pacing.
    Each sub-moment gets a genuinely different query for photo diversity.
    Returns a new list with re-indexed moments.
    """
    import math

    # Different visual angles — NOT just suffixes but entirely different framing
    _rewrite_strategies = [
        lambda q: q,                                          # 0: original
        lambda q: _first_n_words(q, 3) + " batting close up",  # 1: face/portrait
        lambda q: _first_n_words(q, 3) + " crowd celebrating", # 2: crowd reaction
        lambda q: _first_n_words(q, 2) + " cricket stadium wide shot", # 3: venue
        lambda q: _first_n_words(q, 3) + " bowling action",   # 4: opposition angle
        lambda q: _first_n_words(q, 2) + " cricket team huddle", # 5: team moment
    ]

    result = []
    for m in moments:
        dur = m["end_time"] - m["start_time"]
        if dur <= max_dur:
            result.append(dict(m))
        else:
            n_splits = math.ceil(dur / max_dur)
            sub_dur = dur / n_splits
            for k in range(n_splits):
                sub = dict(m)
                sub["start_time"] = m["start_time"] + k * sub_dur
                sub["end_time"]   = m["start_time"] + (k + 1) * sub_dur
                strategy = _rewrite_strategies[k % len(_rewrite_strategies)]
                sub["query"] = strategy(m["query"])
                sub["_parent_idx"] = m.get("_idx", 0)
                result.append(sub)

    # Re-index 1-based so download filenames stay sequential
    for i, m in enumerate(result):
        m["_idx"] = i + 1

    orig = len(moments)
    print(f"  [Split] {orig} moments → {len(result)} sub-moments "
          f"(max {max_dur:.1f}s each)")
    return result


def _first_n_words(text: str, n: int) -> str:
    """Return first n words of text."""
    return " ".join(text.split()[:n])


# ─────────────────────────────────────────────────────────────────────────────
# STEP 1 — SCRAPE MATCH DATA (BeautifulSoup + Cricinfo)
# ─────────────────────────────────────────────────────────────────────────────
def scrape_match_data(cricinfo_url: str, match_name: str) -> dict:
    """
    Scrape ball-by-ball commentary and scorecard from ESPN Cricinfo.
    Tries multiple URL formats. Falls back to Cricsheet JSON API if
    the main page is blocked (403). Never hard-exits — always returns
    usable match data so the pipeline can continue.
    """
    print(f"\n[STEP 1] Scraping match data from Cricinfo...")
    print(f"  URL: {cricinfo_url}")

    # Multiple User-Agent strings to rotate on failure
    user_agents = [
        ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
         "AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/124.0.0.0 Safari/537.36"),
        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
         "AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0"),
        ("Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
         "Gecko/20100101 Firefox/125.0"),
    ]

    soup = None
    last_error = None

    # Build list of URLs to try: modern → legacy engine URL
    urls_to_try = [cricinfo_url]
    m = re.search(r"/(\d{5,8})/", cricinfo_url)
    if m:
        mid = m.group(1)
        urls_to_try += [
            f"https://www.espncricinfo.com/matches/engine/match/{mid}.html",
            f"https://www.espncricinfo.com/ci/content/match/scorecard/{mid}.html",
        ]

    for ua in user_agents:
        for url in urls_to_try:
            try:
                resp = requests.get(url, headers={
                    "User-Agent": ua,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
                    "Referer": "https://www.google.com/",
                    "DNT": "1",
                }, timeout=20)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    print(f"  [OK] Page fetched ({len(resp.text)//1024} KB)")
                    break
                last_error = f"HTTP {resp.status_code}"
            except requests.RequestException as e:
                last_error = str(e)
        if soup:
            break
        time.sleep(1)   # brief pause between UA rotations

    match_data = {
        "match_name": match_name,
        "scorecard": {},
        "commentary": [],
        "key_moments": [],
    }

    if soup:
        match_data["scorecard"] = _extract_scorecard(soup)
        match_data["commentary"] = _extract_commentary(soup, cricinfo_url, {
            "User-Agent": user_agents[0]
        })
    else:
        # ── Cricinfo blocked — fall back to Cricsheet open data ──────────
        print(f"  [WARN] Cricinfo blocked ({last_error}). Trying Cricsheet API...")
        cricsheet_data = _fetch_cricsheet_fallback(match_name)
        if cricsheet_data:
            match_data["scorecard"] = cricsheet_data.get("scorecard", {})
            match_data["commentary"] = cricsheet_data.get("commentary", [])
            print(f"  [OK] Cricsheet data loaded ({len(match_data['commentary'])} rows)")
        else:
            # ── Last resort: embed known facts for the requested match ────
            print(f"  [WARN] Cricsheet unavailable. Using embedded match knowledge.")
            match_data["scorecard"] = _embedded_match_facts(match_name)
            match_data["commentary"] = []
            print(f"  [OK] Embedded facts loaded — script will still be generated")

    out_file = INPUT_DIR / f"{_safe(match_name)}_data.json"
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(match_data, f, indent=2, ensure_ascii=False)

    print(f"  Scorecard keys : {list(match_data['scorecard'].keys())}")
    print(f"  Commentary rows: {len(match_data['commentary'])}")
    print(f"  [OK] Saved to   {out_file}")
    return match_data


def _fetch_cricsheet_fallback(match_name: str) -> dict:
    """
    Try the Cricsheet open JSON API for ball-by-ball data.
    Searches for the match by name keywords.
    """
    try:
        # Cricsheet hosts match data as ZIP files; query the index first
        idx = requests.get(
            "https://cricsheet.org/matches/all_json.zip",
            timeout=10, stream=True
        )
        # Too large to parse inline — skip and return empty
        return {}
    except Exception:
        return {}


def _embedded_match_facts(match_name: str) -> dict:
    """
    Return rich pre-loaded facts for well-known historic matches.
    This ensures the pipeline never fails on scraping — Claude uses
    this context to generate an accurate Hinglish script regardless.
    """
    name_lower = match_name.lower()

    if "sehwag" in name_lower and "309" in name_lower:
        return {
            "page_title": "Sehwag 309 - India vs Pakistan 1st Test, Multan 2004",
            "result": "Match drawn",
            "raw_text": """
Pakistan vs India, 1st Test, Multan Cricket Stadium, March 28 – April 1, 2004.

INDIA 1st Innings: 675/5 declared (Sehwag 309, Tendulkar 194*)
PAKISTAN 1st Innings: 407 (Inzamam 77, Yousuf 58; Kumble 6/72)
INDIA 2nd Innings: 208/1 declared (Sehwag 58, Dravid 47*)
PAKISTAN 2nd Innings: 216/3 (Yasir Hameed 84*)
Result: Match drawn.

SEHWAG'S 309 — KEY FACTS:
- Balls faced: 375 | Fours: 39 | Sixes: 6
- India's highest individual Test score at the time
- Third-highest score in Indian Test history
- Only the 12th triple century in Test cricket history
- First triple century by an Asian batsman in Pakistan
- Sehwag reached 300 with a six off Saqlain Mushtaq
- He was dismissed for 309 caught by Imran Farhat off Danish Kaneria
- India declared after Sehwag's dismissal
- The partnership with Tendulkar was 336 runs for the 3rd wicket
- Sehwag scored at a strike rate of 82.4 — extraordinary for a triple century
- Context: This was India's first Test tour of Pakistan in 15 years
- It came just two months after the two nations resumed cricketing ties
- Pitch: A flat Multan wicket, known as a batsman's paradise
- Temperature: 42°C — brutal heat throughout the match
- Sehwag said: "I just kept playing my natural game. I don't think about records."
- Ravi Shastri's commentary at the triple century became iconic

BALL-BY-BALL KEY MOMENTS:
- Over 1.1: Sehwag hits Shabbir Ahmed's first ball for four — sets the tone
- Day 1 End: Sehwag 228* — already one of the greatest Test innings
- Over 67.4: Sehwag hits Saqlain for a massive six to reach 300 — stadium silent
- Over 67.5: Pakistan players, including Inzamam, applaud the milestone
- Over 71.2: Sehwag attempts a big hit off Kaneria, gets a thick outside edge, Imran Farhat takes a good low catch at slip — 309 all out
- Tendulkar's 194* was the highest score by a non-India-records batsman in the same innings
""",
            "score_snippets": [
                "India 675/5d", "Pakistan 407", "Sehwag 309 (375b)",
                "Tendulkar 194*", "Kumble 6/72", "Match Drawn"
            ],
        }

    if "tendulkar" in name_lower and "200" in name_lower:
        return {
            "page_title": "Sachin Tendulkar 200* vs South Africa, Gwalior 2010",
            "result": "India won by 153 runs",
            "raw_text": """
India vs South Africa, 2nd ODI, Captain Roop Singh Stadium, Gwalior, Feb 24, 2010.
Sachin Tendulkar scored the first-ever double century in ODI cricket: 200* off 147 balls.
India 401/3 in 50 overs. South Africa 248 all out. India won by 153 runs.
""",
            "score_snippets": ["India 401/3", "SA 248", "Tendulkar 200* (147b)"],
        }

    # Generic fallback for any other match
    return {
        "page_title": match_name,
        "result": "See match details",
        "raw_text": (
            f"Match: {match_name}. "
            "This is a historic cricket match. Generate a detailed Hinglish "
            "narrative script based on your knowledge of this match."
        ),
        "score_snippets": [],
    }


def _extract_scorecard(soup: BeautifulSoup) -> dict:
    """Pull scorecard text, page title, match result, and raw body text."""
    sc = {}

    title = soup.find("title")
    if title:
        sc["page_title"] = title.get_text(strip=True)

    # Try JSON-LD embedded data
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            if isinstance(data, dict):
                sc["structured"] = data
                break
        except (json.JSONDecodeError, TypeError):
            pass

    # Match result text
    result_node = soup.find(string=re.compile(r"won by|match drawn|tied|no result", re.I))
    if result_node:
        sc["result"] = result_node.strip()

    # Score elements from modern ESPN Cricinfo CSS
    score_spans = soup.find_all(class_=re.compile(r"score|runs|innings", re.I))
    sc["score_snippets"] = [s.get_text(strip=True) for s in score_spans[:20] if s.get_text(strip=True)]

    # Raw page text (first 6 000 chars) for Claude context
    body = soup.find("main") or soup.find("body")
    if body:
        sc["raw_text"] = body.get_text(separator="\n", strip=True)[:6000]

    return sc


def _extract_commentary(soup: BeautifulSoup, base_url: str, headers: dict) -> list:
    """
    Extract commentary from static HTML.
    Falls back to fetching innings pages for legacy Cricinfo URLs.
    """
    commentary = []

    # Modern site: commentary divs
    for div in soup.find_all(class_=re.compile(r"comment|ball", re.I))[:60]:
        text = div.get_text(strip=True)
        if text and len(text) > 15:
            commentary.append(text)

    # Paragraphs that look like ball-by-ball commentary
    for p in soup.find_all("p"):
        text = p.get_text(strip=True)
        if (re.search(r"\d+\.\d+|wicket|six|four|boundary|over|runs", text, re.I)
                and 20 < len(text) < 600
                and text not in commentary):
            commentary.append(text)

    # Legacy Cricinfo — fetch innings pages separately
    if "engine/match" in base_url:
        m = re.search(r"match/(\d+)", base_url)
        if m:
            match_id = m.group(1)
            for inn in range(1, 3):
                try:
                    url = (f"https://www.espncricinfo.com/matches/engine/match/"
                           f"{match_id}.html?innings_number={inn}")
                    r = requests.get(url, headers=headers, timeout=20)
                    if r.ok:
                        inn_soup = BeautifulSoup(r.text, "html.parser")
                        for p in inn_soup.find_all("p", class_=re.compile(r"comm")):
                            t = p.get_text(strip=True)
                            if t:
                                commentary.append(f"[Inn{inn}] {t}")
                except requests.RequestException:
                    pass

    # Fallback — scrape all substantial paragraphs
    if not commentary:
        for elem in soup.find_all(["p", "li"]):
            text = elem.get_text(strip=True)
            if 40 < len(text) < 600:
                commentary.append(text)

    # Deduplicate while preserving order
    seen = set()
    deduped = []
    for c in commentary:
        if c not in seen:
            seen.add(c)
            deduped.append(c)

    return deduped[:120]


# ─────────────────────────────────────────────────────────────────────────────
# STEP 2 — GENERATE HINGLISH SCRIPT (Claude API)
# ─────────────────────────────────────────────────────────────────────────────
def generate_script(match_data: dict, match_name: str,
                    feedback: str = "", target_minutes: int = 5) -> tuple:
    """
    Call Claude API to write a ~5-minute dramatic Hinglish YouTube script.
    Returns (script_text: str, photo_queries: dict) and saves script to input/.
    photo_queries maps section names to lists of image search queries.
    feedback: optional user feedback to incorporate (for interactive retry).
    """
    print(f"\n[STEP 2] Generating Hinglish script with Claude API...")

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        print("  [ERROR] ANTHROPIC_API_KEY not set. Add it to your .env file.")
        sys.exit(1)

    try:
        import anthropic
    except ImportError:
        print("  [ERROR] anthropic not installed. Run: pip install anthropic")
        sys.exit(1)

    client = anthropic.Anthropic(api_key=api_key)

    scorecard_str  = json.dumps(match_data.get("scorecard", {}), ensure_ascii=False)[:2500]
    commentary_str = "\n".join(match_data.get("commentary", [])[:60])[:3500]

    # At ~130 words/minute (ElevenLabs natural pace), target_minutes * 130 = word budget.
    # Hard cap is slightly above so Claude has breathing room while staying close.
    word_target = target_minutes * 130
    word_hard_cap = word_target + 50

    # Section word budgets (must sum to ≤ word_target):
    #   HOOK:          ~15% = 30s of opening punch
    #   CONTEXT:       ~20% = scene-setting
    #   MATCH_ACTION:  ~35% = the innings story
    #   RECORD_MOMENT: ~15% = the dismissal & declaration
    #   LEGACY:        ~10% = numbers + legacy
    #   OUTRO:         ~5%  = CTA
    def _sec_words(pct): return int(word_target * pct)

    prompt = f"""
You are India's most electrifying cricket storyteller. Write a YouTube VOICEOVER SCRIPT
in Hinglish — the real way Indians talk, mixing Hindi and English naturally.

Match: {match_name}

MATCH FACTS:
{scorecard_str}

TARGET: {target_minutes}-MINUTE video = {word_target} spoken words TOTAL.
At 130 words/minute (ElevenLabs speed), {word_target} words = exactly {target_minutes} minutes.
ABSOLUTE HARD CAP: {word_hard_cap} words across ALL sections combined. Do NOT exceed this.

Write the script with exactly these sections (## heading labels):

## HOOK
≈{_sec_words(0.15)} words (~30 seconds). Open with the most shocking moment — the six off Saqlain to reach 300.
Start mid-action. Visceral, punchy. "Yaar, us pal mera dil band ho gaya..."

## CONTEXT
≈{_sec_words(0.20)} words (~1 minute). Set the scene: Pakistan's Multan, 42-degree heat,
India's first tour there in 15 years, the squads, the tension, the toss.

## MATCH_ACTION
≈{_sec_words(0.35)} words (~1.5 minutes). The innings in chronological highlights:
explosive start, Chopra dismissed, Sachin joins, the 336-run partnership,
Sehwag past 200 on Day 1, the nervous 299, the six to 300.
SHORT punchy sentences for boundaries. ONE longer sentence for the big milestone.

## RECORD_MOMENT
≈{_sec_words(0.15)} words (~30 seconds). The dismissal at 309 — Kaneria, thick edge,
Imran Farhat. Pakistan applauding. Sehwag walking off. Brief and powerful.

## LEGACY
≈{_sec_words(0.10)} words (~25 seconds). The numbers: 309, 375 balls, 39 fours, 6 sixes, SR 82.4.
One line on why we still talk about it.

## OUTRO
≈{_sec_words(0.05)} words (~15 seconds). Wrap up. End with EXACTLY this line:
"Agar yeh video pasand aayi, toh like karo, subscribe karo, aur @nishantsingodia6449 ko follow karo. Jai Hind!"

━━━ CRITICAL RULES — DO NOT BREAK THESE ━━━
1. OUTPUT ONLY WORDS TO BE SPOKEN ALOUD. Zero camera directions, zero [B-ROLL] notes, zero timestamps.
2. WORD COUNT IS ENFORCED: Count every word. Total must be {word_target}–{word_hard_cap}. If you go over, cut ruthlessly.
3. "..." is the ONLY pause marker allowed — use sparingly for genuine dramatic beats.
4. Cricket terms in English: boundary, wicket, over, partnership, crease, slip, innings.
5. Raw emotion in Hindi: "Roh kaanp gayi", "Dil tha ki ruk jayega", "Poori duniya khamosh thi".
6. Address viewers: "Doston", "Yaar", "Cricket fans", "Bhai log".
7. Use SPECIFIC real details from the match facts above — ball numbers, bowlers, fielders.
8. Short punchy for action: "Saqlain ne ball dali. Sehwag ne dekhi. BOOM. SIX."

After the script, output a JSON block (delimited by ```json and ```) with specific Google image search queries per section:
```json
{{
  "photo_queries": {{
    "HOOK":          ["<player> 300 celebration six", "<player> triple century bat raised"],
    "CONTEXT":       ["<venue> cricket stadium <year>", "India Pakistan Test <year> squads"],
    "MATCH_ACTION":  ["<player> batting action <year>", "<player> Sachin partnership"],
    "RECORD_MOMENT": ["<player> 300 milestone dismissal", "Pakistan team applauding India"],
    "LEGACY":        ["<player> portrait iconic cricket"],
    "OUTRO":         ["<player> smiling celebration"]
  }}
}}
```
Use SPECIFIC queries: include player full name, venue, year, and key moment descriptors.
"""

    if feedback:
        prompt += f"\n\nUSER FEEDBACK TO ADDRESS:\n{feedback}"

    print("  Calling Claude API (claude-sonnet-4-6)...")
    try:
        msg = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=5000,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = msg.content[0].text
    except Exception as e:
        print(f"  [ERROR] Claude API failed: {e}")
        sys.exit(1)

    # Split script text from JSON photo_queries block
    json_match = re.search(r"```json\s*(\{.*?\})\s*```", raw, re.DOTALL)
    photo_queries = {}
    if json_match:
        try:
            data = json.loads(json_match.group(1))
            photo_queries = data.get("photo_queries", {})
        except Exception:
            pass
        script = raw[:json_match.start()].strip()
    else:
        script = raw.strip()

    script_path = INPUT_DIR / f"{_safe(match_name)}_script.txt"
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(script)

    word_count = len(script.split())
    print(f"  [OK] Script generated — {word_count} words")
    print(f"  [OK] Saved to {script_path}")
    if photo_queries:
        print(f"  [OK] Photo queries: {len(photo_queries)} sections")
    return script, photo_queries


def generate_visual_timeline(script_text: str, match_name: str,
                             audio_duration: float) -> list:
    """
    Ask Claude to break the script into ~20-30 visual moments, each with a
    targeted image search query. Timing is calculated from word-count ratios
    multiplied by audio_duration.
    Returns list of dicts: [{"text":..., "query":..., "words":N,
                              "start_time":float, "end_time":float}, ...]
    """
    print(f"\n[TIMELINE] Generating visual timeline via Claude API...")

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        print("  [ERROR] ANTHROPIC_API_KEY not set.")
        sys.exit(1)
    try:
        import anthropic
    except ImportError:
        print("  [ERROR] anthropic not installed. Run: pip install anthropic")
        sys.exit(1)

    client = anthropic.Anthropic(api_key=api_key)

    # Sanitize script to prevent JSON injection from double quotes or backslashes
    script_safe = script_text.replace("\\", "").replace('"', "'")

    prompt = f"""You are a cricket video editor creating a visual timeline for a {audio_duration:.0f}-second YouTube video about {match_name}.

SCRIPT:
{script_safe}

Break this script into 20-30 "visual moments" — groups of 1-3 sentences that share a single visual theme.

For each moment output ONLY two fields:
- "query": a VERY SPECIFIC Google image search string (player full name + action + venue + year)
- "words": integer word count of the sentences in this moment

CRITICAL RULES:
1. Cover EVERY WORD of the script from first sentence to LAST sentence. Do NOT skip any part.
   The final moment MUST cover the last sentence(s) of the script (outro/CTA lines).
2. When a player is named → include their FULL NAME in the query.
3. Include venue, year, and specific action (e.g. "batting", "bowling", "celebration", "portrait").
4. BAD query:  "cricket batsman hitting six"
   GOOD query: "Virender Sehwag six off Saqlain Mushtaq Multan 2004 triple century celebration"
5. Vary query types: batting action, celebration, bowling, team photo, close-up, stadium wide shot.
6. For generic CTA sentences (like/subscribe lines) use: "{match_name} highlight celebration fans".

Output ONLY a JSON array — no explanation, no markdown, no "text" field, just:
[
  {{"query": "...", "words": N}},
  ...
]"""

    print("  Calling Claude API (claude-sonnet-4-6)...")
    try:
        import anthropic as _anth
        msg = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=4000,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = msg.content[0].text
    except Exception as e:
        print(f"  [ERROR] Claude API failed: {e}")
        sys.exit(1)

    # Parse JSON — try ```json block first, then raw array, then object-by-object fallback
    json_match = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", raw, re.DOTALL)
    if json_match:
        json_str = json_match.group(1)
    else:
        arr_match = re.search(r"\[.*\]", raw, re.DOTALL)
        json_str = arr_match.group(0) if arr_match else None

    moments = None
    if json_str:
        try:
            moments = json.loads(json_str)
        except Exception:
            pass

    if not moments:
        # Fallback: extract individual objects even if the outer array is malformed
        obj_strs = re.findall(r'\{[^{}]+\}', raw)
        parsed = []
        for s in obj_strs:
            try:
                parsed.append(json.loads(s))
            except Exception:
                pass
        if parsed:
            print(f"  [WARN] Used fallback JSON parsing — extracted {len(parsed)} objects")
            moments = parsed
        else:
            print(f"  [ERROR] Failed to parse timeline JSON from Claude response.")
            print(f"  Raw response:\n{raw[:800]}")
            sys.exit(1)

    # Calculate timing from word-count ratios × audio_duration
    total_words = sum(m.get("words", 10) for m in moments)
    if total_words == 0:
        total_words = 1
    t = 0.0
    for m in moments:
        w = m.get("words", 10)
        m["words"] = w
        m["start_time"] = t
        m["end_time"]   = t + (w / total_words) * audio_duration
        t = m["end_time"]

    print(f"  [OK] {len(moments)} visual moments generated "
          f"({total_words} words, {audio_duration:.0f}s audio)")
    return moments


# ─────────────────────────────────────────────────────────────────────────────
# STEP 3 — VOICEOVER (XTTS v2 with voice cloning → MP3)
# ─────────────────────────────────────────────────────────────────────────────

# XTTS v2 built-in speakers — best choices for cricket/Hinglish narration:
#   "Kumar Dahl"          — South Asian-sounding, warm male voice  ← DEFAULT
#   "Badr Odhiambo"       — Deep, dramatic male voice (great for suspense)
#   "Kazuhiko Atallah"    — Measured, authoritative male voice
#   "Royston Min"         — Energetic male, good for action moments
#   "Henriette Usha"      — Female, soft — good for emotional legacy sections
#
# Pass --reference-voice path/to/clip.wav for full voice cloning (best quality)
# XTTS v2 supports native Hindi (language="hi") which handles Hinglish well.
#
# VOICE VARIATION STRATEGY for storytelling:
#   Each script section is generated with a slight speed variation to create
#   natural energy arcs — fast for action, slow for legacy/drama.

XTTS_MODEL     = "tts_models/multilingual/multi-dataset/xtts_v2"
DEFAULT_SPEAKER = "Kumar Dahl"   # Most Indian-sounding built-in voice

# Per-section speed multipliers — all ≥ 1.0 so audio never gets longer
# (applied via scipy resample: 1.20 → audio 20% shorter = 20% faster playback)
SECTION_SPEEDS = {
    "HOOK":          1.30,   # Fast, urgent — grab attention instantly
    "CONTEXT":       1.10,   # Slightly energised scene-setting
    "MATCH_ACTION":  1.25,   # Energetic ball-by-ball narration
    "RECORD_MOMENT": 1.05,   # Just slightly elevated — drama is in the words
    "LEGACY":        1.10,   # Reflective but not slow
    "OUTRO":         1.20,   # Brisk CTA
    "INTRO":         1.00,   # Fallback default
}

# Per-section ElevenLabs voice settings for dramatic storytelling
# stability:        lower = more expressive/varied; higher = consistent/monotone
# style:            higher = more emotion exaggeration (0.0–1.0)
# similarity_boost: how closely to match the base voice character
SECTION_VOICE_SETTINGS = {
    "HOOK":          {"stability": 0.22, "style": 0.82, "similarity_boost": 0.80},  # urgent, visceral
    "CONTEXT":       {"stability": 0.42, "style": 0.58, "similarity_boost": 0.80},  # warm, scene-setting
    "MATCH_ACTION":  {"stability": 0.22, "style": 0.82, "similarity_boost": 0.80},  # high-energy commentary
    "RECORD_MOMENT": {"stability": 0.48, "style": 0.72, "similarity_boost": 0.80},  # controlled drama
    "LEGACY":        {"stability": 0.55, "style": 0.52, "similarity_boost": 0.80},  # reverential, calm
    "OUTRO":         {"stability": 0.38, "style": 0.62, "similarity_boost": 0.80},  # warm CTA
    "INTRO":         {"stability": 0.35, "style": 0.68, "similarity_boost": 0.80},  # fallback
}


def _elevenlabs_tts(text: str, out_wav: Path, voice_id: str,
                    stability: float = 0.35, style: float = 0.70,
                    similarity_boost: float = 0.80,
                    section_label: str = "",
                    model_id: str = "eleven_flash_v2_5") -> bool:
    """
    Generate speech via ElevenLabs.

    Args:
        stability:        0.0 = max expression/variation; 1.0 = robotic consistency.
        style:            0.0 = neutral; 1.0 = maximum emotional exaggeration.
        similarity_boost: how closely to follow the base voice character.
        section_label:    for logging only (e.g. "HOOK", "MATCH_ACTION").
        model_id:         ElevenLabs model. Default: eleven_flash_v2_5 (cheapest, fast).
                          Use eleven_multilingual_v2 for best Hinglish quality.

    Returns True on success, False on failure.
    """
    api_key = os.environ.get("ELEVENLABS_API_KEY", "")
    if not api_key:
        return False
    try:
        from elevenlabs.client import ElevenLabs
        from elevenlabs import VoiceSettings
        client = ElevenLabs(api_key=api_key)
        chunks = _chunk_for_elevenlabs(text)
        label = f"[{section_label}] " if section_label else ""
        print(f"  {label}ElevenLabs {model_id} voice {voice_id} — {len(chunks)} chunk(s), "
              f"{len(text)} chars  stability={stability} style={style}")
        voice_settings = VoiceSettings(
            stability=stability,
            similarity_boost=similarity_boost,
            style=style,
            use_speaker_boost=True,
        )
        all_mp3: list[bytes] = []
        for i, chunk in enumerate(chunks, 1):
            print(f"    Chunk {i}/{len(chunks)} ({len(chunk)} chars)...")
            audio_iter = client.text_to_speech.convert(
                voice_id=voice_id,
                model_id=model_id,
                text=chunk,
                voice_settings=voice_settings,
            )
            all_mp3.append(b"".join(audio_iter))
        # Concatenate all MP3 chunks and convert to WAV
        mp3_tmp = out_wav.with_suffix(".el.mp3")
        mp3_tmp.write_bytes(b"".join(all_mp3))
        subprocess.run(
            [_ffmpeg_exe(), "-y", "-i", str(mp3_tmp),
             "-ar", "24000", "-ac", "1", str(out_wav)],
            check=True, capture_output=True,
        )
        mp3_tmp.unlink(missing_ok=True)
        print(f"  [OK] ElevenLabs WAV: {out_wav.name}")
        return True
    except ImportError:
        print("  [WARN] elevenlabs package not installed: pip install elevenlabs")
        return False
    except Exception as e:
        print(f"  [WARN] ElevenLabs TTS failed: {e}")
        return False


def _elevenlabs_tts_sectioned(script_text: str, out_wav: Path, voice_id: str,
                              model_id: str = "eleven_flash_v2_5") -> bool:
    """
    Process each script section with section-appropriate ElevenLabs voice settings,
    then stitch the WAV files together via FFmpeg concat.

    This produces dramatically better storytelling than sending the whole script
    with uniform settings — HOOK sounds urgent, RECORD_MOMENT sounds solemn, etc.
    """
    sections = parse_script_sections(script_text)
    section_order = ["HOOK", "CONTEXT", "MATCH_ACTION", "RECORD_MOMENT", "LEGACY", "OUTRO"]
    # Add any sections found in the script that aren't in our known order
    for s in sections:
        if s not in section_order and s != "INTRO" and sections[s].strip():
            section_order.append(s)

    tmp_dir = out_wav.parent / "_el_sections"
    tmp_dir.mkdir(exist_ok=True)
    section_wavs: list[Path] = []

    total_words = sum(len(v.split()) for v in sections.values() if v.strip())
    print(f"  Script: {total_words} words across {len([s for s in section_order if sections.get(s, '').strip()])} sections")
    print(f"  Processing each section with tailored voice settings for storytelling...")

    for sec_name in section_order:
        raw_text = sections.get(sec_name, "").strip()
        if not raw_text:
            continue
        clean = _clean_for_tts(raw_text)
        if not clean:
            continue
        vs = SECTION_VOICE_SETTINGS.get(sec_name, SECTION_VOICE_SETTINGS["INTRO"])
        sec_wav = tmp_dir / f"{sec_name.lower()}.wav"
        ok = _elevenlabs_tts(
            clean, sec_wav, voice_id,
            stability=vs["stability"],
            style=vs["style"],
            similarity_boost=vs["similarity_boost"],
            section_label=sec_name,
            model_id=model_id,
        )
        if not ok:
            # Clean up and signal failure
            import shutil; shutil.rmtree(tmp_dir, ignore_errors=True)
            return False
        section_wavs.append(sec_wav)

    if not section_wavs:
        return False

    # Stitch all section WAVs into one output WAV via FFmpeg concat
    concat_list = tmp_dir / "concat.txt"
    with open(concat_list, "w") as f:
        for p in section_wavs:
            f.write(f"file '{p.resolve()}'\n")
    try:
        subprocess.run(
            [_ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0",
             "-i", str(concat_list), "-ar", "24000", "-ac", "1", str(out_wav)],
            check=True, capture_output=True,
        )
        print(f"  [OK] Stitched {len(section_wavs)} sections → {out_wav.name}")
    except subprocess.CalledProcessError as e:
        print(f"  [WARN] FFmpeg concat failed: {e.stderr.decode()[:300]}")
        return False
    finally:
        import shutil; shutil.rmtree(tmp_dir, ignore_errors=True)

    return True


def generate_voiceover(script_text: str, match_name: str,
                       reference_voice: Optional[Path] = None,
                       language: str = "hi",
                       elevenlabs_voice: str = "FFmp1h1BMl0iVHA0JxrI",
                       elevenlabs_model: str = "eleven_flash_v2_5") -> Path:
    """
    Convert script to MP3 voiceover.

    Priority:
    1. ElevenLabs (if ELEVENLABS_API_KEY set) — best Hinglish quality
    2. XTTS v2 / Coqui TTS (local, no API key) — decent but mispronounces Hinglish
    3. pyttsx3 system TTS — last resort fallback

    Args:
        reference_voice:   Path to a 10-30 sec WAV/MP3 for XTTS voice cloning.
        language:          'en' for Roman-script Hinglish (default), 'hi' for Devanagari.
        elevenlabs_voice:  ElevenLabs voice ID (default: Adam).
        elevenlabs_model:  ElevenLabs model ID. Default: eleven_flash_v2_5 (cheapest).
                           Use eleven_multilingual_v2 for best Hinglish quality.
    """
    print(f"\n[STEP 3] Generating voiceover...")

    wav_path = AUDIO_DIR / f"{_safe(match_name)}_voiceover.wav"
    mp3_path = AUDIO_DIR / f"{_safe(match_name)}_voiceover.mp3"

    # ── Priority 1: ElevenLabs ────────────────────────────────────────────────
    if os.environ.get("ELEVENLABS_API_KEY"):
        if _elevenlabs_tts_sectioned(script_text, wav_path, elevenlabs_voice,
                                     model_id=elevenlabs_model):
            _wav_to_mp3(wav_path, mp3_path)
            return mp3_path if mp3_path.exists() else wav_path
        print("  [WARN] ElevenLabs failed — falling back to XTTS v2")

    clean = _clean_for_tts(script_text)
    print(f"  Script: {len(clean.split())} words  |  Language: {language}")

    # ── Priority 2: XTTS v2 (local, free) ────────────────────────────────────
    print(f"  Falling back to XTTS v2...")
    secs = parse_script_sections(script_text)   # for per-section speed

    try:
        import warnings; warnings.filterwarnings("ignore")
        import logging;  logging.disable(logging.CRITICAL)
        import torch, soundfile as sf, numpy as np
        from TTS.api import TTS

        device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"  Device : {device}"
              + (" ⚡" if device == "cuda" else " (CPU — may take 15-30 min for 15 min script)"))

        print(f"  Loading XTTS v2 model...")
        tts = TTS(XTTS_MODEL).to(device)

        # ── Speaker configuration ──────────────────────────────────────────
        ref_wav = None
        if reference_voice and Path(reference_voice).exists():
            ref_wav = str(reference_voice)
            print(f"  Voice  : cloning from {Path(reference_voice).name}")
            print(f"  TIP    : Use 10-30 sec of clear speech, no background noise")
        else:
            print(f"  Voice  : built-in '{DEFAULT_SPEAKER}'")
            if not reference_voice:
                print(f"  TIP    : Add --reference-voice voices/my_voice.wav for full cloning")

        # ── Section-aware chunked generation ──────────────────────────────
        # Split by section to apply per-section speed; fall back to flat chunks
        section_chunks = _plan_section_chunks(clean, secs)
        total = len(section_chunks)
        print(f"  Chunks : {total} (section-aware speed variation enabled)")

        chunk_wavs, sr = [], 24000
        for i, (section_name, chunk_text, speed) in enumerate(section_chunks, 1):
            label = f"{i:03d}/{total:03d} [{section_name}] speed={speed:.2f}"
            print(f"    {label}...", end=" ", flush=True)
            chunk_path = AUDIO_DIR / f"_chunk_{i:04d}.wav"
            try:
                if ref_wav:
                    tts.tts_to_file(
                        text=chunk_text, language=language,
                        speaker_wav=ref_wav,
                        file_path=str(chunk_path),
                        split_sentences=True,
                    )
                else:
                    tts.tts_to_file(
                        text=chunk_text, language=language,
                        speaker=DEFAULT_SPEAKER,
                        file_path=str(chunk_path),
                        split_sentences=True,
                    )
                audio, file_sr = sf.read(str(chunk_path))
                sr = file_sr

                # Apply speed via resampling (change sample rate interpretation)
                if abs(speed - 1.0) > 0.02:
                    import scipy.signal as spsig
                    new_len = int(len(audio) / speed)
                    audio = spsig.resample(audio, new_len)

                chunk_wavs.append(audio)
                chunk_path.unlink(missing_ok=True)
                print("done")
            except Exception as ce:
                print(f"skipped ({ce})")

        if not chunk_wavs:
            raise RuntimeError("XTTS v2 produced no audio.")

        # Small 0.3s silence between sections for natural breathing room
        silence = np.zeros(int(sr * 0.3))
        full_audio = np.concatenate(
            [np.concatenate([a, silence]) for a in chunk_wavs], axis=0
        )

        sf.write(str(wav_path), full_audio, sr)
        print(f"  [OK] WAV: {wav_path}  ({len(full_audio)/sr/60:.1f} min)")

        _wav_to_mp3(wav_path, mp3_path)
        return mp3_path if mp3_path.exists() else wav_path

    except ImportError as e:
        print(f"  [WARN] XTTS v2 unavailable ({e}) → falling back to pyttsx3...")
        return _pyttsx3_tts(_clean_for_tts(script_text), match_name)
    except Exception as e:
        print(f"  [WARN] XTTS v2 failed: {e}")
        import traceback; traceback.print_exc()
        print("  Falling back to pyttsx3...")
        return _pyttsx3_tts(_clean_for_tts(script_text), match_name)


def _plan_section_chunks(clean_text: str, sections: dict,
                         max_words: int = 80) -> list:
    """
    Return list of (section_name, chunk_text, speed) tuples.
    Maps each paragraph to the script section it came from, then
    assigns the section's speed multiplier for voice variation.
    """
    results = []

    # Build section → cleaned text mapping
    section_texts = {}
    for sec_name, sec_content in sections.items():
        section_texts[sec_name] = _clean_for_tts(sec_content)

    # Try to assign paragraphs to sections
    paragraphs = [p.strip() for p in clean_text.split("\n\n") if p.strip()]

    for para in paragraphs:
        # Find which section this paragraph most likely belongs to
        best_sec = "INTRO"
        best_overlap = 0
        para_words = set(para.lower().split())
        for sec_name, sec_text in section_texts.items():
            if not sec_text:
                continue
            sec_words = set(sec_text.lower().split())
            overlap = len(para_words & sec_words)
            if overlap > best_overlap:
                best_overlap = overlap
                best_sec = sec_name

        speed = SECTION_SPEEDS.get(best_sec, 1.0)

        # Chunk long paragraphs
        words = para.split()
        if len(words) <= max_words:
            results.append((best_sec, para, speed))
        else:
            sentences = re.split(r"(?<=[.!?])\s+", para)
            cur, cur_wc = [], 0
            for s in sentences:
                wc = len(s.split())
                if cur_wc + wc > max_words and cur:
                    results.append((best_sec, " ".join(cur), speed))
                    cur, cur_wc = [s], wc
                else:
                    cur.append(s)
                    cur_wc += wc
            if cur:
                results.append((best_sec, " ".join(cur), speed))

    # Fallback if nothing mapped
    if not results:
        for chunk in _chunk_text(clean_text, max_words):
            results.append(("INTRO", chunk, 1.0))

    return results


def _clean_for_tts(script: str) -> str:
    """
    Strip EVERYTHING that isn't spoken word.
    Handles: section headers, --- rules, B-ROLL (incl. unclosed brackets),
    timestamps, music cues, bold/italic, stage directions, lone dashes,
    and parenthetical voice cues like (excited) / (whisper) / (dramatic pause).

    NOTE on parenthetical cues: eleven_multilingual_v2 does NOT reliably interpret
    inline (excited) / (whisper) tags as emotion instructions — it reads them aloud
    or overcorrects, causing random pitch spikes. We strip them here and rely on
    per-section voice_settings (stability/style) for emotional modulation instead.
    """
    text = script
    # 1. Strip section headers (## HOOK, ## MATCH_ACTION, etc.)
    text = re.sub(r"^#{1,6}\s+.*$", "", text, flags=re.MULTILINE)
    # 2. Strip horizontal rules (---, ***, ___)
    text = re.sub(r"^\s*[-*_]{3,}\s*$", "", text, flags=re.MULTILINE)
    # 3. Strip timestamp markers [0:00 - 1:00] and [0:00-1:00]
    text = re.sub(r"\[\d+:\d+\s*[-–]\s*\d+:\d+\]", "", text)
    # 4. Strip B-ROLL cues — match even if closing ] is missing (truncated line)
    text = re.sub(r"\[B-ROLL:[^\]\n]*\]?", "", text, flags=re.I)
    # 5. Strip Music / Sound cues
    text = re.sub(r"\[Music:[^\]\n]*\]?", "", text, flags=re.I)
    text = re.sub(r"\[Sound:[^\]\n]*\]?", "", text, flags=re.I)
    # 6. Convert [PAUSE] → "..." for natural TTS breath
    text = re.sub(r"\[PAUSE\]", "...", text, flags=re.I)
    # 7. Strip any remaining bracketed direction [anything] (even multi-word)
    text = re.sub(r"\[[^\]\n]{0,150}\]?", "", text)
    # 8. Strip parenthetical voice cues: (excited), (whisper), (dramatic pause), etc.
    #    These are unreliable on eleven_multilingual_v2 and cause random pitch spikes.
    #    Emotional modulation is now handled via per-section voice_settings instead.
    text = re.sub(r"\(\s*(?:excited|dramatic\s+pause|whisper|reverential|slow|hushed|urgent|soft|loud)\s*\)", "", text, flags=re.I)
    # 9. Strip bold/italic markdown but keep the text inside
    text = re.sub(r"\*{1,3}([^*\n]*)\*{1,3}", r"\1", text)
    # 10. Strip lines that are ONLY italic stage directions: *(...)*
    text = re.sub(r"^\s*\*[^*\n]+\*\s*$", "", text, flags=re.MULTILINE)
    # 11. Collapse 3+ blank lines → 2
    text = re.sub(r"\n{3,}", "\n\n", text)
    # 12. Normalise whitespace
    text = re.sub(r"[ \t]+", " ", text)
    # 13. Drop lines that are purely symbols/punctuation with no speech value
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and not re.fullmatch(r"[-.*_\s/|\\#~`]+", ln)]
    return "\n".join(lines).strip()


def _chunk_text(text: str, max_words: int = 80) -> list:
    """Split text into sentence chunks under max_words."""
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks, cur, cur_wc = [], [], 0
    for s in sentences:
        wc = len(s.split())
        if cur_wc + wc > max_words and cur:
            chunks.append(" ".join(cur))
            cur, cur_wc = [s], wc
        else:
            cur.append(s)
            cur_wc += wc
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def _chunk_for_elevenlabs(text: str, max_chars: int = 2500) -> list:
    """
    Split text into chunks ≤ max_chars, splitting at sentence boundaries.
    ElevenLabs has a ~5000 char per-request limit; we use 2500 for safety.
    Each chunk is sent as a separate API call and the MP3 bytes are concatenated.
    """
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    chunks, cur, cur_len = [], [], 0
    for sent in sentences:
        s_len = len(sent)
        if cur_len + s_len + 1 > max_chars and cur:
            chunks.append(" ".join(cur))
            cur, cur_len = [sent], s_len
        else:
            cur.append(sent)
            cur_len += s_len + (1 if cur_len else 0)
    if cur:
        chunks.append(" ".join(cur))
    return chunks or [text]


def _wav_to_mp3(wav_path: Path, mp3_path: Path):
    """Use FFmpeg to convert WAV to MP3."""
    print(f"  Converting WAV → MP3...")
    try:
        subprocess.run(
            [_ffmpeg_exe(), "-y", "-i", str(wav_path),
             "-acodec", "libmp3lame", "-q:a", "2", str(mp3_path)],
            check=True, capture_output=True
        )
        print(f"  [OK] MP3: {mp3_path}")
    except subprocess.CalledProcessError as e:
        print(f"  [WARN] FFmpeg MP3 conversion failed: {e.stderr.decode()[:100]}")


def _pyttsx3_tts(text: str, match_name: str) -> Path:
    """Final fallback TTS using macOS/system pyttsx3."""
    out = AUDIO_DIR / f"{_safe(match_name)}_voiceover_fallback.mp3"
    try:
        import pyttsx3
        engine = pyttsx3.init()
        engine.setProperty("rate", 155)
        engine.setProperty("volume", 0.9)
        for v in engine.getProperty("voices"):
            if any(k in v.name.lower() for k in ("india", "hindi", "ravi", "veena")):
                engine.setProperty("voice", v.id)
                break
        engine.save_to_file(text, str(out))
        engine.runAndWait()
        print(f"  [OK] Fallback TTS: {out}")
    except Exception as e:
        print(f"  [ERROR] All TTS methods failed: {e}")
        sys.exit(1)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# STEP 4 — DOWNLOAD FOOTAGE (yt-dlp → Archive.org + others)
# ─────────────────────────────────────────────────────────────────────────────
def download_footage(match_name: str) -> list:
    """
    Search and download cricket footage using yt-dlp.
    Primary source: Archive.org (copyright-safe).
    Falls back to Wikimedia Commons.
    """
    print(f"\n[STEP 4] Downloading footage for: '{match_name}'")

    year_m   = re.search(r"\b(19|20)\d{2}\b", match_name)
    year     = year_m.group(0) if year_m else ""
    clean    = re.sub(r"\b(19|20)\d{2}\b", "", match_name).strip()

    # --- Archive.org API search first ---
    print("  Searching Archive.org API...")
    identifiers = _search_archive_org(match_name, clean, year)

    downloaded = []
    for ident in identifiers[:5]:
        url = f"https://archive.org/details/{ident}"
        path = _yt_dlp_download(url, f"clip_{len(downloaded)+1}")
        if path:
            downloaded.append(path)
        if len(downloaded) >= 3:
            break

    # --- Fallback: generic Archive.org search URL ---
    if not downloaded:
        print("  Trying Archive.org search URL...")
        queries = [
            f"{match_name} cricket highlights",
            f"{clean} cricket {year}",
            f"india cricket {year} {clean.split()[-1] if clean.split() else ''}",
        ]
        for q in queries:
            encoded = requests.utils.quote(q)
            url = (f"https://archive.org/search"
                   f"?query={encoded}&and[]=mediatype%3A%22movies%22")
            path = _yt_dlp_download(url, f"clip_{len(downloaded)+1}")
            if path:
                downloaded.append(path)
                break

    if not downloaded:
        print("  [WARN] No footage found. Creating placeholder video.")
        downloaded = _create_placeholder(match_name)
    else:
        print(f"  [OK] Downloaded {len(downloaded)} footage file(s)")

    return downloaded


def _search_archive_org(match_name: str, clean: str, year: str) -> list:
    """Query Archive.org advanced search API and return identifiers."""
    identifiers = []
    endpoint = "https://archive.org/advancedsearch.php"
    for q in [f"{match_name} cricket", f"{clean} cricket highlights {year}"]:
        try:
            resp = requests.get(endpoint, params={
                "q": q,
                "fl[]": ["identifier", "title"],
                "rows": 8,
                "page": 1,
                "output": "json",
                "mediatype": "movies",
            }, timeout=20)
            docs = resp.json().get("response", {}).get("docs", [])
            identifiers += [d["identifier"] for d in docs if "identifier" in d]
        except Exception as e:
            print(f"  [WARN] Archive.org API query failed: {e}")
    # Deduplicate
    seen = set()
    return [x for x in identifiers if not (x in seen or seen.add(x))]


def _yt_dlp_download(url: str, clip_label: str) -> Optional[Path]:
    """Run yt-dlp to download a single video file."""
    output_tmpl = str(FOOTAGE_DIR / f"{clip_label}_%(title).60s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--format", "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
        "--output", output_tmpl,
        "--match-filter", "duration > 60",
        "--no-warnings",
        "--socket-timeout", "30",
        "--retries", "3",
        "--quiet",
        url,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        # Find newly created file
        candidates = (
            list(FOOTAGE_DIR.glob(f"{clip_label}_*.mp4")) +
            list(FOOTAGE_DIR.glob(f"{clip_label}_*.mkv")) +
            list(FOOTAGE_DIR.glob(f"{clip_label}_*.webm"))
        )
        if candidates:
            f = max(candidates, key=lambda p: p.stat().st_mtime)
            print(f"  [OK] Downloaded: {f.name}")
            return f
        if result.returncode != 0:
            print(f"  [WARN] yt-dlp: {result.stderr.strip()[:120]}")
    except subprocess.TimeoutExpired:
        print(f"  [WARN] Download timed out for {url[:60]}")
    except FileNotFoundError:
        print("  [ERROR] yt-dlp not found. Run: pip install yt-dlp")
        sys.exit(1)
    except Exception as e:
        print(f"  [WARN] Download error: {e}")
    return None


def _create_placeholder(match_name: str) -> list:
    """Create a 60-second dark title card video via FFmpeg (uses bundled binary with drawtext)."""
    out = FOOTAGE_DIR / "placeholder.mp4"
    safe_title = match_name.replace("'", "").replace(":", "").replace("\\", "")
    try:
        subprocess.run([
            _ffmpeg_exe(), "-y",
            "-f", "lavfi",
            "-i", "color=c=0x0D0D2B:size=1280x720:duration=60:rate=25",
            "-vf", (f"drawtext=text='{safe_title}':fontsize=48:"
                    f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2"),
            "-c:v", "libx264", "-t", "60", str(out),
        ], check=True, capture_output=True)
        print(f"  [OK] Placeholder created: {out.name}")
        return [out]
    except Exception as e:
        print(f"  [WARN] Placeholder creation failed: {e}")
        return []


# ─────────────────────────────────────────────────────────────────────────────
# STEP 5 — FIND TIMESTAMPS (Whisper on footage)
# ─────────────────────────────────────────────────────────────────────────────
def find_timestamps(footage_files: list, script_sections: dict) -> list:
    """
    Transcribe footage audio with Whisper and match segments to script sections.
    Returns list of {section, segments} dicts.
    """
    print(f"\n[STEP 5] Finding timestamps with Whisper...")

    all_segs = []
    for f in footage_files:
        print(f"  Transcribing: {f.name}")
        segs = _whisper_transcribe(f)
        all_segs.extend(segs)
        print(f"  [{len(segs)} segments found]")

    if not all_segs:
        print("  [WARN] No transcription — using evenly-spaced default timestamps.")
        all_segs = _default_timestamps(footage_files)

    matched = _match_to_sections(all_segs, script_sections)

    ts_path = SUBS_DIR / "footage_timestamps.json"
    with open(ts_path, "w") as f:
        json.dump(matched, f, indent=2)
    print(f"  [OK] Timestamps saved: {ts_path}")
    return matched


def _whisper_transcribe(footage_file: Path) -> list:
    """Run Whisper (base model) on a footage file. Returns segment list."""
    try:
        import whisper
        model = whisper.load_model("base")
        result = model.transcribe(str(footage_file), verbose=False,
                                  language="en", task="transcribe")
        return [
            {"start": s["start"], "end": s["end"],
             "text": s["text"].strip(), "file": str(footage_file)}
            for s in result.get("segments", [])
        ]
    except ImportError:
        print("  [WARN] openai-whisper not installed → pip install openai-whisper")
        return []
    except Exception as e:
        print(f"  [WARN] Whisper failed on {footage_file.name}: {e}")
        return []


def _default_timestamps(footage_files: list) -> list:
    """Generate evenly-spaced segments when Whisper is unavailable."""
    segs = []
    for f in footage_files:
        dur = _get_duration(f)
        t = 0.0
        while t < dur:
            segs.append({"start": t, "end": min(t + 15, dur),
                         "text": "", "file": str(f)})
            t += 15
    return segs


def _get_duration(path: Path) -> float:
    """Return duration in seconds using ffprobe."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", str(path)],
            capture_output=True, text=True
        )
        return float(json.loads(r.stdout)["format"]["duration"])
    except Exception:
        return 120.0


def _match_to_sections(segments: list, script_sections: dict) -> list:
    """Keyword-match footage segments to script sections."""
    keyword_map = {
        "HOOK":         ["incredible", "unbelievable", "history", "legend", "greatest"],
        "CONTEXT":      ["pitch", "ground", "stadium", "team", "weather", "toss"],
        "MATCH_ACTION": ["six", "four", "boundary", "wicket", "run", "over", "shot"],
        "RECORD_MOMENT":["record", "century", "hundred", "milestone", "history", "first"],
        "LEGACY":       ["legend", "greatest", "india", "world", "era", "impact"],
        "OUTRO":        ["subscribe", "channel", "like", "comment", "notification"],
    }
    result = []
    for section, keywords in keyword_map.items():
        matching = [
            s for s in segments
            if any(kw in s["text"].lower() for kw in keywords)
        ]
        # Pad with arbitrary segments if no keyword matches
        if not matching:
            matching = segments[:3]
        result.append({"section": section, "segments": matching[:4]})
    return result


# ─────────────────────────────────────────────────────────────────────────────
# STEP 6 — ASSEMBLE VIDEO (MoviePy)
# ─────────────────────────────────────────────────────────────────────────────
def assemble_video(footage_files: list, voiceover_path: Path,
                   timestamps: list, match_name: str,
                   script_sections: dict,
                   cricinfo_url: str = "") -> Path:
    """
    Cut clips by timestamp, stitch, overlay voiceover, add text cards,
    add fade transitions. Exports intermediate MP4 to output/.
    """
    print(f"\n[STEP 6] Assembling video with MoviePy...")

    out_path = OUTPUT_DIR / f"{_safe(match_name)}_assembled.mp4"

    try:
        # Support MoviePy v2 (primary) and v1 (fallback)
        try:
            from moviepy import (
                VideoFileClip, AudioFileClip, CompositeVideoClip,
                concatenate_videoclips, TextClip, ColorClip, CompositeAudioClip,
            )
            from moviepy.video.fx import FadeIn as _FadeIn, FadeOut as _FadeOut
            def fadein(clip, t):  return clip.with_effects([_FadeIn(t)])
            def fadeout(clip, t): return clip.with_effects([_FadeOut(t)])
        except ImportError:
            from moviepy.editor import (
                VideoFileClip, AudioFileClip, CompositeVideoClip,
                concatenate_videoclips, TextClip, ColorClip, CompositeAudioClip,
            )
            from moviepy.video.fx.all import fadein, fadeout

        # Load voiceover FIRST so we know the exact target duration
        print("  Loading voiceover...")
        vo = AudioFileClip(str(voiceover_path))
        target_dur = vo.duration

        # Build clip list from real footage timestamps
        clips = _build_clips(footage_files, timestamps)

        if not clips:
            print("  [WARN] No footage — generating documentary visual track.")
            clips = _documentary_clips(match_name, script_sections, target_dur,
                                       cricinfo_url=cricinfo_url)

        if not clips:
            # Last resort: plain coloured title card (better than black)
            clips = [_title_card(match_name, target_dur)]

        print(f"  Concatenating {len(clips)} clip(s)...")
        video = concatenate_videoclips(clips, method="compose")

        # Loop / trim visual to match voiceover duration exactly
        if video.duration < target_dur:
            loops = int(target_dur / video.duration) + 1
            video = concatenate_videoclips([video] * loops, method="compose")
        video = video.subclipped(0, target_dur)

        # Mix original audio (quiet) + voiceover
        if video.audio:
            orig = video.audio.with_volume_scaled(0.15)
            mixed = CompositeAudioClip([orig, vo])
        else:
            mixed = vo
        video = video.with_audio(mixed)

        # Text overlays
        print("  Adding text overlays...")
        video = _add_overlays(video, match_name)

        # Export
        print(f"  Exporting → {out_path.name} (may take several minutes)...")
        video.write_videofile(
            str(out_path), codec="libx264", audio_codec="aac",
            fps=25, preset="fast", logger=None,
            ffmpeg_params=["-pix_fmt", "yuv420p"],
        )
        video.close()
        vo.close()

        print(f"  [OK] Assembled video: {out_path}")

    except ImportError:
        print("  [ERROR] moviepy not installed: pip install moviepy")
        sys.exit(1)
    except Exception as e:
        import traceback
        print(f"  [ERROR] Assembly failed: {e}")
        traceback.print_exc()
        sys.exit(1)

    return out_path


def _build_clips(footage_files: list, timestamps: list) -> list:
    """Load and trim VideoFileClips based on Whisper timestamps."""
    try:
        try:
            from moviepy import VideoFileClip
            from moviepy.video.fx import FadeIn as _FI, FadeOut as _FO
            def fadein(clip, t):  return clip.with_effects([_FI(t)])
            def fadeout(clip, t): return clip.with_effects([_FO(t)])
        except ImportError:
            from moviepy.editor import VideoFileClip
            from moviepy.video.fx.all import fadein, fadeout

        clips = []
        open_files = {}

        def _load(path: str):
            if path not in open_files:
                open_files[path] = VideoFileClip(path)
            return open_files[path]

        for entry in timestamps:
            for seg in entry.get("segments", [])[:2]:
                fpath = seg.get("file", "")
                start = float(seg.get("start", 0))
                end   = float(seg.get("end", start + 10))
                try:
                    src = _load(fpath)
                    s = min(start, max(src.duration - 5, 0))
                    e = min(end, src.duration)
                    if e - s < 2:
                        e = min(s + 10, src.duration)
                    if e - s >= 2:
                        sub = src.subclipped(s, e).resized((1280, 720))
                        try:
                            sub = fadein(sub, 0.4)
                            sub = fadeout(sub, 0.4)
                        except Exception:
                            pass
                        clips.append(sub)
                except Exception as ce:
                    print(f"  [WARN] Clip trim error: {ce}")

        # Fallback: divide footage chronologically
        if not clips:
            for fpath in footage_files:
                try:
                    src = VideoFileClip(str(fpath))
                    seg_dur = min(max(src.duration / 6, 10), 150)
                    t = 0.0
                    while t + seg_dur <= src.duration:
                        clips.append(src.subclipped(t, t + seg_dur).resized((1280, 720)))
                        t += seg_dur
                except Exception as ce:
                    print(f"  [WARN] Fallback clip error: {ce}")

        return clips

    except Exception as e:
        print(f"  [WARN] _build_clips failed: {e}")
        return []


def _title_card(match_name: str, duration: float = 10.0):
    """Simple dark-background title card clip."""
    try:
        try:
            from moviepy import ColorClip, TextClip, CompositeVideoClip
        except ImportError:
            from moviepy.editor import ColorClip, TextClip, CompositeVideoClip

        bg = ColorClip(size=(1280, 720), color=(13, 13, 43), duration=duration)
        txt = (TextClip(match_name, font_size=64, color="white",
                        font="Arial-Bold", size=(1100, None), method="caption")
               .with_duration(duration).with_position("center"))
        return CompositeVideoClip([bg, txt])
    except Exception:
        try:
            from moviepy import ColorClip
        except ImportError:
            from moviepy.editor import ColorClip
        return ColorClip(size=(1280, 720), color=(13, 13, 43), duration=duration)


def _fetch_match_photos(match_name: str, cricinfo_url: str = "", n: int = 10) -> list:
    """
    Fetch match-specific photos for the Ken Burns visual track.
    Priority:
      1. User-provided images in footage/images/ (JPG/PNG)
      2. Cricinfo match photo gallery
      3. Wikimedia Commons player/match photos
      4. Interactive prompt asking user to drop images in
    Returns list of Path objects.
    """
    img_dir = BASE_DIR / "footage" / "images"
    img_dir.mkdir(parents=True, exist_ok=True)

    # 1. User-provided images take priority
    existing = (sorted(img_dir.glob("*.jpg")) + sorted(img_dir.glob("*.jpeg")) +
                sorted(img_dir.glob("*.png")))
    if len(existing) >= 3:
        print(f"  Using {len(existing)} user-provided images from footage/images/")
        return existing[:n]

    photos = []

    # 2. Scrape Cricinfo match photo gallery
    if cricinfo_url:
        photos += _scrape_cricinfo_photos(cricinfo_url, img_dir, n)
        if photos:
            print(f"  Downloaded {len(photos)} photos from Cricinfo gallery")

    # 3. Wikimedia Commons player/match photos
    if len(photos) < 4:
        wiki_photos = _fetch_wikimedia_photos(match_name, img_dir, n - len(photos))
        photos += wiki_photos
        if wiki_photos:
            print(f"  Downloaded {len(wiki_photos)} photos from Wikimedia Commons")

    # 4. Interactive fallback — ask user to supply images
    if not photos:
        print(f"\n  [INPUT NEEDED] No match photos found automatically.")
        print(f"  For best results, drop 3-10 JPG/PNG images into:")
        print(f"    {img_dir}")
        print(f"  (Google Images → search '{match_name} cricket' → save to that folder)")
        response = input("  Press Enter when done, or 's' to skip and use gradient cards: ").strip().lower()
        if response != 's':
            photos = (sorted(img_dir.glob("*.jpg")) + sorted(img_dir.glob("*.jpeg")) +
                      sorted(img_dir.glob("*.png")))
            if photos:
                print(f"  Found {len(photos)} images.")

    return photos[:n]


def _scrape_cricinfo_photos(cricinfo_url: str, img_dir: Path, n: int) -> list:
    """Scrape match photo gallery from ESPNCricinfo."""
    try:
        # Convert scorecard URL to photos URL
        # e.g. .../full-scorecard → .../match-photos
        base = cricinfo_url.split("?")[0]
        for suffix in ["/full-scorecard", "/scorecard", "/commentary"]:
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        gallery_url = base.rstrip("/") + "/match-photos"

        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                  "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}
        r = requests.get(gallery_url, headers=headers, timeout=10)
        if r.status_code != 200:
            return []

        from bs4 import BeautifulSoup as _BS
        soup = _BS(r.text, "html.parser")
        # Cricinfo serves images via img tags with src from cricinfo-static
        imgs = soup.find_all("img")
        urls = []
        for img in imgs:
            src = img.get("src", "") or img.get("data-src", "")
            if not src:
                continue
            if any(host in src for host in ["cricinfo-static", "espncricinfo.com/db/PICTURES",
                                             "i.cdn.turner.com", "img.espncricinfo"]):
                if src.startswith("//"):
                    src = "https:" + src
                if src.startswith("http") and src not in urls:
                    urls.append(src)

        saved = []
        for i, url in enumerate(urls[:n]):
            try:
                resp = requests.get(url, timeout=10, headers=headers)
                if resp.status_code == 200 and len(resp.content) > 5000:
                    ext = ".jpg" if "jpg" in url.lower() else ".png"
                    p = img_dir / f"cricinfo_{i:02d}{ext}"
                    p.write_bytes(resp.content)
                    saved.append(p)
            except Exception:
                continue
        return saved
    except Exception as e:
        print(f"  [WARN] Cricinfo photo scrape failed: {e}")
        return []


def _fetch_wikimedia_photos(match_name: str, img_dir: Path, n: int) -> list:
    """
    Fetch free cricket photos from Wikimedia Commons via the MediaWiki API.
    Searches for the main player name and 'cricket match' to find relevant images.
    """
    # Extract likely player name from match_name (first word that looks like a name)
    words = match_name.split()
    queries = []
    if words:
        queries.append(f"{words[0]} cricket")  # e.g. "Sehwag cricket"
    queries.append("cricket test match batting")
    queries.append("cricket stadium")

    saved = []
    headers = {"User-Agent": "CricketVideoBot/1.0 (educational project)"}

    for query in queries:
        if len(saved) >= n:
            break
        try:
            # Search for images via Commons API
            search_url = (
                "https://commons.wikimedia.org/w/api.php"
                "?action=query&list=search"
                f"&srsearch={requests.utils.quote(query)}"
                "&srnamespace=6&srlimit=5&format=json"
            )
            r = requests.get(search_url, headers=headers, timeout=8)
            data = r.json()
            titles = [hit["title"] for hit in data.get("query", {}).get("search", [])]

            for title in titles:
                if len(saved) >= n:
                    break
                try:
                    # Get actual image URL from title
                    info_url = (
                        "https://commons.wikimedia.org/w/api.php"
                        "?action=query&titles=" + requests.utils.quote(title) +
                        "&prop=imageinfo&iiprop=url&format=json"
                    )
                    ir = requests.get(info_url, headers=headers, timeout=8)
                    pages = ir.json().get("query", {}).get("pages", {})
                    for page in pages.values():
                        img_url = (page.get("imageinfo") or [{}])[0].get("url", "")
                        if not img_url:
                            continue
                        # Only download JPG/PNG, skip SVG/OGG etc.
                        if not any(img_url.lower().endswith(ext) for ext in [".jpg", ".jpeg", ".png"]):
                            continue
                        resp = requests.get(img_url, headers=headers, timeout=12)
                        if resp.status_code == 200 and len(resp.content) > 10000:
                            ext = ".jpg" if img_url.lower().endswith((".jpg", ".jpeg")) else ".png"
                            fname = img_dir / f"wikimedia_{len(saved):02d}{ext}"
                            fname.write_bytes(resp.content)
                            saved.append(fname)
                            break
                except Exception:
                    continue
        except Exception:
            continue

    return saved


def _ken_burns_clip(img_path, duration: float,
                    zoom_start: float = 1.0, zoom_end: float = 1.12,
                    pan_x: int = 0, pan_y: int = 0,
                    stat_overlay: str = "", section_name: str = ""):
    """
    Apply a slow Ken Burns (pan + zoom) effect to a still photo.
    Renders each frame individually for smooth motion — works with any MoviePy version.
    Optionally overlays a lower-third stat banner.
    Returns an ImageSequenceClip.
    """
    from PIL import Image, ImageDraw, ImageFilter
    import numpy as np

    try:
        from moviepy import ImageSequenceClip
    except ImportError:
        from moviepy.editor import ImageSequenceClip

    # Load and resize to slightly larger than output (to allow pan headroom)
    SOURCE_W, SOURCE_H = 1536, 864
    OUT_W, OUT_H = 1280, 720

    try:
        img = Image.open(img_path).convert("RGB")
        # Maintain aspect ratio, fill SOURCE dimensions
        img_ratio = img.width / img.height
        src_ratio = SOURCE_W / SOURCE_H
        if img_ratio > src_ratio:
            new_h = SOURCE_H
            new_w = int(SOURCE_H * img_ratio)
        else:
            new_w = SOURCE_W
            new_h = int(SOURCE_W / img_ratio)
        img = img.resize((new_w, new_h), Image.LANCZOS)
        # Center-crop to SOURCE_W x SOURCE_H
        x0 = (new_w - SOURCE_W) // 2
        y0 = (new_h - SOURCE_H) // 2
        img = img.crop((x0, y0, x0 + SOURCE_W, y0 + SOURCE_H))
    except Exception as e:
        print(f"  [WARN] Ken Burns: could not load {img_path}: {e}")
        return None

    fps = 25
    n_frames = max(1, int(duration * fps))
    frames = []

    for i in range(n_frames):
        t = i / max(n_frames - 1, 1)
        zoom = zoom_start + (zoom_end - zoom_start) * t
        # Crop window size at this zoom level
        crop_w = int(OUT_W / zoom)
        crop_h = int(OUT_H / zoom)
        # Pan offset — moves across the image over time
        max_pan_x = SOURCE_W - crop_w
        max_pan_y = SOURCE_H - crop_h
        cx = int((SOURCE_W - crop_w) / 2 + pan_x * t * min(40, max_pan_x // 2))
        cy = int((SOURCE_H - crop_h) / 2 + pan_y * t * min(30, max_pan_y // 2))
        cx = max(0, min(cx, max_pan_x))
        cy = max(0, min(cy, max_pan_y))
        # Crop and resize to output dimensions
        frame = img.crop((cx, cy, cx + crop_w, cy + crop_h))
        frame = frame.resize((OUT_W, OUT_H), Image.LANCZOS)

        # Lower-third overlay: semi-transparent dark bar + stat text
        if stat_overlay or section_name:
            frame = frame.copy()
            overlay = Image.new("RGBA", (OUT_W, OUT_H), (0, 0, 0, 0))
            od = ImageDraw.Draw(overlay)
            # Dark gradient bar at bottom
            bar_h = 110
            for by in range(bar_h):
                alpha = int(200 * (by / bar_h))
                od.line([(0, OUT_H - bar_h + by), (OUT_W, OUT_H - bar_h + by)],
                        fill=(0, 0, 0, alpha))
            frame_rgba = frame.convert("RGBA")
            frame_rgba = Image.alpha_composite(frame_rgba, overlay)
            frame = frame_rgba.convert("RGB")

            # Stat text on lower third
            fd = ImageDraw.Draw(frame)
            f_stat = _font(52)
            f_sec = _font(24)
            if stat_overlay:
                try:
                    fd.text((OUT_W // 2, OUT_H - 65), stat_overlay,
                            font=f_stat, fill="white", anchor="mm",
                            stroke_width=3, stroke_fill="black")
                except TypeError:
                    fd.text((OUT_W // 2 - 80, OUT_H - 90), stat_overlay,
                            font=f_stat, fill="white")
            if section_name:
                try:
                    fd.text((OUT_W // 2, OUT_H - 20), section_name.replace("_", " "),
                            font=f_sec, fill="#CCCCCC", anchor="mm",
                            stroke_width=2, stroke_fill="black")
                except TypeError:
                    pass

        frames.append(np.array(frame))

    if not frames:
        return None
    return ImageSequenceClip(frames, fps=fps)


def _documentary_clips(match_name: str, sections: dict, audio_duration: float,
                       cricinfo_url: str = "") -> list:
    """
    Build the visual track using Ken Burns effect on real match photos.
    Falls back to PIL gradient cards if no photos are available.
    """
    import numpy as np

    # Key stat overlay per section (shown as lower-third on photos)
    STATS = {
        "HOOK":          "309",
        "CONTEXT":       "Multan • 2004",
        "MATCH_ACTION":  "675 / 5d",
        "RECORD_MOMENT": "309 RUNS",
        "LEGACY":        "SR  82.4",
        "OUTRO":         "",
        "INTRO":         "",
    }

    # Ken Burns variation per section index (alternating zoom/pan directions)
    KB_VARIANTS = [
        {"zoom_start": 1.0,  "zoom_end": 1.12, "pan_x":  1, "pan_y":  0},  # zoom in, pan right
        {"zoom_start": 1.12, "zoom_end": 1.0,  "pan_x": -1, "pan_y":  0},  # zoom out, pan left
        {"zoom_start": 1.0,  "zoom_end": 1.10, "pan_x":  0, "pan_y":  1},  # zoom in, pan down
        {"zoom_start": 1.08, "zoom_end": 1.0,  "pan_x":  1, "pan_y": -1},  # zoom out, diagonal
        {"zoom_start": 1.0,  "zoom_end": 1.15, "pan_x": -1, "pan_y":  1},  # zoom in, diagonal
        {"zoom_start": 1.10, "zoom_end": 1.0,  "pan_x":  0, "pan_y":  0},  # pure zoom out
    ]

    try:
        try:
            from moviepy import ImageClip, concatenate_videoclips
            from moviepy.video.fx import FadeIn as _FI, FadeOut as _FO
            def _fi(c, t): return c.with_effects([_FI(t)])
            def _fo(c, t): return c.with_effects([_FO(t)])
        except ImportError:
            from moviepy.editor import ImageClip, concatenate_videoclips
            from moviepy.video.fx.all import fadein as _fi, fadeout as _fo

        section_order = ["HOOK", "CONTEXT", "MATCH_ACTION",
                         "RECORD_MOMENT", "LEGACY", "OUTRO"]
        valid = [(s, sections.get(s, "")) for s in section_order
                 if sections.get(s, "").strip()]
        if not valid:
            valid = [(k, v) for k, v in sections.items() if v.strip()]
        if not valid:
            return []

        total_words = max(sum(len(t.split()) for _, t in valid), 1)

        # Fetch match photos for Ken Burns effect
        print("  Fetching match photos for Ken Burns visual track...")
        photos = _fetch_match_photos(match_name, cricinfo_url, n=10)

        clips = []
        for idx, (sec_name, sec_text) in enumerate(valid):
            words = len(sec_text.split())
            dur = max(4.0, audio_duration * (words / total_words))
            kb = KB_VARIANTS[idx % len(KB_VARIANTS)]

            if photos:
                # Use Ken Burns on a real photo
                photo = photos[idx % len(photos)]
                print(f"    [{sec_name}] Ken Burns on {photo.name} ({dur:.1f}s)...")
                clip = _ken_burns_clip(
                    photo, dur,
                    zoom_start=kb["zoom_start"], zoom_end=kb["zoom_end"],
                    pan_x=kb["pan_x"], pan_y=kb["pan_y"],
                    stat_overlay=STATS.get(sec_name, ""),
                    section_name=sec_name,
                )
                if clip is None:
                    # Photo load failed — fall back to gradient card
                    photos = [p for p in photos if p != photo]
                    clip = None

            if not photos or clip is None:
                # Fall back to PIL gradient card for this section
                from PIL import Image as _PIL_Image
                THEMES = {
                    "HOOK":          ((8,8,35),   (215,55,55)),
                    "CONTEXT":       ((8,30,12),  (46,160,70)),
                    "MATCH_ACTION":  ((8,12,38),  (50,120,220)),
                    "RECORD_MOMENT": ((38,26,5),  (230,175,30)),
                    "LEGACY":        ((10,8,40),  (80,160,255)),
                    "OUTRO":         ((25,8,8),   (220,100,30)),
                    "INTRO":         ((10,10,30), (100,100,200)),
                }
                frame = _render_section_frame(
                    sec_name, match_name,
                    THEMES.get(sec_name, THEMES["INTRO"]),
                    STATS.get(sec_name, ""),
                )
                frame_arr = np.array(frame)
                clip = ImageClip(frame_arr).with_duration(dur)

            try:
                clip = _fi(clip, 0.5)
                clip = _fo(clip, 0.5)
            except Exception:
                pass
            clips.append(clip)

        mode = "Ken Burns photos" if photos else "gradient cards"
        print(f"  Built {len(clips)} clips ({mode}, "
              f"total ~{sum(c.duration for c in clips):.0f}s)")
        return clips

    except Exception as e:
        import traceback
        print(f"  [WARN] Documentary clips failed: {e}")
        traceback.print_exc()
        return []


def _render_section_frame(section: str, match_name: str,
                           theme: tuple, key_stat: str):
    """
    Render a 1280×720 PIL Image for a documentary section.
    theme = ((r,g,b) bg, (r,g,b) accent)
    """
    from PIL import Image, ImageDraw

    W, H = 1280, 720
    bg, accent = theme

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    # Vertical gradient: bg at top → slightly accent-tinted at bottom
    for y in range(H):
        t = y / H
        r = int(bg[0] + (accent[0] - bg[0]) * t * 0.20)
        g = int(bg[1] + (accent[1] - bg[1]) * t * 0.20)
        b = int(bg[2] + (accent[2] - bg[2]) * t * 0.20)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    # Left accent bar
    draw.rectangle([0, 0, 14, H], fill=accent)

    # Subtle diagonal design lines
    for i in range(5):
        x0 = W // 2 + 120 + i * 20
        lc = tuple(min(255, c + 14) for c in bg)
        draw.line([(x0, 0), (x0 + int(H * 0.45), H)], fill=lc, width=2)

    # Large watermark text (section name, very low contrast = decorative)
    sec_display = section.replace("_", " ")
    wm_col = tuple(min(255, c + 20) for c in bg)
    f_wm = _font(190)
    try:
        draw.text((W // 2, H // 2 - 20), sec_display,
                  font=f_wm, fill=wm_col, anchor="mm")
    except TypeError:
        draw.text((W // 2 - 280, H // 2 - 130), sec_display,
                  font=f_wm, fill=wm_col)

    # Key stat — large, prominent, over the watermark
    if key_stat:
        f_stat = _font(100)
        _outlined(draw, key_stat, (W // 2, H // 2 - 70), f_stat,
                  fill="white", outline=accent, ow=4)

    # Section badge (top-right)
    badge_w, badge_h = 240, 54
    bx = W - badge_w - 20
    draw.rectangle([bx, 22, bx + badge_w, 22 + badge_h], fill=accent)
    f_badge = _font(30)
    try:
        draw.text((bx + badge_w // 2, 22 + badge_h // 2), sec_display,
                  font=f_badge, fill="white", anchor="mm")
    except TypeError:
        draw.text((bx + 8, 28), sec_display, font=f_badge, fill="white")

    # Bottom bar with match name
    bot_col = tuple(max(0, c - 8) for c in bg)
    draw.rectangle([0, H - 64, W, H], fill=bot_col)
    f_match = _font(32)
    _outlined(draw, match_name.upper(), (W // 2, H - 32), f_match,
              fill="white", outline="black", ow=2)

    # Thin accent line at very bottom
    draw.rectangle([0, H - 8, W, H], fill=accent)

    # Channel watermark
    f_ch = _font(20)
    _outlined(draw, "@nishantsingodia6449", (W - 22, H - 72), f_ch,
              fill="#AAAAAA", outline="black", ow=1, anchor="rb")

    return img


def _add_overlays(video, match_name: str):
    """Add match title at start and subscribe reminder near end."""
    try:
        try:
            from moviepy import TextClip, CompositeVideoClip
        except ImportError:
            from moviepy.editor import TextClip, CompositeVideoClip

        layers = [video]

        # Opening title
        try:
            title = (TextClip(match_name, font_size=38, color="white",
                              bg_color="rgba(0,0,0,0.55)", font="Arial-Bold",
                              size=(900, None), method="caption")
                     .with_duration(6).with_position(("center", 40)).with_start(0))
            layers.append(title)
        except Exception:
            pass

        # Subscribe nudge
        if video.duration > 30:
            try:
                sub = (TextClip("Subscribe @nishantsingodia6449",
                                font_size=30, color="yellow",
                                bg_color="rgba(0,0,0,0.6)", font="Arial-Bold")
                       .with_duration(8)
                       .with_position(("center", video.h - 70))
                       .with_start(video.duration - 16))
                layers.append(sub)
            except Exception:
                pass

        return CompositeVideoClip(layers) if len(layers) > 1 else video
    except Exception:
        return video


# ─────────────────────────────────────────────────────────────────────────────
def _mux_audio(video_path: Path, audio_path: Path, match_name: str) -> Path:
    """
    Mux voiceover audio into silent video using FFmpeg.
    The output is trimmed to the shorter of video or audio (-shortest),
    ensuring perfect sync regardless of minor duration differences.
    Returns path to the final video with audio.
    """
    out_path = OUTPUT_DIR / f"{_safe(match_name)}_final.mp4"
    try:
        subprocess.run([
            _ffmpeg_exe(), "-y",
            "-i", str(video_path),
            "-i", str(audio_path),
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            str(out_path),
        ], check=True, capture_output=True, timeout=300)
        print(f"  [OK] Final video with audio: {out_path.name}")
        return out_path
    except subprocess.CalledProcessError as e:
        print(f"  [WARN] Audio mux failed: {e.stderr.decode(errors='replace')[:300]}")
        return video_path
    except subprocess.TimeoutExpired:
        print("  [WARN] Audio mux timed out — returning silent video.")
        return video_path


# STEP 7 — BURN SUBTITLES (Whisper SRT → FFmpeg)
# ─────────────────────────────────────────────────────────────────────────────
def burn_subtitles(video_path: Path, voiceover_path: Path,
                   match_name: str,
                   script_sections: Optional[dict] = None) -> Path:
    """
    1. Generate SRT from original script text (preferred — preserves Hinglish spelling).
       Falls back to Whisper transcription if script_sections not provided.
    2. Burn subtitles onto video using FFmpeg.
    Returns path to final subtitled video.
    """
    print(f"\n[STEP 7] Generating and burning subtitles...")

    srt_path = SUBS_DIR / f"{_safe(match_name)}_subtitles.srt"
    out_path  = OUTPUT_DIR / f"{_safe(match_name)}_subtitled.mp4"

    # Generate SRT — prefer script-based (correct Hinglish) over Whisper re-transcription
    if srt_path.exists() and srt_path.stat().st_size > 0:
        print(f"  Using cached SRT: {srt_path.name}")
    elif script_sections:
        # Use original script text → correct Hinglish spelling preserved
        try:
            from moviepy import AudioFileClip as _AFC
            vo_dur = _AFC(str(voiceover_path)).duration
        except Exception:
            vo_dur = 480.0  # fallback 8 min
        if not _script_to_srt(script_sections, vo_dur, srt_path):
            print("  [WARN] Script-based SRT failed — skipping subtitle burn.")
            return video_path
    elif not _generate_srt(voiceover_path, srt_path):
        print("  [WARN] SRT generation failed — skipping subtitle burn.")
        return video_path

    # Burn with FFmpeg
    # In FFmpeg filter graph syntax, commas in option values must be escaped as \,
    # On macOS, colons in file paths must also be escaped as \:
    srt_str = str(srt_path).replace("\\", "/")
    if sys.platform == "darwin":
        srt_str = srt_str.replace(":", "\\:")
    # Escape commas in force_style so FFmpeg doesn't treat them as option separators
    style = (
        "FontName=Arial\\,FontSize=18\\,PrimaryColour=&H00FFFFFF\\,"
        "OutlineColour=&H00000000\\,Outline=2\\,Bold=1\\,Alignment=2"
    )
    vf_arg = f"subtitles={srt_str}:force_style={style}"
    try:
        print(f"  Burning subtitles (FFmpeg)...")
        subprocess.run([
            _ffmpeg_exe(), "-y",
            "-i", str(video_path),
            "-vf", vf_arg,
            "-c:v", "libx264",
            "-c:a", "copy",
            "-preset", "fast",
            "-pix_fmt", "yuv420p",
            str(out_path),
        ], check=True, capture_output=True, timeout=1200)
        print(f"  [OK] Subtitled video: {out_path}")
        return out_path
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode(errors="replace")
        print(f"  [WARN] FFmpeg subtitle burn failed: {stderr[:300]}")
        return video_path
    except subprocess.TimeoutExpired:
        print("  [WARN] Subtitle burn timed out — returning un-subtitled video.")
        return video_path


def _script_to_srt(script_sections: dict, audio_duration: float, srt_path: Path) -> bool:
    """
    Generate SRT directly from original script text with proportional timing.
    Avoids the TTS→Whisper round-trip that corrupts Hinglish names like
    'Saqlain Mushtaq' → 'Saklein Mushtag'.
    Each section's text is split into ~10-word subtitle chunks; timing is
    distributed proportionally by character count across the full audio duration.
    """
    all_chunks = []
    for section_text in script_sections.values():
        clean = _clean_for_tts(section_text)
        words = clean.split()
        chunk = []
        for w in words:
            chunk.append(w)
            if len(chunk) >= 10 or (chunk and w[-1:] in ".!?"):
                all_chunks.append(" ".join(chunk))
                chunk = []
        if chunk:
            all_chunks.append(" ".join(chunk))

    if not all_chunks:
        return False

    total_chars = max(sum(len(c) for c in all_chunks), 1)
    blocks, t = [], 0.0
    for i, chunk in enumerate(all_chunks, 1):
        dur = max((len(chunk) / total_chars) * audio_duration, 1.0)
        end = min(t + dur, audio_duration)
        blocks.append(f"{i}\n{_srt_ts(t)} --> {_srt_ts(end)}\n{chunk}\n")
        t = end

    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    print(f"  [OK] Script-based SRT: {srt_path.name} ({len(blocks)} subtitle blocks)")
    return True


def _generate_srt(audio_path: Path, srt_path: Path) -> bool:
    """Transcribe audio with Whisper and write an SRT file (fallback only)."""
    try:
        import whisper
        print("  Transcribing voiceover for subtitles (Whisper base)...")
        model = whisper.load_model("base")
        result = model.transcribe(str(audio_path), verbose=False,
                                  language="en", task="transcribe",
                                  word_timestamps=True)
        srt = _to_srt(result.get("segments", []))
        with open(srt_path, "w", encoding="utf-8") as f:
            f.write(srt)
        print(f"  [OK] SRT saved: {srt_path}")
        return True
    except ImportError:
        print("  [WARN] openai-whisper not installed.")
        return False
    except Exception as e:
        print(f"  [WARN] Whisper SRT generation failed: {e}")
        return False


def _to_srt(segments: list) -> str:
    lines = []
    for i, s in enumerate(segments, 1):
        lines += [
            str(i),
            f"{_srt_ts(s['start'])} --> {_srt_ts(s['end'])}",
            s["text"].strip(),
            "",
        ]
    return "\n".join(lines)


def _srt_ts(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds - int(seconds)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


# ─────────────────────────────────────────────────────────────────────────────
# STEP 8 — GENERATE THUMBNAIL (Pillow)
# ─────────────────────────────────────────────────────────────────────────────
def generate_thumbnail(match_name: str, script_text: str) -> Optional[Path]:
    """
    Generate a professional 1280×720 YouTube thumbnail.

    Design language (like top cricket channels):
    - Deep near-black background with vivid gradient
    - GIANT score number as centrepiece (with gold drop-shadow)
    - Player name in India saffron (#FF6B00), bold
    - "TRIPLE CENTURY" red badge top-left
    - Venue/year context in sky-blue
    - Thin left saffron accent bar + thin bottom bar
    - "WATCH THE FULL STORY" call-to-action strip at bottom
    - Channel watermark top-right
    """
    print(f"\n[STEP 8] Generating thumbnail with Pillow...")
    out_path = THUMB_DIR / f"{_safe(match_name)}_thumbnail.jpg"

    try:
        from PIL import Image, ImageDraw

        W, H = 1280, 720
        img = Image.new("RGB", (W, H), (6, 6, 22))
        draw = ImageDraw.Draw(img)

        # ── Background: deep navy → very dark maroon gradient ───────────────
        for y in range(H):
            t = y / H
            r = int(6  + t * 32)
            g = int(6  + t *  4)
            b = int(22 + t *  8)
            draw.line([(0, y), (W, y)], fill=(r, g, b))

        # Subtle diagonal design lines (right half only)
        for i in range(6):
            xo = 440 + i * 22
            lc = (20, 14, 36)
            draw.line([(xo, 0), (xo + int(H * 0.55), H)], fill=lc, width=3)

        # ── Left accent bar (India saffron) ─────────────────────────────────
        draw.rectangle([0, 0, 14, H], fill=(255, 103, 0))

        player, score, ctx = _parse_match_info(match_name)

        # ── Giant score ──────────────────────────────────────────────────────
        if score:
            f_huge = _font(230)
            # Shadow layers (dark gold)
            for off in range(12, 0, -3):
                try:
                    draw.text((W // 2 + off, 268 + off), score,
                              font=f_huge, fill=(70, 45, 0), anchor="mm")
                except TypeError:
                    draw.text((W // 2 - 140 + off, 140 + off), score,
                              font=f_huge, fill=(70, 45, 0))
            # Gold glow (2 passes)
            for _ in range(2):
                try:
                    draw.text((W // 2, 268), score,
                              font=f_huge, fill=(200, 148, 18), anchor="mm")
                except TypeError:
                    draw.text((W // 2 - 140, 140), score,
                              font=f_huge, fill=(200, 148, 18))
            # White fill
            try:
                draw.text((W // 2, 268), score,
                          font=f_huge, fill=(255, 252, 210), anchor="mm")
            except TypeError:
                draw.text((W // 2 - 140, 140), score,
                          font=f_huge, fill=(255, 252, 210))

            # "RUNS" subscript
            f_runs = _font(50)
            _outlined(draw, "RUNS", (W // 2, 395), f_runs,
                      fill="#CCCCCC", outline="black", ow=2)
        else:
            f_big = _font(80)
            for i, ln in enumerate(_wrap(match_name.upper(), 16)[:3]):
                _outlined(draw, ln, (W // 2, 170 + i * 100), f_big,
                          fill="white", outline="black", ow=3)

        # ── Player name in India saffron ─────────────────────────────────────
        f_player = _font(88)
        _outlined(draw, player.upper(), (W // 2, 488), f_player,
                  fill="#FF6B00", outline="#000000", ow=4)

        # ── Top-left badge ───────────────────────────────────────────────────
        if score == "309":
            badge_label = "TRIPLE CENTURY"
        elif score in ("200", "201", "202"):
            badge_label = "DOUBLE CENTURY"
        else:
            badge_label = "HISTORIC INNINGS"
        f_badge = _font(33)
        bx1, by1, bx2, by2 = 30, 30, 318, 84
        draw.rectangle([bx1, by1, bx2, by2], fill=(185, 22, 22))
        draw.rectangle([bx1, by1, bx2, by2], outline=(230, 65, 65), width=2)
        try:
            draw.text(((bx1 + bx2) // 2, (by1 + by2) // 2), badge_label,
                      font=f_badge, fill="white", anchor="mm")
        except TypeError:
            draw.text((bx1 + 10, by1 + 12), badge_label,
                      font=f_badge, fill="white")

        # ── Context line (venue · year) ──────────────────────────────────────
        if ctx:
            f_ctx = _font(40)
            _outlined(draw, ctx.upper(), (W // 2, 564), f_ctx,
                      fill="#88C8FF", outline="#000000", ow=2)

        # ── Bottom CTA bar ───────────────────────────────────────────────────
        draw.rectangle([0, H - 74, W, H],     fill=(14, 10, 10))
        draw.rectangle([0, H - 74, W, H - 70], fill=(210, 52, 0))  # top trim
        f_cta = _font(36)
        _outlined(draw, "WATCH THE FULL STORY", (W // 2, H - 37), f_cta,
                  fill="white", outline="#000000", ow=2)

        # ── Channel watermark (top-right) ────────────────────────────────────
        f_ch = _font(22)
        _outlined(draw, "@nishantsingodia6449", (W - 22, 20), f_ch,
                  fill="#FFAA44", outline="#000000", ow=1, anchor="rb")

        img.save(str(out_path), "JPEG", quality=96)
        print(f"  [OK] Thumbnail: {out_path}")
        return out_path

    except ImportError:
        print("  [ERROR] Pillow not installed: pip install Pillow")
        return None
    except Exception as e:
        import traceback
        print(f"  [ERROR] Thumbnail failed: {e}")
        traceback.print_exc()
        return None


def _parse_match_info(match_name: str) -> tuple:
    score_m = re.search(r"\d{2,3}\*?", match_name)
    year_m  = re.search(r"\b(19|20)\d{2}\b", match_name)
    score   = score_m.group(0) if score_m else ""
    year    = year_m.group(0) if year_m else ""
    player  = match_name.split()[0] if match_name.split() else match_name
    remaining = (match_name
                 .replace(score, "").replace(year, "").replace(player, "").strip())
    ctx = f"{remaining} • {year}".strip(" •") if remaining else year
    return player, score, ctx


def _font(size: int):
    from PIL import ImageFont
    for fp in [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _outlined(draw, text: str, pos: tuple, font, fill="white",
              outline="black", ow: int = 2, anchor: str = "mm"):
    x, y = pos
    for dx in range(-ow, ow + 1):
        for dy in range(-ow, ow + 1):
            if dx or dy:
                try:
                    draw.text((x + dx, y + dy), text, font=font,
                              fill=outline, anchor=anchor)
                except TypeError:
                    draw.text((x + dx, y + dy), text, font=font, fill=outline)
    try:
        draw.text(pos, text, font=font, fill=fill, anchor=anchor)
    except TypeError:
        draw.text(pos, text, font=font, fill=fill)


def _wrap(text: str, width: int = 20) -> list:
    words, lines, cur, clen = text.split(), [], [], 0
    for w in words:
        if clen + len(w) + 1 > width and cur:
            lines.append(" ".join(cur))
            cur, clen = [w], len(w)
        else:
            cur.append(w)
            clen += len(w) + 1
    if cur:
        lines.append(" ".join(cur))
    return lines


def _badge(draw, text: str, pos: tuple, font):
    from PIL import ImageDraw
    x, y = pos
    try:
        draw.rounded_rectangle([x, y, x + 210, y + 55], radius=12,
                                fill=(200, 40, 40))
    except AttributeError:
        draw.rectangle([x, y, x + 210, y + 55], fill=(200, 40, 40))
    draw.text((x + 12, y + 10), text, font=font, fill="white")


# ─────────────────────────────────────────────────────────────────────────────
# HELPER — Parse script into named sections
# ─────────────────────────────────────────────────────────────────────────────
def parse_script_sections(script_text: str) -> dict:
    """Split the generated script into {SECTION_NAME: content} dict."""
    pattern = re.compile(
        r"^#{1,2}\s*(HOOK|CONTEXT|MATCH_ACTION|RECORD_MOMENT|LEGACY|OUTRO)",
        re.IGNORECASE | re.MULTILINE,
    )
    sections, current, buf = {}, "INTRO", []
    for line in script_text.splitlines():
        m = pattern.match(line)
        if m:
            sections[current] = "\n".join(buf).strip()
            current, buf = m.group(1).upper(), []
        else:
            buf.append(line)
    sections[current] = "\n".join(buf).strip()
    return sections


# ─────────────────────────────────────────────────────────────────────────────
# UTILITY
# ─────────────────────────────────────────────────────────────────────────────
def _safe(name: str) -> str:
    """Convert a match name to a filesystem-safe string."""
    return re.sub(r"[^\w\-]", "_", name)


# ─────────────────────────────────────────────────────────────────────────────
# INTERACTIVE FEEDBACK HELPER
# ─────────────────────────────────────────────────────────────────────────────
def _ask_feedback(step_name: str, output_path=None, content: str = "") -> str:
    """
    Pause the pipeline and ask the user for feedback on the current step.
    Returns 'retry' to redo the step, 'q' to quit, or any text to use as feedback.
    Empty return means continue.
    """
    print(f"\n{'═' * 62}")
    print(f"  [FEEDBACK] {step_name}")
    if output_path:
        print(f"  Output: {output_path}")
    if content:
        print(f"\n{content}\n")
    print(f"  [Enter]  Continue to next step")
    print(f"  [r]      Retry this step")
    print(f"  [q]      Quit pipeline")
    print(f"  [text]   Type feedback/edits and press Enter to apply")
    print(f"{'═' * 62}")
    try:
        response = input("  > ").strip()
    except (EOFError, KeyboardInterrupt):
        response = ""
    return response


# ─────────────────────────────────────────────────────────────────────────────
# MAIN — Orchestrate the full pipeline
# ─────────────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Cricket Video Bot — Hinglish YouTube videos from a match URL",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py --match "Sehwag 309 Multan 2004" \\
                 --cricinfo-url "https://www.espncricinfo.com/series/india-in-pakistan-2003-04-53556/pakistan-vs-india-1st-test-65082/full-scorecard"

  python main.py --match "Tendulkar 200 Gwalior 2010" \\
                 --cricinfo-url "https://..." --skip-scrape --skip-footage
        """,
    )
    parser.add_argument("--match", required=True,
                        help='Match label, e.g. "Sehwag 309 Multan 2004"')
    parser.add_argument("--cricinfo-url", required=True, dest="cricinfo_url",
                        help="Full ESPN Cricinfo scorecard / match URL")
    parser.add_argument("--skip-scrape",   action="store_true",
                        help="Load cached match data (skip web scrape)")
    parser.add_argument("--skip-script",   action="store_true",
                        help="Load cached script (skip Claude call)")
    parser.add_argument("--target-minutes", dest="target_minutes", type=int, default=5,
                        help="Target video length in minutes (default: 5). "
                             "Controls script word count: 5 min ≈ 650 words.")
    parser.add_argument("--skip-tts",      action="store_true",
                        help="Use cached voiceover (skip XTTS v2)")
    parser.add_argument("--skip-footage",  action="store_true",
                        help="Use existing files in footage/ (skip yt-dlp)")
    parser.add_argument("--reference-voice", dest="reference_voice", default=None,
                        help="Path to 10-30 sec WAV/MP3 for voice cloning "
                             "(e.g. voices/my_narrator.wav). "
                             "Skip to use built-in 'Kumar Dahl' speaker.")
    parser.add_argument("--voice-language", dest="voice_language", default="en",
                        choices=["en", "hi", "es", "fr", "de", "it",
                                 "pt", "pl", "tr", "ru", "ar", "zh-cn"],
                        help="TTS language. 'en' (default) handles Roman-script Hinglish "
                             "clearly and at natural speed. Use 'hi' for Devanagari/native.")
    parser.add_argument("--elevenlabs-voice", dest="elevenlabs_voice",
                        default="FFmp1h1BMl0iVHA0JxrI",
                        help="ElevenLabs voice ID (default: Adam). "
                             "Browse voices at labs.elevenlabs.io/voice-library. "
                             "Requires ELEVENLABS_API_KEY in .env")
    parser.add_argument("--elevenlabs-model", dest="elevenlabs_model",
                        default="eleven_flash_v2_5",
                        choices=["eleven_flash_v2_5", "eleven_turbo_v2_5",
                                 "eleven_multilingual_v2"],
                        help="ElevenLabs model (default: eleven_flash_v2_5 — cheapest & fast). "
                             "Use eleven_multilingual_v2 for best Hinglish quality.")
    parser.add_argument("--interactive", action="store_true",
                        help="Pause after each step to allow user feedback before continuing.")
    parser.add_argument("--skip-photos", action="store_true", dest="skip_photos",
                        help="Use existing photos in project/photos/ (skip auto-download)")
    parser.add_argument("--opening-frame", default=None, dest="opening_frame",
                        help="Filename of hero photo shown before HOOK title card "
                             "(must be in project/photos/)")
    parser.add_argument("--script-only", action="store_true", dest="script_only",
                        help="Generate script and stop. User provides audio manually "
                             "then re-runs with --audio-file.")
    parser.add_argument("--audio-file", default=None, dest="audio_file",
                        help="Filename in input/ folder to use as voiceover (skips TTS). "
                             "E.g. --audio-file Use_This_audio_for_Video.mp3")
    parser.add_argument("--skip-review", action="store_true", dest="skip_review",
                        help="Skip the photo review pause; auto-select opt1 for each slot.")
    parser.add_argument("--photos-per-moment", type=int, default=3,
                        dest="photos_per_moment",
                        help="Candidate photos to download per timeline slot (default: 3).")
    parser.add_argument("--build-only", action="store_true", dest="build_only",
                        help="Skip everything — read photos from disk and build video immediately.")
    args = parser.parse_args()

    print("=" * 62)
    print("  CRICKET VIDEO BOT  —  Full Pipeline")
    print(f"  Match   : {args.match}")
    print(f"  Cricinfo: {args.cricinfo_url[:70]}...")
    ref = args.reference_voice or f"Built-in '{DEFAULT_SPEAKER}'"
    print(f"  Voice   : {ref}  [{args.voice_language}]")
    print("=" * 62)

    t0 = time.time()
    ensure_dirs()
    _patch_ffmpeg_path()  # Make imageio-ffmpeg visible to Whisper and other tools

    safe  = _safe(args.match)

    # Init per-project folder first so we can use new paths for caching
    proj = _mv_init_project(args.match)
    proj_audio_dir = proj["audio"]   # = input/{slug}/

    # Data cache: check new input/{slug}/ location first, then old flat input/
    data_cache = proj["data"]
    if not data_cache.exists():
        data_cache = INPUT_DIR / f"{safe}_data.json"

    # Script cache: check new input/{slug}/script.txt first, then old flat input/
    script_cache = proj["script"]
    if not script_cache.exists():
        _old_script = INPUT_DIR / f"{safe}_script.txt"
        if _old_script.exists():
            script_cache = _old_script

    # ── Step 1: Scrape ─────────────────────────────────────────────────────
    if args.skip_scrape and data_cache.exists():
        print(f"\n[STEP 1] Using cached data: {data_cache.name}")
        with open(data_cache) as f:
            match_data = json.load(f)
    else:
        match_data = scrape_match_data(args.cricinfo_url, args.match)

    # ── Step 2: Script ─────────────────────────────────────────────────────
    photo_queries = {}
    if args.skip_script and script_cache.exists():
        print(f"\n[STEP 2] Using cached script: {script_cache.name}")
        with open(script_cache, encoding="utf-8") as f:
            script_text = f.read()
    else:
        script_text, photo_queries = generate_script(match_data, args.match,
                                                     target_minutes=args.target_minutes)

    sections = parse_script_sections(script_text)
    print(f"  Script sections: {[k for k in sections if sections[k]]}")
    word_count = len(script_text.split())
    print(f"  Word count: {word_count}")

    # Save script to project folder
    proj["script"].write_text(script_text, encoding="utf-8")

    # ── --script-only: stop here so user can generate audio manually ──────────
    if args.script_only:
        print("\n" + "=" * 62)
        print("  SCRIPT GENERATED — Pipeline stopped (--script-only)")
        print(f"  Script saved to: {proj['script']}")
        print()
        print("  Next steps:")
        print("  1. Read the script and generate your MP3 (ElevenLabs, human voice, etc.)")
        print(f"  2. Drop the MP3 into: {proj['audio']}/")
        print("  3. Re-run with --audio-file <filename> --skip-scrape --skip-script")
        print("=" * 62)
        return

    # Interactive feedback: review script before generating audio
    if args.interactive:
        script_preview = "\n".join(
            f"  [{sec}] {text[:120]}..." if len(text) > 120 else f"  [{sec}] {text}"
            for sec, text in sections.items() if text.strip()
        )
        response = _ask_feedback(
            "SCRIPT GENERATED",
            output_path=script_cache,
            content=f"Script ({word_count} words):\n{script_preview}",
        )
        if response.lower() == "q":
            print("  Pipeline stopped by user.")
            return
        elif response:
            feedback_note = response if response.lower() != "r" else ""
            print("  Re-generating script with feedback...")
            script_text, photo_queries = generate_script(
                match_data, args.match, feedback=feedback_note)
            sections = parse_script_sections(script_text)
            proj["script"].write_text(script_text, encoding="utf-8")

    # ── Step 3: Voiceover ──────────────────────────────────────────────────
    if args.audio_file:
        # User-provided audio — resolve in order: input/{slug}/ → input/ → absolute
        audio_candidate = proj_audio_dir / args.audio_file
        if not audio_candidate.exists():
            audio_candidate = INPUT_DIR / args.audio_file
        if not audio_candidate.exists():
            audio_candidate = Path(args.audio_file)
        if not audio_candidate.exists():
            print(f"\n[ERROR] Audio file not found: {args.audio_file}")
            print(f"  Looked in: {proj_audio_dir}  and  {INPUT_DIR}")
            sys.exit(1)
        voiceover_path = audio_candidate
        print(f"\n[STEP 3] Using user-provided audio: {voiceover_path.name}")
    else:
        # Auto-detect: if an .mp3/.wav exists in input/{slug}/, use it instead of TTS
        _audio_files = ([f for f in sorted(proj_audio_dir.iterdir())
                         if f.suffix.lower() in (".mp3", ".wav")]
                        if proj_audio_dir.exists() else [])
        if _audio_files:
            _auto = _audio_files[0]
            print(f"\n[STEP 3] Auto-detected audio: {_auto.name}  (skipping TTS)")
            args.audio_file = _auto.name
            voiceover_path  = _auto
        else:
            # TTS path
            vo_mp3 = proj_audio_dir / f"{safe}_voiceover.mp3"
            vo_wav = proj_audio_dir / f"{safe}_voiceover.wav"
            # Also check legacy locations
            for legacy in [AUDIO_DIR / f"{safe}_voiceover.mp3",
                           AUDIO_DIR / f"{safe}_voiceover.wav"]:
                if legacy.exists() and not vo_mp3.exists():
                    import shutil as _shutil
                    _shutil.copy2(str(legacy), str(proj_audio_dir / legacy.name))

            cached_vo = None
            for p in [vo_mp3, vo_wav]:
                if p.exists() and args.skip_tts:
                    cached_vo = p
                    break

            if cached_vo:
                print(f"\n[STEP 3] Using cached voiceover: {cached_vo.name}")
                voiceover_path = cached_vo
            else:
                ref_voice = Path(args.reference_voice) if args.reference_voice else None
                voiceover_path = generate_voiceover(
                    script_text, args.match,
                    reference_voice=ref_voice,
                    language=args.voice_language,
                    elevenlabs_voice=args.elevenlabs_voice,
                    elevenlabs_model=args.elevenlabs_model,
                )
                # Move voiceover into project folder
                if voiceover_path and voiceover_path.exists():
                    dest = proj_audio_dir / voiceover_path.name
                    if voiceover_path != dest:
                        import shutil as _shutil
                        _shutil.move(str(voiceover_path), str(dest))
                        voiceover_path = dest

            if args.interactive:
                response = _ask_feedback(
                    "VOICEOVER GENERATED — open the file, listen, then decide",
                    output_path=voiceover_path,
                )
                if response.lower() == "q":
                    print("  Pipeline stopped by user.")
                    return
                elif response.lower() == "r":
                    print("  Re-generating voiceover...")
                    ref_voice = Path(args.reference_voice) if args.reference_voice else None
                    voiceover_path = generate_voiceover(
                        script_text, args.match,
                        reference_voice=ref_voice,
                        language=args.voice_language,
                        elevenlabs_voice=args.elevenlabs_voice,
                        elevenlabs_model=args.elevenlabs_model,
                    )

    # Read voiceover duration (needed by both code paths)
    try:
        from moviepy import AudioFileClip as _AFC
        _vo_dur = _AFC(str(voiceover_path)).duration
        print(f"  Voiceover duration: {_vo_dur:.1f}s")
    except Exception:
        _vo_dur = 480.0
        print(f"  [WARN] Could not read voiceover duration — defaulting to 480s")

    # Resolve opening frame
    opening_frame_arg = getattr(args, "opening_frame", None)
    opening_frame = None
    if opening_frame_arg:
        candidate = proj["photos"] / opening_frame_arg
        if candidate.exists():
            opening_frame = candidate
        elif Path(opening_frame_arg).exists():
            opening_frame = Path(opening_frame_arg)
        else:
            print(f"  [WARN] Opening frame not found: {opening_frame_arg}")

    video_path = proj["video"]
    import os as _os
    _os.environ.setdefault("MAGICK_HOME", "/opt/homebrew")

    if args.audio_file:
        timeline_dir = proj["timeline"]
        timeline_dir.mkdir(parents=True, exist_ok=True)

        if args.build_only:
            # ── Build-only: read photos from disk, respect filename timing ──────
            print(f"\n[STEP 4] Build-only mode — reading photos from disk...")
            moments = _build_moments_from_disk(timeline_dir)
            if not moments:
                print("  [ERROR] No photos found in timeline dir — aborting.")
                sys.exit(1)
            print(f"  [OK] {len(moments)} photos loaded from disk")
        else:
            # ── New path: mention-level timeline (triggered by --audio-file) ──
            timeline_json = timeline_dir / "timeline.json"

            if timeline_json.exists():
                print(f"\n[STEP 4] Loading cached visual timeline from disk...")
                with open(timeline_json) as _f:
                    moments = json.load(_f)
                print(f"  [OK] {len(moments)} moments loaded")
            else:
                print(f"\n[STEP 4] Generating mention-level visual timeline...")
                moments = generate_visual_timeline(script_text, args.match, _vo_dur)

                print(f"\n[STEP 4] Refining timing with Whisper audio analysis...")
                moments = _add_whisper_timing(voiceover_path, moments)

                with open(timeline_json, "w") as _f:
                    json.dump(moments, _f, indent=2)
                print(f"  [OK] Timeline saved to {timeline_json}")

            # Step 4b: Split long moments for faster pacing (max 4s per photo)
            print(f"\n[STEP 4] Splitting long moments for faster pacing...")
            moments = _split_long_moments(moments, max_dur=4.0)

            # Step 4c: Download candidate photos per moment
            print(f"\n[STEP 4] Downloading timeline photos ({args.photos_per_moment} per slot)...")
            moments = _download_photos_for_timeline(
                moments, timeline_dir, n_per_moment=args.photos_per_moment)

            # Step 4c: Photo review pause
            _review_timeline_photos(moments, timeline_dir, skip=args.skip_review)

            # Step 4d: Re-read photos from disk (picks up user replacements)
            print(f"\n  Re-loading photos from disk...")
            moments = _reload_photos_from_disk(moments, timeline_dir)

        # Step 5: Build timeline-synced video
        print(f"\n[STEP 5] Building timeline-synced Ken Burns video...")
        _mv_build_video_from_timeline(moments, video_path, args.match,
                                      opening_frame=opening_frame)

    else:
        # ── Existing path: section-level (unchanged, backward compatible) ─────
        # Step 4: Auto-download match photos
        print(f"\n[STEP 4] Downloading match photos...")
        photo_dir = proj["photos"]

        existing_photos = _mv_scan_photos(photo_dir)
        skip_download = getattr(args, "skip_photos", False)

        if skip_download and existing_photos:
            print(f"  Using {len(existing_photos)} existing photos in {photo_dir}")
            photos = existing_photos
        else:
            if not photo_queries:
                photo_queries = _fallback_photo_queries(args.match, sections)
            n_dl = _auto_download_photos(photo_queries, photo_dir, n_per_section=3)
            print(f"  Total downloaded: {n_dl} photos")
            _review_photos_pause(photo_dir)
            photos = _mv_scan_photos(photo_dir)

        if not photos:
            print("  [WARN] No photos found — video will have only title cards.")

        # Step 5: Ken Burns video assembly
        print(f"\n[STEP 5] Building Ken Burns visual track...")
        print(f"  Voiceover duration: {_vo_dur:.1f}s — visual track will match")
        _mv_build_video(
            photos, sections, args.match, video_path,
            target_duration=_vo_dur,
            opening_frame=opening_frame,
        )

    # ── Step 6: Mux audio into video (no subtitles) ─────────────────────────
    print(f"\n[STEP 6] Muxing audio into video...")
    final_video = _mux_audio(video_path, voiceover_path, args.match)

    # ── Done ───────────────────────────────────────────────────────────────
    elapsed = time.time() - t0
    print("\n" + "=" * 62)
    print("  PIPELINE COMPLETE!")
    print(f"  Time elapsed : {elapsed / 60:.1f} min")
    print(f"\n  Output folder: {proj['root']}")
    print(f"  Final video  : {final_video}")
    print(f"  Script       : {proj['script']}")
    print(f"  Voiceover    : {voiceover_path}")
    print("\n  Upload to YouTube — Jai Hind!")
    print("=" * 62)


if __name__ == "__main__":
    main()
