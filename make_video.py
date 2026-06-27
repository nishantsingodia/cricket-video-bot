#!/usr/bin/env python3
"""
make_video.py — Cricket documentary video maker (visual track only)

Uses Approach C: MoviePy with cubic ease-in-out Ken Burns effect.
No audio, no subtitles — just smooth photo-based documentary visuals.

Usage (interactive wizard — just run with no args):
  python make_video.py

Usage (CLI):
  python make_video.py \\
    --match "Sehwag 309 Multan 2004" \\
    --photos footage/images/ \\
    --script input/Sehwag_309_Multan_2004_script.txt \\
    --output output/sehwag_video.mp4 \\
    --duration 420

Self-test (generates synthetic photos, verifies output, opens video):
  python make_video.py --self-test
"""

import argparse, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BASE_DIR    = Path(__file__).parent
OUTPUT_DIR  = BASE_DIR / "output"
FOOTAGE_DIR = BASE_DIR / "footage" / "images"
INPUT_DIR   = BASE_DIR / "input"
PROJECTS_DIR = BASE_DIR / "projects"

DEFAULT_SCRIPT   = INPUT_DIR / "Sehwag_309_Multan_2004_script.txt"
DEFAULT_OUTPUT   = OUTPUT_DIR / "sehwag_video.mp4"
DEFAULT_MATCH    = "Sehwag 309 Multan 2004"
DEFAULT_DURATION = 420  # 7 minutes


# ── Per-project folder utilities ─────────────────────────────────────────────────

import re as _re

def project_slug(match_name: str) -> str:
    """Convert match name to filesystem-safe slug. e.g. 'Sehwag 309 Multan 2004' → 'sehwag_309_multan_2004'"""
    return _re.sub(r'[^\w]+', '_', match_name.lower()).strip('_')


def project_paths(match_name: str) -> dict:
    """Return all standard paths for a project.

    Layout:
      input/{slug}/   — script.txt, data cache, user-provided audio
      output/{slug}/  — timeline photos, final video
    """
    slug = project_slug(match_name)
    inp  = INPUT_DIR  / slug
    out  = OUTPUT_DIR / slug
    return {
        "root":       out,
        "input_root": inp,
        "photos":     out / "photos",    # section-based (backward compat)
        "timeline":   out / "timeline",  # timeline photos + timeline.json
        "audio":      inp,               # user drops MP3/WAV here
        "script":     inp / "script.txt",
        "data":       inp / f"{slug}_data.json",
        "video":      out / "video.mp4",
    }


def init_project(match_name: str) -> dict:
    """Create project folder structure and return paths dict."""
    paths = project_paths(match_name)
    paths["input_root"].mkdir(parents=True, exist_ok=True)
    paths["root"].mkdir(parents=True, exist_ok=True)
    paths["photos"].mkdir(exist_ok=True)
    paths["timeline"].mkdir(exist_ok=True)
    return paths

# ── FFmpeg helpers ──────────────────────────────────────────────────────────────

def _ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe:
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"


def _ffprobe_exe():
    """Returns ffprobe path, or None if unavailable (imageio-ffmpeg ships no ffprobe)."""
    ff = Path(_ffmpeg_exe())
    probe = ff.parent / "ffprobe"
    if probe.exists():
        return str(probe)
    return shutil.which("ffprobe")  # may be None


# ── Script parsing ──────────────────────────────────────────────────────────────

def parse_script(path: Path) -> dict:
    """Parse a script file with ## SECTION_NAME headers → dict of section text."""
    sections = {}
    current, lines = None, []
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("## "):
                if current and lines:
                    sections[current] = "\n".join(lines).strip()
                current = stripped[3:].strip().upper().replace(" ", "_")
                lines = []
            elif current:
                lines.append(line.rstrip())
    if current and lines:
        sections[current] = "\n".join(lines).strip()
    return sections


def default_sections() -> dict:
    """Fallback sections when no script is provided."""
    return {
        "HOOK":          "Yaar, 2004 ka Multan Test. Ek aisa match jo cricket history mein hamesha yaad rahega.",
        "CONTEXT":       "Pakistan ka ghar. India ka daura. Sehwag batting pe aaye aur kuch aisa hua jo sab ne dekha.",
        "MATCH_ACTION":  "Ball ke baad ball, Sehwag ne maraa. Har shot ne crowd ko pagal kar diya. Koi nahi ruka.",
        "RECORD_MOMENT": "309 runs. Ek innings mein. Ek aadmi ne puri cricket ki duniya badal di.",
        "LEGACY":        "Aaj bhi log Sehwag ka naam sun ke jal jatey hain. Woh din hamesha yaad rahega.",
        "OUTRO":         "Subscribe karo aur comment mein batao — aapka favourite Sehwag innings kaunsi hai?",
    }


def parse_inline_script() -> dict:
    """Ask user to paste a script inline. Returns parsed sections dict."""
    print()
    print("  Paste your script below.")
    print("  Use '## SECTION_NAME' to start each section.")
    print("  Standard sections: HOOK, CONTEXT, MATCH_ACTION, RECORD_MOMENT, LEGACY, OUTRO")
    print("  Type END on a new line when done.")
    print()
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip().upper() == "END":
            break
        lines.append(line)

    if not lines:
        return {}

    # Write to temp file and parse
    tmp = Path(tempfile.mktemp(suffix=".txt"))
    tmp.write_text("\n".join(lines), encoding="utf-8")
    sections = parse_script(tmp)
    tmp.unlink(missing_ok=True)
    return sections


# ── Photo helpers ───────────────────────────────────────────────────────────────

def scan_photos(folder: Path) -> list:
    """Return sorted list of JPG/PNG paths in a folder."""
    jpgs = sorted(folder.glob("*.jpg")) + sorted(folder.glob("*.JPG"))
    pngs = sorted(folder.glob("*.png")) + sorted(folder.glob("*.PNG"))
    jpegs = sorted(folder.glob("*.jpeg")) + sorted(folder.glob("*.JPEG"))
    all_photos = sorted(set(jpgs + pngs + jpegs), key=lambda p: p.name)
    return all_photos


def _distribute_photos(photos: list, sections: dict) -> dict:
    """
    Distribute ALL photos across sections proportionally by word count.
    Every photo is used exactly once. Sections with more words get more photos.
    Minimum 1 photo per section that has text.
    """
    sec_names = list(sections.keys())
    word_counts = [len(sections[s].split()) for s in sec_names]
    total_words = max(sum(word_counts), 1)
    n = len(photos)

    # Compute real-valued allocations
    allocations = [n * wc / total_words for wc in word_counts]

    # Floor allocations, ensure at least 1 for non-empty sections
    floors = []
    for i, sec in enumerate(sec_names):
        if sections[sec].strip():
            floors.append(max(1, int(allocations[i])))
        else:
            floors.append(0)

    # Distribute remaining photos by largest fractional remainder
    assigned = sum(floors)
    remaining = n - assigned
    if remaining > 0:
        remainders = sorted(
            range(len(sec_names)),
            key=lambda i: allocations[i] - floors[i],
            reverse=True
        )
        for j in range(remaining):
            floors[remainders[j % len(remainders)]] += 1
    elif remaining < 0:
        # Over-assigned (can happen if min-1 forces exceed n)
        # Remove from highest-count sections first
        by_count = sorted(range(len(sec_names)), key=lambda i: -floors[i])
        for j in range(-remaining):
            idx = by_count[j % len(by_count)]
            if floors[idx] > 1:
                floors[idx] -= 1

    # Build result dict, assigning photos in order
    result = {}
    photo_idx = 0
    for i, sec in enumerate(sec_names):
        cnt = floors[i]
        result[sec] = photos[photo_idx:photo_idx + cnt]
        photo_idx += cnt
    return result


def _calc_photo_durations(sections: dict, assignment: dict,
                           target_total: float, title_dur: float = 2.5,
                           min_dur: float = 2.0, max_dur: float = 4.0) -> dict:
    """
    Calculate per-photo duration for each section, proportional to word count.
    Returns {section_name: seconds_per_photo}.
    """
    # Title cards removed — all time goes to photos
    total_photo_time = max(0.0, target_total)
    total_words = max(sum(len(v.split()) for v in sections.values()), 1)

    result = {}
    for sec, text in sections.items():
        words = len(text.split())
        sec_photos = assignment.get(sec, [])
        if not sec_photos:
            result[sec] = 0.0
            continue
        sec_time = total_photo_time * words / total_words
        per_photo = sec_time / len(sec_photos)
        per_photo = max(min_dur, min(max_dur, per_photo))
        result[sec] = per_photo
    return result


def _multiply_photos_for_duration(photos: list, target_total: float,
                                   max_dur: float = 4.0) -> list:
    """
    Duplicate photo list until we have enough to fill target_total at max_dur each.
    Used by the section-level path when there aren't enough unique photos.
    """
    needed = max(len(photos), int(target_total / max_dur) + 1)
    if len(photos) >= needed:
        return photos
    multiplied = []
    while len(multiplied) < needed:
        multiplied.extend(photos)
    print(f"  [Pacing] Expanded {len(photos)} photos → {needed} "
          f"(reusing with different KB variants to fill {target_total:.0f}s at ≤{max_dur}s each)")
    return multiplied[:needed]


# ── Font loader ─────────────────────────────────────────────────────────────────

def _load_font(size: int):
    for path in [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/SFNSDisplay.ttf",
    ]:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


# ── Synthetic test photo generator ─────────────────────────────────────────────

SECTION_THEMES = {
    "HOOK":          ((8, 8, 35),    (215, 55, 55)),
    "CONTEXT":       ((8, 30, 12),   (46, 160, 70)),
    "MATCH_ACTION":  ((8, 12, 38),   (50, 120, 220)),
    "RECORD_MOMENT": ((38, 26, 5),   (230, 175, 30)),
    "LEGACY":        ((10, 8, 40),   (80, 160, 255)),
    "OUTRO":         ((25, 8, 8),    (220, 100, 30)),
}


def make_test_photos(tmp_dir: Path, sections: list) -> list:
    """Generate visually distinct PIL test images for each section."""
    photos = []
    W, H = 1280, 720
    for i, sec in enumerate(sections):
        bg, accent = SECTION_THEMES.get(sec, ((20, 20, 40), (100, 100, 200)))
        img = Image.new("RGB", (W, H), bg)
        draw = ImageDraw.Draw(img)

        # Gradient background
        for y in range(H):
            t = y / H
            r = int(bg[0] + (accent[0] - bg[0]) * t * 0.35)
            g = int(bg[1] + (accent[1] - bg[1]) * t * 0.35)
            b = int(bg[2] + (accent[2] - bg[2]) * t * 0.35)
            draw.line([(0, y), (W, y)], fill=(r, g, b))

        # Diagonal texture lines
        for k in range(0, W + H, 60):
            lc = tuple(min(255, c + 18) for c in bg)
            draw.line([(k, 0), (0, k)], fill=lc, width=1)
            draw.line([(W, k), (k, H)], fill=lc, width=1)

        # Accent bars
        draw.rectangle([0, 0, W, 10], fill=accent)
        draw.rectangle([0, H - 10, W, H], fill=accent)
        draw.rectangle([0, 0, 12, H], fill=accent)

        # Section text
        f_big = _load_font(90)
        f_sm  = _load_font(32)
        try:
            draw.text((W // 2, H // 2 - 20), sec.replace("_", " "),
                      font=f_big, fill="white", anchor="mm",
                      stroke_width=3, stroke_fill="black")
            draw.text((W // 2, H // 2 + 70), f"TEST PHOTO {i + 1}",
                      font=f_sm, fill="#CCCCCC", anchor="mm")
        except TypeError:
            draw.text((W // 2 - 200, H // 2 - 60), sec.replace("_", " "),
                      font=f_big, fill="white")

        out = tmp_dir / f"test_{i:02d}_{sec}.jpg"
        img.save(out, quality=95)
        photos.append(out)

    return photos


# ── Ken Burns engine (Approach C) ──────────────────────────────────────────────

# 12 zoom/pan variants (expanded from original 6)
ZOOM_CONFIGS = [
    (1.0,  1.15,  0,  0),   # 0: zoom-in center
    (1.15, 1.0,   0,  0),   # 1: zoom-out center
    (1.0,  1.12,  1,  0),   # 2: pan-right
    (1.0,  1.12, -1,  0),   # 3: pan-left
    (1.0,  1.12,  0,  1),   # 4: pan-down
    (1.0,  1.12,  0, -1),   # 5: pan-up
    (1.0,  1.12,  1,  1),   # 6: diagonal down-right
    (1.0,  1.12, -1, -1),   # 7: diagonal up-left
    (1.0,  1.12,  1, -1),   # 8: diagonal up-right
    (1.0,  1.12, -1,  1),   # 9: diagonal down-left
    (1.0,  1.25,  0,  0),   # 10: dramatic slow zoom-in
    (1.25, 1.0,   0,  0),   # 11: dramatic slow zoom-out
]

VARIANT_NAMES = [
    "zoom-in center", "zoom-out center",
    "pan-right", "pan-left", "pan-down", "pan-up",
    "diagonal down-right", "diagonal up-left",
    "diagonal up-right", "diagonal down-left",
    "dramatic zoom-in", "dramatic zoom-out",
]


def _pick_kb_variant(idx: int, section_name: str = "", prev_variant: int = -1) -> int:
    """Deterministic-random KB variant. No adjacent repeats. Dramatic for key sections."""
    import random
    rng = random.Random(idx * 7 + hash(section_name) % 100)

    if section_name in ("RECORD_MOMENT", "HOOK"):
        candidates = [0, 10, 11]  # dramatic zooms only
    else:
        candidates = list(range(len(ZOOM_CONFIGS)))

    candidates = [c for c in candidates if c != prev_variant]
    if not candidates:
        candidates = list(range(len(ZOOM_CONFIGS)))
    return rng.choice(candidates)


def _kb_moviepy(img_path: Path, duration: float, kb_var: int):
    """Ken Burns clip with cubic ease-in-out (smooth start + end)."""
    from PIL import Image as _PIL_Image
    import numpy as np
    try:
        from moviepy import ImageSequenceClip
    except ImportError:
        from moviepy.editor import ImageSequenceClip

    SOURCE_W, SOURCE_H = 1536, 864
    OUT_W,    OUT_H    = 1280, 720

    zoom_start, zoom_end, pan_x, pan_y = ZOOM_CONFIGS[kb_var % len(ZOOM_CONFIGS)]

    # Load and fit into 1536×864 source with letterbox (black bars — never crops).
    # Portrait photos get black pillar bars on the sides.
    # Landscape photos fill the frame. Square photos get thin bars top/bottom.
    try:
        img = _PIL_Image.open(img_path).convert("RGB")
    except Exception as e:
        print(f"    [SKIP] {img_path.name} — unreadable ({e})")
        return None
    img_ratio = img.width / img.height
    src_ratio  = SOURCE_W / SOURCE_H
    if img_ratio > src_ratio:
        # Wider than 16:9 — fit width, bars top/bottom
        new_w = SOURCE_W;  new_h = int(SOURCE_W / img_ratio)
    else:
        # Taller than 16:9 (portrait) — fit height, bars on sides
        new_h = SOURCE_H;  new_w = int(SOURCE_H * img_ratio)
    img = img.resize((new_w, new_h), _PIL_Image.LANCZOS)
    canvas = _PIL_Image.new("RGB", (SOURCE_W, SOURCE_H), (0, 0, 0))
    canvas.paste(img, ((SOURCE_W - new_w) // 2, (SOURCE_H - new_h) // 2))
    img = canvas

    fps      = 25
    n_frames = max(1, int(duration * fps))
    frames   = []

    for i in range(n_frames):
        t_lin = i / max(n_frames - 1, 1)
        # Cubic ease-in-out: slow start and end, fast middle
        t = 3 * t_lin**2 - 2 * t_lin**3

        zoom   = zoom_start + (zoom_end - zoom_start) * t
        crop_w = int(OUT_W / zoom)
        crop_h = int(OUT_H / zoom)

        max_px = SOURCE_W - crop_w
        max_py = SOURCE_H - crop_h
        cx = int((SOURCE_W - crop_w) / 2 + pan_x * t * min(50, max_px // 2))
        cy = int((SOURCE_H - crop_h) / 2 + pan_y * t * min(35, max_py // 2))
        cx = max(0, min(cx, max_px))
        cy = max(0, min(cy, max_py))

        frame = img.crop((cx, cy, cx + crop_w, cy + crop_h))
        frame = frame.resize((OUT_W, OUT_H), _PIL_Image.LANCZOS)
        frames.append(frame)

    # Convert to numpy arrays all at once (faster than per-frame)
    import numpy as np
    frame_arrays = [np.array(f) for f in frames]
    return ImageSequenceClip(frame_arrays, fps=fps)


def _kb_ffmpeg_zoompan(img_path: Path, duration: float, kb_var: int,
                        temp_dir: Path, clip_idx: int,
                        fade_in: float = 0.4, fade_out: float = 0.4) -> "Path | None":
    """
    Generate a Ken Burns clip using FFmpeg's zoompan filter.
    ~50x faster than _kb_moviepy: no Python frame loop, no RAM accumulation.
    Outputs a temp H264 clip to temp_dir.
    """
    from PIL import Image as _PIL_Image

    SOURCE_W, SOURCE_H = 1536, 864
    OUT_W,    OUT_H    = 1280, 720
    FPS                = 25
    D = max(2, int(duration * FPS))

    # ── Letterbox into SOURCE dimensions (portrait → pillar bars) ────────────
    try:
        img = _PIL_Image.open(img_path).convert("RGB")
    except Exception as e:
        print(f"    [SKIP] {img_path.name} — unreadable ({e})")
        return None

    img_ratio = img.width / img.height
    src_ratio = SOURCE_W / SOURCE_H
    if img_ratio > src_ratio:
        new_w, new_h = SOURCE_W, int(SOURCE_W / img_ratio)
    else:
        new_h, new_w = SOURCE_H, int(SOURCE_H * img_ratio)

    img = img.resize((new_w, new_h), _PIL_Image.LANCZOS)
    canvas = _PIL_Image.new("RGB", (SOURCE_W, SOURCE_H), (0, 0, 0))
    canvas.paste(img, ((SOURCE_W - new_w) // 2, (SOURCE_H - new_h) // 2))

    temp_src = temp_dir / f"src_{clip_idx:04d}.png"
    canvas.save(str(temp_src))

    # ── Build zoompan expression with cubic ease-in-out ──────────────────────
    z_s, z_e, pan_x, pan_y = ZOOM_CONFIGS[kb_var % len(ZOOM_CONFIGS)]

    D_m1 = max(1, D - 1)
    # Cubic ease-in-out: t = 3x²-2x³  where x = on/(D-1), clamped to [0,1]
    ease   = f"(3*pow(min(1,on/{D_m1}),2)-2*pow(min(1,on/{D_m1}),3))"
    z_expr = f"{z_s:.4f}+{z_e - z_s:.4f}*{ease}"

    # Replicate z_expr inline for x/y (FFmpeg can't forward-ref the new zoom)
    z_cur  = f"({z_expr})"
    cx     = f"({SOURCE_W}/2-{OUT_W}/{z_cur}/2)"
    cy     = f"({SOURCE_H}/2-{OUT_H}/{z_cur}/2)"

    PX, PY = 50, 35
    x_expr = (f"max(0,min({SOURCE_W}-{OUT_W}/{z_cur},{cx}+{pan_x * PX}*{ease}))"
              if pan_x != 0 else
              f"max(0,min({SOURCE_W}-{OUT_W}/{z_cur},{cx}))")
    y_expr = (f"max(0,min({SOURCE_H}-{OUT_H}/{z_cur},{cy}+{pan_y * PY}*{ease}))"
              if pan_y != 0 else
              f"max(0,min({SOURCE_H}-{OUT_H}/{z_cur},{cy}))")

    # ── Assemble filter chain ─────────────────────────────────────────────────
    zp = (f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}'"
          f":d={D}:s={OUT_W}x{OUT_H}:fps={FPS}")

    fi_d  = min(fade_in,  duration * 0.3)
    fo_d  = min(fade_out, duration * 0.3)
    fo_st = max(0.0, duration - fo_d)
    fades = f",fade=t=in:st=0:d={fi_d:.3f},fade=t=out:st={fo_st:.3f}:d={fo_d:.3f}"

    out_clip = temp_dir / f"clip_{clip_idx:04d}.mp4"
    ffmpeg   = _ffmpeg_exe()
    cmd = [
        ffmpeg, "-y",
        "-loop", "1", "-framerate", str(FPS), "-i", str(temp_src),
        "-vf", zp + fades,
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        str(out_clip),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print(f"    [WARN] zoompan failed for {img_path.name}: {result.stderr[-200:]}")
            return None
        return out_clip
    except Exception as e:
        print(f"    [WARN] FFmpeg error for {img_path.name}: {e}")
        return None


def _reencode_video_clip(vid_path: Path, duration: float, temp_dir: Path,
                         clip_idx: int) -> "Path | None":
    """
    Re-encode a user-provided video clip to 1280x720 h264 25fps yuv420p
    so it can be concatenated with the Ken Burns photo clips.
    Scales/pads to 1280x720, trims to `duration` seconds.
    """
    OUT_W, OUT_H = 1280, 720
    FPS = 25
    out_clip = temp_dir / f"clip_{clip_idx:04d}.mp4"

    ffmpeg = _ffmpeg_exe()
    vf = (f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease,"
          f"pad={OUT_W}:{OUT_H}:(ow-iw)/2:(oh-ih)/2:color=black,"
          f"fps={FPS},format=yuv420p")

    cmd = [
        ffmpeg, "-y",
        "-i", str(vid_path),
        "-t", f"{duration:.3f}",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-an",  # strip audio — voiceover is muxed later
        str(out_clip),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        return out_clip
    except Exception as e:
        print(f"    [SKIP] {vid_path.name} — re-encode failed ({e})")
        return None


def _kb_ffmpeg_static(img_path: Path, duration: float, temp_dir: Path,
                       clip_idx: int,
                       fade_in: float = 0.4, fade_out: float = 0.4) -> "Path | None":
    """
    Output a still image clip — letterboxed to 1280x720, fade in/out only.
    No zoom, no pan. Used when '_static' appears in the filename.
    """
    from PIL import Image as _PIL_Image

    SOURCE_W, SOURCE_H = 1536, 864
    OUT_W,    OUT_H    = 1280, 720
    FPS                = 25

    try:
        img = _PIL_Image.open(img_path).convert("RGB")
    except Exception as e:
        print(f"    [SKIP] {img_path.name} — unreadable ({e})")
        return None

    img_ratio = img.width / img.height
    src_ratio = SOURCE_W / SOURCE_H
    if img_ratio > src_ratio:
        new_w, new_h = SOURCE_W, int(SOURCE_W / img_ratio)
    else:
        new_h, new_w = SOURCE_H, int(SOURCE_H * img_ratio)

    img = img.resize((new_w, new_h), _PIL_Image.LANCZOS)
    canvas = _PIL_Image.new("RGB", (SOURCE_W, SOURCE_H), (0, 0, 0))
    canvas.paste(img, ((SOURCE_W - new_w) // 2, (SOURCE_H - new_h) // 2))

    temp_src = temp_dir / f"src_{clip_idx:04d}.png"
    canvas.save(str(temp_src))

    fi_d  = min(fade_in,  duration * 0.3)
    fo_d  = min(fade_out, duration * 0.3)
    fo_st = max(0.0, duration - fo_d)
    fades = (f"scale={OUT_W}:{OUT_H},"
             f"fade=t=in:st=0:d={fi_d:.3f},"
             f"fade=t=out:st={fo_st:.3f}:d={fo_d:.3f}")

    out_clip = temp_dir / f"clip_{clip_idx:04d}.mp4"
    ffmpeg   = _ffmpeg_exe()
    cmd = [
        ffmpeg, "-y",
        "-loop", "1", "-framerate", str(FPS), "-i", str(temp_src),
        "-vf", fades,
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        str(out_clip),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print(f"    [WARN] static clip failed for {img_path.name}: {result.stderr[-200:]}")
            return None
        return out_clip
    except Exception as e:
        print(f"    [WARN] FFmpeg error for {img_path.name}: {e}")
        return None


def _title_clip_moviepy(section_name: str, match_name: str, duration: float = 2.5):
    """Title card clip with colored accent per section."""
    import numpy as np
    try:
        from moviepy import ImageClip
    except ImportError:
        from moviepy.editor import ImageClip

    W, H   = 1280, 720
    bg     = (13, 13, 43)
    accent_map = {
        "HOOK":          (215, 55, 55),
        "CONTEXT":       (46, 160, 70),
        "MATCH_ACTION":  (50, 120, 220),
        "RECORD_MOMENT": (230, 175, 30),
        "LEGACY":        (80, 160, 255),
        "OUTRO":         (220, 100, 30),
    }
    accent = accent_map.get(section_name, (100, 100, 200))

    img  = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    # Subtle gradient
    for y in range(H):
        t = y / H
        r = int(bg[0] + (accent[0] - bg[0]) * t * 0.18)
        g = int(bg[1] + (accent[1] - bg[1]) * t * 0.18)
        b = int(bg[2] + (accent[2] - bg[2]) * t * 0.18)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    # Accent borders
    draw.rectangle([0, 0, W, 8],    fill=accent)
    draw.rectangle([0, H - 8, W, H], fill=accent)
    draw.rectangle([0, 0, 10, H],   fill=accent)

    # Text
    f_big = _load_font(100)
    f_sm  = _load_font(30)
    label = section_name.replace("_", " ")
    try:
        draw.text((W // 2, H // 2 - 10), label,
                  font=f_big, fill="white", anchor="mm",
                  stroke_width=3, stroke_fill="black")
        draw.text((W // 2, H // 2 + 80), match_name.upper(),
                  font=f_sm, fill="#AAAAAA", anchor="mm")
    except TypeError:
        draw.text((80, H // 2 - 60), label, font=f_big, fill="white")

    return ImageClip(np.array(img)).with_duration(duration)


# ── Thumbnail generator ─────────────────────────────────────────────────────────

# Player name lookup (first-word → full name)
_PLAYER_NAMES = {
    "sehwag":  "Virender Sehwag",
    "sachin":  "Sachin Tendulkar",
    "kohli":   "Virat Kohli",
    "rohit":   "Rohit Sharma",
    "dravid":  "Rahul Dravid",
    "ganguly": "Sourav Ganguly",
    "laxman":  "VVS Laxman",
    "dhoni":   "MS Dhoni",
    "sharma":  "Rohit Sharma",
    "bumrah":  "Jasprit Bumrah",
}


def _thumb_text_layer(W: int, H: int, player: str, score: str,
                      event: str, detail: str) -> "Image":
    """Draw text overlay on a transparent RGBA canvas for thumbnail."""
    from PIL import ImageFilter
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw  = ImageDraw.Draw(layer)

    # Dark gradient band across bottom 45%
    band_top = int(H * 0.55)
    for y in range(band_top, H):
        alpha = int(200 * (y - band_top) / (H - band_top))
        draw.line([(0, y), (W, y)], fill=(0, 0, 0, alpha))

    def _glow_text(d, pos, text, font, color, glow_color=(255, 200, 0)):
        """Draw blurred glow behind text then sharp text on top."""
        glow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow_layer)
        gd.text(pos, text, font=font, fill=(*glow_color, 180))
        blurred = glow_layer.filter(ImageFilter.GaussianBlur(radius=8))
        layer.alpha_composite(blurred)
        d.text(pos, text, font=font, fill=color)

    pad = 48
    y = band_top + 20

    # Player name (white, 52px)
    f_player = _load_font(52)
    _glow_text(draw, (pad, y), player.upper(), f_player,
               (255, 255, 255, 255), (200, 200, 255))
    y += 60

    # Score (gold, 120px)
    f_score = _load_font(120)
    _glow_text(draw, (pad, y), score, f_score,
               (255, 215, 0, 255), (255, 165, 0))
    y += 130

    # Event label (white, 36px)
    f_event = _load_font(36)
    _glow_text(draw, (pad, y), event, f_event,
               (255, 255, 255, 230), (255, 255, 200))
    y += 50

    # Match detail (light grey, 26px)
    f_detail = _load_font(26)
    draw.text((pad, y), detail, font=f_detail, fill=(200, 200, 200, 200))

    return layer


def _parse_thumb_info(match_name: str) -> dict:
    """Extract player, score, event, detail from match name like 'Sehwag 309 Multan 2004'."""
    words = match_name.split()
    # Player: first word
    first = words[0].lower() if words else "player"
    player = _PLAYER_NAMES.get(first, words[0] if words else "Player")
    # Score: first integer
    score = next((w for w in words if w.isdigit()), "")
    score_int = int(score) if score else 0
    # Event
    if score_int >= 300:
        event = "TRIPLE CENTURY"
    elif score_int >= 200:
        event = "DOUBLE CENTURY"
    elif score_int >= 100:
        event = "CENTURY"
    else:
        event = "LEGENDARY INNINGS"
    # Venue + year: last two non-player, non-score words
    others = [w for w in words[1:] if not w.isdigit() or len(w) != 4]
    year   = next((w for w in reversed(words) if w.isdigit() and len(w) == 4), "")
    venue  = next((w for w in words[1:] if not w.isdigit() and len(w) > 3), "")
    detail = f"{venue.upper()} {year} · IND vs PAK".strip(" ·")
    return {"player": player, "score": score, "event": event, "detail": detail}


def generate_thumbnail(photo_path: "Path | None", match_name: str,
                       out_static: Path, out_anim: Path) -> bool:
    """
    Generate static thumbnail.jpg (1280×720) and animated thumbnail_anim.mp4 (5s).
    Uses Wand (ImageMagick) for colour grading if available, PIL as fallback.
    photo_path: background photo; if None, uses a dark gradient.
    """
    import os as _os
    W, H = 1280, 720

    info = _parse_thumb_info(match_name)

    # ── 1. Load + letterbox background photo ──────────────────────────────────
    if photo_path and Path(photo_path).exists():
        bg = Image.open(photo_path).convert("RGB")
        # Letterbox into 1280×720
        ir = bg.width / bg.height
        sr = W / H
        if ir > sr:
            nw, nh = W, int(W / ir)
        else:
            nh, nw = H, int(H * ir)
        bg = bg.resize((nw, nh), Image.LANCZOS)
        canvas = Image.new("RGB", (W, H), (0, 0, 0))
        canvas.paste(bg, ((W - nw) // 2, (H - nh) // 2))
        bg = canvas
    else:
        # Dark blue-black gradient background
        bg = Image.new("RGB", (W, H), (10, 10, 30))
        draw_bg = ImageDraw.Draw(bg)
        for y in range(H):
            v = int(30 * (1 - y / H))
            draw_bg.line([(0, y), (W, y)], fill=(v, v, v + 20))

    # ── 2. Wand colour grade (if available) ───────────────────────────────────
    try:
        _os.environ.setdefault("MAGICK_HOME", "/opt/homebrew")
        from wand.image import Image as WandImage
        from wand.color import Color as WandColor

        buf = bg.tobytes()
        with WandImage.from_array(buf, channel_map="RGB",
                                  width=W, height=H) as wimg:
            wimg.modulate(brightness=88, saturation=140)
            # Warm orange tint via soft-light composite
            with WandImage(width=W, height=H,
                           background=WandColor("rgba(255,120,30,0.18)")) as warm:
                wimg.composite(warm, operator="soft_light")
            bg_graded = Image.frombytes("RGB", (W, H), wimg.make_blob("RGB"))
    except Exception:
        bg_graded = bg  # PIL only, no colour grade

    # ── 3. Vignette overlay (PIL radial darkening) ────────────────────────────
    import numpy as np
    vx, vy = np.meshgrid(np.linspace(-1, 1, W), np.linspace(-1, 1, H))
    vig_alpha = (np.clip(np.sqrt(vx**2 + vy**2) - 0.4, 0, 1) * 0.65 * 255).astype(np.uint8)
    vignette = Image.fromarray(vig_alpha, mode="L")
    vig_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    vig_layer.putalpha(vignette)
    bg_rgba = bg_graded.convert("RGBA")
    bg_rgba.alpha_composite(vig_layer)

    # ── 4. Text overlay ───────────────────────────────────────────────────────
    text_layer = _thumb_text_layer(W, H, info["player"], info["score"],
                                   info["event"], info["detail"])
    bg_rgba.alpha_composite(text_layer)
    static_img = bg_rgba.convert("RGB")

    # ── 5. Save static thumbnail ──────────────────────────────────────────────
    out_static.parent.mkdir(parents=True, exist_ok=True)
    static_img.save(str(out_static), "JPEG", quality=95)
    print(f"  Thumbnail: {out_static}")

    # ── 6. Animated thumbnail (5s zoom-out + text fade-in) ────────────────────
    try:
        try:
            from moviepy import ImageSequenceClip
        except ImportError:
            from moviepy.editor import ImageSequenceClip

        fps    = 25
        frames = []
        bg_arr = np.array(bg_graded)
        vig_np = np.stack([np.array(vig_layer.split()[3])] * 3, axis=2) / 255.0
        text_np = np.array(text_layer.convert("RGBA")).astype(float)
        text_rgb = text_np[:, :, :3]
        text_a   = text_np[:, :, 3:4] / 255.0

        for i in range(int(5 * fps)):
            t = i / (5 * fps - 1)
            # Pull-back zoom: 1.10 → 1.00
            zoom = 1.10 - 0.10 * t
            crop_w = int(W / zoom)
            crop_h = int(H / zoom)
            x0 = (W - crop_w) // 2
            y0 = (H - crop_h) // 2
            frame = Image.fromarray(bg_arr).crop((x0, y0, x0+crop_w, y0+crop_h))
            frame = frame.resize((W, H), Image.LANCZOS)
            fa = np.array(frame).astype(float)
            # Vignette
            fa = fa * (1 - vig_np * 0.65)
            # Text fade-in: 0→1 between t=0.2 and t=0.5
            text_alpha = max(0.0, min(1.0, (t - 0.2) / 0.30)) * text_a
            fa = fa * (1 - text_alpha) + text_rgb * text_alpha
            frames.append(np.clip(fa, 0, 255).astype(np.uint8))

        clip = ImageSequenceClip(frames, fps=fps)
        out_anim.parent.mkdir(parents=True, exist_ok=True)
        clip.write_videofile(str(out_anim), codec="libx264", fps=fps,
                             ffmpeg_params=["-pix_fmt", "yuv420p"],
                             logger=None)
        print(f"  Animated thumbnail: {out_anim}")
    except Exception as e:
        print(f"  [WARN] Animated thumbnail failed: {e}")

    return True


# ── Core video builder ──────────────────────────────────────────────────────────

def build_video(photos: list, sections: dict, match_name: str,
                out_path: Path, target_duration: int = DEFAULT_DURATION,
                opening_frame: Path = None) -> bool:
    """
    Build the video. Returns True on success.

    Photos are distributed proportionally to section word counts.
    Per-photo duration is proportional to section word count, clamped 8–25s.

    opening_frame: optional Path to a photo shown BEFORE the first title card.
                   Plays for 6s with a slow zoom-in, then fades to black.
    """
    try:
        try:
            from moviepy import concatenate_videoclips
            from moviepy.video.fx import FadeIn, FadeOut
            def _fi(c, t): return c.with_effects([FadeIn(t)])
            def _fo(c, t): return c.with_effects([FadeOut(t)])
        except ImportError:
            from moviepy.editor import concatenate_videoclips
            from moviepy.video.fx.all import fadein as _fi, fadeout as _fo
    except ImportError:
        print("\n[ERROR] MoviePy not installed. Run: pip install moviepy")
        return False

    TITLE_DUR = 2.5
    FADE_DUR  = 0.4

    photos = _multiply_photos_for_duration(photos, target_duration, max_dur=4.0)
    assignment = _distribute_photos(photos, sections)
    durations  = _calc_photo_durations(sections, assignment,
                                       target_duration, title_dur=TITLE_DUR)

    # Print plan
    print()
    print("  Photo assignment:")
    total_photos = sum(len(v) for v in assignment.values())
    for sec, sec_photos in assignment.items():
        dur = durations.get(sec, 0)
        if sec_photos:
            print(f"    {sec:16s} → {len(sec_photos):2d} photo(s) × {dur:.0f}s each "
                  f"({len(sec_photos) * dur:.0f}s)")
    print(f"  Total photos: {total_photos}")
    est = TITLE_DUR * len(sections) + sum(
        len(assignment[s]) * durations.get(s, 0) for s in sections
    )
    print(f"  Estimated duration: {est:.0f}s ({est/60:.1f} min)")
    print()

    all_clips = []
    kb_counter = 0
    prev_variant = -1

    # Opening hero frame — plays BEFORE the first title card
    if opening_frame:
        op = Path(opening_frame)
        if op.exists():
            print("  Adding opening hero frame (6s zoom-in)...")
            hero = _kb_moviepy(op, 6.0, 10)   # variant 10 = dramatic zoom-in
            if hero is not None:
                try:
                    hero = _fo(hero, 1.0)
                except Exception:
                    pass
                all_clips.append(hero)
                prev_variant = 10
        else:
            print(f"  [WARN] Opening frame not found: {op} — skipping")

    for i, (sec_name, sec_photos) in enumerate(assignment.items()):
        if not sec_photos:
            continue

        # Title cards intentionally removed — viewers don't need section labels
        print(f"  [{i+1}/{len(sections)}] {sec_name} — {len(sec_photos)} photo(s)")

        # Ken Burns photo clips
        photo_dur = durations.get(sec_name, 12.0)
        for j, photo in enumerate(sec_photos):
            variant = _pick_kb_variant(kb_counter, sec_name, prev_variant)
            variant_name = VARIANT_NAMES[variant]
            print(f"    photo {j+1}/{len(sec_photos)}: {photo.name} "
                  f"({photo_dur:.0f}s, {variant_name})")
            clip = _kb_moviepy(photo, photo_dur, variant)
            if clip is not None:
                try:
                    clip = _fi(clip, FADE_DUR)
                    clip = _fo(clip, FADE_DUR)
                except Exception:
                    pass
                all_clips.append(clip)
            prev_variant = variant
            kb_counter += 1

    if not all_clips:
        print("[ERROR] No clips generated — check photos and sections.")
        return False

    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"\n  Rendering {len(all_clips)} clips → {out_path} ...")
    print(f"  (This takes 2–5 minutes for 18 photos — please wait)")

    video = concatenate_videoclips(all_clips, method="compose")
    try:
        video.write_videofile(
            str(out_path),
            codec="libx264",
            audio=False,
            fps=25,
            preset="fast",
            logger=None,
            ffmpeg_params=["-pix_fmt", "yuv420p"],
        )
    except Exception as e:
        print(f"\n[ERROR] Render failed: {e}")
        import traceback
        traceback.print_exc()
        return False
    finally:
        video.close()

    # ── Generate thumbnails ────────────────────────────────────────────────────
    # Best photo: opening frame > first RECORD_MOMENT photo > first photo overall
    thumb_photo = None
    if opening_frame and Path(opening_frame).exists():
        thumb_photo = Path(opening_frame)
    else:
        for sec_name, sec_photos in assignment.items():
            if "RECORD" in sec_name and sec_photos:
                thumb_photo = sec_photos[0]
                break
        if thumb_photo is None and photos:
            thumb_photo = photos[0]

    try:
        thumb_static = out_path.parent / "thumbnail.jpg"
        thumb_anim   = out_path.parent / "thumbnail_anim.mp4"
        print("\n  Generating thumbnails...")
        generate_thumbnail(thumb_photo, match_name, thumb_static, thumb_anim)
    except Exception as e:
        print(f"  [WARN] Thumbnail generation failed: {e}")

    return True


# ── Timeline-synced video build ──────────────────────────────────────────────────

def build_video_from_timeline(moments: list, out_path: Path, match_name: str,
                               opening_frame: Path = None) -> bool:
    """
    Build Ken Burns visual track from a visual timeline using FFmpeg zoompan.
    Each clip is generated natively by FFmpeg (no Python frame loop, no RAM spike).
    Clips are concatenated with FFmpeg concat demuxer (bitstream copy — instant).
    ~50x faster than the MoviePy/PIL approach that caused multi-hour renders.
    """
    temp_dir = out_path.parent / "_tmp_kb"
    temp_dir.mkdir(parents=True, exist_ok=True)

    clip_paths = []
    kb_counter = 0
    clip_idx   = 0
    prev_variant = -1

    # Opening hero frame (6s, dramatic zoom-in, fade-out only)
    if opening_frame:
        op = Path(opening_frame)
        if op.exists():
            print("  Adding opening hero frame (6s dramatic zoom-in)...")
            c = _kb_ffmpeg_zoompan(op, 6.0, 10, temp_dir, clip_idx,
                                   fade_in=0.0, fade_out=1.0)
            if c:
                clip_paths.append(c)
                clip_idx += 1
                prev_variant = 10
        else:
            print(f"  [WARN] Opening frame not found: {op} — skipping")

    print(f"\n  Building {len(moments)} visual moments via FFmpeg zoompan...")

    for i, moment in enumerate(moments):
        photo_path = moment.get("photo_path")
        if photo_path is None:
            continue

        photo_dur  = max(0.5, moment["end_time"] - moment["start_time"])
        is_video   = moment.get("is_video", False) or Path(photo_path).suffix.lower() == ".mp4"
        is_static  = "_static" in Path(photo_path).stem.lower()

        if is_video:
            print(f"  [{i+1:03d}] {Path(photo_path).name[:50]}  ({photo_dur:.1f}s, video clip)")
            c = _reencode_video_clip(Path(photo_path), photo_dur, temp_dir, clip_idx)
        elif is_static:
            print(f"  [{i+1:03d}] {Path(photo_path).name[:50]}  ({photo_dur:.1f}s, still)")
            c = _kb_ffmpeg_static(Path(photo_path), photo_dur, temp_dir, clip_idx)
        else:
            section_name = moment.get("section", "")
            variant = _pick_kb_variant(kb_counter, section_name, prev_variant)
            variant_name = VARIANT_NAMES[variant]
            print(f"  [{i+1:03d}] {Path(photo_path).name[:50]}  ({photo_dur:.1f}s, {variant_name})")
            c = _kb_ffmpeg_zoompan(Path(photo_path), photo_dur, variant, temp_dir, clip_idx)
            prev_variant = variant
            kb_counter += 1

        if c:
            clip_paths.append(c)
            clip_idx += 1

    if not clip_paths:
        print("[ERROR] No clips generated — check photos.")
        shutil.rmtree(str(temp_dir), ignore_errors=True)
        return False

    # Concatenate all clips using FFmpeg concat demuxer (bitstream copy = instant)
    concat_txt = temp_dir / "concat.txt"
    with open(str(concat_txt), "w") as f:
        for p in clip_paths:
            f.write(f"file '{p.absolute()}'\n")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"\n  Concatenating {len(clip_paths)} clips → {out_path} ...")

    ffmpeg = _ffmpeg_exe()
    try:
        subprocess.run([
            ffmpeg, "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_txt),
            "-c", "copy",
            str(out_path),
        ], check=True, capture_output=True, timeout=600)
    except Exception as e:
        print(f"[ERROR] Concat failed: {e}")
        shutil.rmtree(str(temp_dir), ignore_errors=True)
        return False

    shutil.rmtree(str(temp_dir), ignore_errors=True)
    return True


# ── Video quality check ─────────────────────────────────────────────────────────

def check_video(path: Path) -> dict:
    """Verify output video using ffprobe or ffmpeg -i fallback."""
    if not path.exists() or path.stat().st_size == 0:
        return {"ok": False, "issues": ["file not found or empty"]}

    size   = path.stat().st_size
    issues = []

    probe = _ffprobe_exe()
    if probe:
        import json
        result = subprocess.run(
            [probe, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
                vstream = next(
                    (s for s in data.get("streams", []) if s.get("codec_type") == "video"), None
                )
                if not vstream:
                    issues.append("no video stream")
                else:
                    pix_fmt = vstream.get("pix_fmt", "")
                    if pix_fmt == "yuva420p":
                        issues.append("yuva420p pixel format (black screen!)")
                duration = float(data.get("format", {}).get("duration", 0))
                codec    = vstream.get("codec_name", "?") if vstream else "?"
                pix_fmt  = vstream.get("pix_fmt", "?") if vstream else "?"
            except Exception:
                duration, codec, pix_fmt = 0.0, "?", "?"
        else:
            duration, codec, pix_fmt = 0.0, "?", "?"
    else:
        # Fallback: parse ffmpeg -i stderr
        result = subprocess.run(
            [_ffmpeg_exe(), "-i", str(path)],
            capture_output=True, text=True
        )
        stderr  = result.stderr
        codec   = "h264" if "h264" in stderr else ("hevc" if "hevc" in stderr else "?")
        pix_fmt = "yuva420p" if "yuva420p" in stderr else \
                  ("yuv420p" if "yuv420p" in stderr else "?")
        duration = 0.0
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", stderr)
        if m:
            h, mn, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            duration = h * 3600 + mn * 60 + s
        if pix_fmt == "yuva420p":
            issues.append("yuva420p pixel format (black screen!)")
        if "Video:" not in stderr:
            issues.append("no video stream detected")

    if duration < 3:
        issues.append(f"too short ({duration:.1f}s)")
    if size < 50_000:
        issues.append(f"suspiciously small file ({size // 1024} KB)")

    return {
        "ok":       not issues,
        "issues":   issues,
        "duration": duration,
        "size_kb":  size // 1024,
        "codec":    codec,
        "pix_fmt":  pix_fmt,
    }


# ── Interactive wizard ──────────────────────────────────────────────────────────

def run_wizard():
    """Interactive wizard for zero-argument mode."""
    print()
    print("=" * 44)
    print("  Cricket Video Maker")
    print("=" * 44)

    # Step 1 — Match name
    print()
    print("Step 1/5 — Match Name")
    match_name = input(f'  Enter match label [{DEFAULT_MATCH}]: ').strip()
    if not match_name:
        match_name = DEFAULT_MATCH

    # Init per-project folder
    paths = init_project(match_name)
    photo_dir = paths["photos"]
    print()
    print(f"  Project folder: {paths['root']}")
    print(f"  Drop your photos into: {photo_dir}")

    # Step 2 — Photos
    print()
    print("Step 2/5 — Photos")
    photos = scan_photos(photo_dir)

    while not photos:
        print(f"  No photos found in: {photo_dir}")
        print()
        print("  Please drop your JPG/PNG photos into that folder.")
        print("  Name them 01.jpg, 02.jpg... to control display order.")
        print("  Or use any names — they'll be sorted alphabetically.")
        print()
        ans = input("  Press Enter when photos are ready (or Q to quit): ").strip()
        if ans.upper() == "Q":
            print("  Quitting.")
            return
        photos = scan_photos(photo_dir)

    print(f"  Found {len(photos)} photo(s):")
    for p in photos[:8]:
        print(f"    {p.name}")
    if len(photos) > 8:
        print(f"    ... and {len(photos) - 8} more")

    # Step 3 — Opening hero frame
    print()
    print("Step 3/5 — Opening Hero Frame (optional)")
    print("  This is the VERY FIRST image viewers see — before the HOOK title card.")
    print("  Use your most dramatic shot: e.g. Sehwag hitting the six, or the 300-run celebration.")
    print()
    opening_frame_input = input(f"  Filename from {photo_dir}/ (or press Enter to skip): ").strip()
    opening_frame = None
    if opening_frame_input:
        candidate = photo_dir / opening_frame_input
        if candidate.exists():
            opening_frame = candidate
            print(f"  ✓ Opening frame: {candidate.name}")
        else:
            print(f"  [WARN] Not found: {candidate} — skipping opening frame")

    # Step 4 — Script
    print()
    print("Step 4/5 — Script")

    if DEFAULT_SCRIPT.exists():
        print(f"  Default script found: {DEFAULT_SCRIPT.name}")
        print()
        print("  Options:")
        print("  [1] Use this script file (recommended)")
        print("  [2] Use a different file")
        print("  [3] Paste script inline")
        print("  [4] Skip — use section-based photo timing only")
        choice = input("  > ").strip()
    else:
        print("  No default script found.")
        print()
        print("  Options:")
        print("  [1] Point to a script file")
        print("  [2] Paste script inline")
        print("  [3] Skip — use section-based photo timing only")
        choice = input("  > ").strip()

    sections = {}
    if DEFAULT_SCRIPT.exists() and choice in ("", "1"):
        sections = parse_script(DEFAULT_SCRIPT)
        print(f"  Parsed {len(sections)} sections: {', '.join(sections.keys())}")
        for sec, text in sections.items():
            words = len(text.split())
            print(f"    {sec:16s}: {words} words")
    elif choice == "2" and DEFAULT_SCRIPT.exists():
        script_path = input("  Script file path: ").strip()
        sp = Path(script_path)
        if sp.exists():
            sections = parse_script(sp)
            print(f"  Parsed {len(sections)} sections")
        else:
            print(f"  [WARN] File not found: {sp} — using default sections")
            sections = default_sections()
    elif (choice == "1" and not DEFAULT_SCRIPT.exists()) or choice == "2" and not DEFAULT_SCRIPT.exists():
        script_path = input("  Script file path: ").strip()
        sp = Path(script_path)
        if sp.exists():
            sections = parse_script(sp)
            print(f"  Parsed {len(sections)} sections")
        else:
            print(f"  [WARN] File not found: {sp} — using default sections")
            sections = default_sections()
    elif (choice == "3" and DEFAULT_SCRIPT.exists()) or (choice == "2" and not DEFAULT_SCRIPT.exists()):
        sections = parse_inline_script()
        if not sections:
            print("  [WARN] No sections parsed — using default sections")
            sections = default_sections()
        else:
            print(f"  Parsed {len(sections)} sections")
    else:
        sections = default_sections()
        print("  Using built-in section timing.")

    # Step 5 — Duration
    print()
    print("Step 5/5 — Target Duration")
    dur_str = input(f"  Target duration in seconds [{DEFAULT_DURATION} = 7 min]: ").strip()
    try:
        target_duration = int(dur_str) if dur_str else DEFAULT_DURATION
    except ValueError:
        target_duration = DEFAULT_DURATION
    print(f"  Target: {target_duration}s ({target_duration/60:.1f} min)")

    # Output path — inside project folder
    out_path = paths["video"]
    print()

    # Save script to project folder
    if sections:
        script_text = "\n\n".join(f"## {k}\n{v}" for k, v in sections.items())
        paths["script"].write_text(script_text, encoding="utf-8")

    # Build
    t0 = time.time()
    ok = build_video(photos, sections, match_name, out_path, target_duration,
                     opening_frame=opening_frame)
    elapsed = time.time() - t0

    if not ok:
        print("\n[FAILED] Video generation failed. See errors above.")
        return

    # Verify
    print("\n  Verifying output...")
    chk = check_video(out_path)
    if chk["ok"]:
        size_mb = chk["size_kb"] / 1024
        print(f"  ✓ PASS — {chk['duration']:.0f}s ({chk['duration']/60:.1f} min), "
              f"{size_mb:.1f} MB, {chk['codec']}/{chk['pix_fmt']}")
    else:
        print(f"  ✗ Issues: {', '.join(chk['issues'])}")

    # Save metadata
    import json as _json, datetime as _dt
    meta = {
        "match_name":      match_name,
        "target_duration": target_duration,
        "actual_duration": chk.get("duration"),
        "photos":          [str(p) for p in photos],
        "created_at":      _dt.datetime.now().isoformat(),
    }
    paths["metadata"].write_text(_json.dumps(meta, indent=2), encoding="utf-8")

    print(f"\n  Render time: {elapsed:.0f}s")
    print(f"  Project:     {paths['root']}")
    print(f"  Video:       {out_path}")
    subprocess.run(["open", str(out_path)])


# ── CLI mode ────────────────────────────────────────────────────────────────────

def run_cli(args):
    """Run in CLI mode with explicit arguments."""
    # Photos
    photo_dir = Path(args.photos)
    if not photo_dir.exists():
        print(f"[ERROR] Photos folder not found: {photo_dir}")
        sys.exit(1)

    photos = scan_photos(photo_dir)
    if not photos:
        print(f"[ERROR] No JPG/PNG photos found in: {photo_dir}")
        print(f"        Drop photos there and re-run.")
        sys.exit(1)

    print(f"  Photos: {len(photos)} found in {photo_dir}")

    # Script
    if args.script:
        script_path = Path(args.script)
        if not script_path.exists():
            print(f"[WARN] Script not found: {script_path} — using default sections")
            sections = default_sections()
        else:
            sections = parse_script(script_path)
            print(f"  Script: {len(sections)} sections from {script_path.name}")
    elif DEFAULT_SCRIPT.exists():
        sections = parse_script(DEFAULT_SCRIPT)
        print(f"  Script: {len(sections)} sections from {DEFAULT_SCRIPT.name} (default)")
    else:
        sections = default_sections()
        print("  Script: using built-in default sections")

    # Output path — use project folder unless --output explicitly given
    if args.output:
        out_path = Path(args.output)
    else:
        paths = init_project(args.match)
        out_path = paths["video"]
    target_duration = args.duration

    print(f"  Match: {args.match}")
    print(f"  Output: {out_path}")
    print(f"  Target: {target_duration}s ({target_duration/60:.1f} min)")

    opening_frame = getattr(args, "opening_frame", None)
    t0 = time.time()
    ok = build_video(photos, sections, args.match, out_path, target_duration,
                     opening_frame=opening_frame)
    elapsed = time.time() - t0

    if not ok:
        print("\n[FAILED] See errors above.")
        sys.exit(1)

    # Verify
    print("\n  Verifying output...")
    chk = check_video(out_path)
    if chk["ok"]:
        size_mb = chk["size_kb"] / 1024
        print(f"  ✓ {chk['duration']:.0f}s ({chk['duration']/60:.1f} min), "
              f"{size_mb:.1f} MB, {chk['codec']}/{chk['pix_fmt']}")
    else:
        print(f"  ✗ Issues: {', '.join(chk['issues'])}")

    print(f"  Render time: {elapsed:.0f}s")
    print(f"  Output: {out_path}")
    subprocess.run(["open", str(out_path)])


# ── Self-test ───────────────────────────────────────────────────────────────────

def run_self_test():
    """
    Self-test: generate synthetic photos, build a short video, verify quality.
    Tests the full pipeline without needing real photos.
    """
    print()
    print("=" * 44)
    print("  make_video.py — Self Test")
    print("=" * 44)

    tmp_dir = Path(tempfile.mkdtemp(prefix="make_video_test_"))
    sections = default_sections()
    match_name = "Self Test — Synthetic Photos"

    print("\n  Generating synthetic test photos...")
    photos = make_test_photos(tmp_dir, list(sections.keys()))
    print(f"  Generated {len(photos)} test photos")

    out_path = OUTPUT_DIR / "self_test_video.mp4"
    target_duration = 90  # Short test: 1.5 min

    print(f"\n  Building test video ({target_duration}s target)...")
    t0 = time.time()
    ok = build_video(photos, sections, match_name, out_path, target_duration)
    elapsed = time.time() - t0

    shutil.rmtree(tmp_dir, ignore_errors=True)

    if not ok:
        print("\n[SELF-TEST FAILED] Video generation failed.")
        sys.exit(1)

    print("\n  Verifying output...")
    chk = check_video(out_path)

    print()
    print("=" * 44)
    print("  Self-Test Results")
    print("=" * 44)

    if chk["ok"]:
        size_mb = chk["size_kb"] / 1024
        print(f"  ✓ PASS")
        print(f"  Duration : {chk['duration']:.0f}s ({chk['duration']/60:.1f} min)")
        print(f"  File size: {size_mb:.1f} MB")
        print(f"  Codec    : {chk['codec']} / {chk['pix_fmt']}")
        print(f"  Render   : {elapsed:.0f}s")
        print(f"  Output   : {out_path}")
        print()
        print("  Opening for visual check...")
        subprocess.run(["open", str(out_path)])
        print()
        print("  Self-test passed. The engine is working correctly.")
        print("  You can now run with your real photos:")
        print()
        print("    python make_video.py          # interactive wizard")
        print("    python make_video.py --help   # CLI options")
    else:
        print(f"  ✗ FAIL: {', '.join(chk['issues'])}")
        print(f"  Output: {out_path}")
        sys.exit(1)


# ── Entry point ─────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Cricket documentary video maker — Ken Burns effect on your photos",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python make_video.py                            # interactive wizard
  python make_video.py --self-test               # verify the engine works
  python make_video.py \\
    --match "Sehwag 309 Multan 2004" \\
    --photos footage/images/ \\
    --script input/Sehwag_309_Multan_2004_script.txt \\
    --output output/sehwag_video.mp4
        """
    )
    parser.add_argument("--match",     default=DEFAULT_MATCH,
                        help=f"Match label for title cards (default: '{DEFAULT_MATCH}')")
    parser.add_argument("--photos",    default=None,
                        help="Folder with JPG/PNG photos")
    parser.add_argument("--script",    default=None,
                        help="Script file with ## SECTION_NAME headers")
    parser.add_argument("--output",    default=None,
                        help=f"Output MP4 path (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--duration",  type=int, default=DEFAULT_DURATION,
                        help=f"Target video duration in seconds (default: {DEFAULT_DURATION} = 7 min)")
    parser.add_argument("--opening-frame", default=None, dest="opening_frame",
                        help="Photo shown before the HOOK title card (6s Ken Burns hero shot)")
    parser.add_argument("--self-test", action="store_true",
                        help="Run self-test with synthetic photos and verify output quality")

    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return

    # If no photos/script provided → interactive wizard
    if args.photos is None and args.script is None:
        run_wizard()
    else:
        run_cli(args)


if __name__ == "__main__":
    main()
