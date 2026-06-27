#!/usr/bin/env python3
"""
compare_approaches.py — Test 3 Ken Burns video approaches side-by-side

Generates synthetic test photos automatically if none provided.
All 3 outputs go to output/compare_{A,B,C}_*.mp4

Usage:
  python compare_approaches.py                              # auto test photos + default script
  python compare_approaches.py --photos footage/images/     # your photos
  python compare_approaches.py --script input/script.txt   # your script
  python compare_approaches.py --approaches A               # only run Approach A
"""

import argparse, json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BASE_DIR   = Path(__file__).parent
OUTPUT_DIR = BASE_DIR / "output"
VENDOR_DIR = BASE_DIR / "vendor"

# ── FFmpeg helpers ─────────────────────────────────────────────────────────────

def _ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe:
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"

def _ffprobe_exe() -> str:
    """ffprobe may not ship with imageio-ffmpeg — fall back to None if unavailable."""
    ff = Path(_ffmpeg_exe())
    probe = ff.parent / "ffprobe"
    if probe.exists():
        return str(probe)
    p = shutil.which("ffprobe")
    return p  # may be None

# ── Synthetic test photo generator ─────────────────────────────────────────────

SECTION_THEMES = {
    "HOOK":          ((8, 8, 35),    (215, 55, 55)),
    "CONTEXT":       ((8, 30, 12),   (46, 160, 70)),
    "MATCH_ACTION":  ((8, 12, 38),   (50, 120, 220)),
    "RECORD_MOMENT": ((38, 26, 5),   (230, 175, 30)),
    "LEGACY":        ((10, 8, 40),   (80, 160, 255)),
    "OUTRO":         ((25, 8, 8),    (220, 100, 30)),
}

def _load_font(size: int):
    for path in [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
    ]:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()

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

        # Diagonal texture lines (give the Ken Burns effect something to move over)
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

    print(f"  Generated {len(photos)} synthetic test photos")
    return photos

# ── Script parsing ──────────────────────────────────────────────────────────────

def parse_script(path: Path) -> dict:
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
    return {
        "HOOK":          "Yaar, 2004 ka Multan Test. Ek aisa match jo cricket history mein hamesha yaad rahega.",
        "CONTEXT":       "Pakistan ka ghar. India ka daura. Sehwag batting pe aaye aur kuch aisa hua jo sab ne dekha.",
        "MATCH_ACTION":  "Ball ke baad ball, Sehwag ne maraa. Har shot ne crowd ko pagal kar diya. Koi nahi ruka.",
        "RECORD_MOMENT": "309 runs. Ek innings mein. Ek aadmi ne puri cricket ki duniya badal di.",
        "LEGACY":        "Aaj bhi log Sehwag ka naam sun ke jal jatey hain. Woh din hamesha yaad rahega.",
        "OUTRO":         "Subscribe karo aur comment mein batao — aapka favourite Sehwag innings kaunsi hai?",
    }

# ── Video quality check ─────────────────────────────────────────────────────────

def check_video(path: Path) -> dict:
    """Verify output video using ffprobe (if available) or ffmpeg -i fallback."""
    if not path.exists() or path.stat().st_size == 0:
        return {"ok": False, "issues": ["file not found or empty"]}

    size = path.stat().st_size
    issues = []

    probe = _ffprobe_exe()
    if probe:
        # ffprobe path: full JSON output
        result = subprocess.run(
            [probe, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
                video_stream = next(
                    (s for s in data.get("streams", []) if s.get("codec_type") == "video"), None
                )
                if not video_stream:
                    issues.append("no video stream")
                else:
                    pix_fmt = video_stream.get("pix_fmt", "")
                    if pix_fmt == "yuva420p":
                        issues.append("yuva420p pixel format (black screen!)")
                fmt      = data.get("format", {})
                duration = float(fmt.get("duration", 0))
                codec    = video_stream.get("codec_name", "?") if video_stream else "?"
                pix_fmt  = video_stream.get("pix_fmt", "?") if video_stream else "?"
            except (json.JSONDecodeError, Exception):
                duration, codec, pix_fmt = 0.0, "?", "?"
        else:
            duration, codec, pix_fmt = 0.0, "?", "?"
    else:
        # Fallback: parse `ffmpeg -i` stderr output
        result = subprocess.run(
            [_ffmpeg_exe(), "-i", str(path)],
            capture_output=True, text=True
        )
        stderr  = result.stderr
        codec   = "h264" if "h264" in stderr else ("hevc" if "hevc" in stderr else "?")
        pix_fmt = "yuva420p" if "yuva420p" in stderr else \
                  ("yuv420p" if "yuv420p" in stderr else "?")
        duration = 0.0
        import re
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

# ══════════════════════════════════════════════════════════════════════════════
# APPROACH A — FFmpeg zoompan + xfade
# ══════════════════════════════════════════════════════════════════════════════

# 6 Ken Burns variant templates — use .format(d=n_frames) before passing to FFmpeg
# Note: 'd' is NOT a valid expression variable in FFmpeg's zoompan context;
#       substitute the literal frame count via Python's .format().
# z: zoom level per frame  |  x,y: top-left of crop window in source
# ow=1280, oh=720 (hardcoded to avoid ow/oh variable availability issues)
KB_VARIANTS_A = [
    # zoom-in, center
    ("1+0.15*on/{d}",                     "iw/2-640/zoom",             "ih/2-360/zoom",             "zoom-in center"),
    # zoom-out, center
    ("max(1.15-0.15*on/{d},1)",           "iw/2-640/zoom",             "ih/2-360/zoom",             "zoom-out center"),
    # zoom-in, pan right (x: left edge → right edge)
    ("1+0.12*on/{d}",                     "(iw-1280/zoom)*on/{d}",     "ih/2-360/zoom",             "zoom-in pan-right"),
    # zoom-in, pan left
    ("1+0.12*on/{d}",                     "(iw-1280/zoom)*(1-on/{d})", "ih/2-360/zoom",             "zoom-in pan-left"),
    # zoom-in, pan down
    ("1+0.12*on/{d}",                     "iw/2-640/zoom",             "(ih-720/zoom)*on/{d}",      "zoom-in pan-down"),
    # zoom-in, pan up
    ("1+0.12*on/{d}",                     "iw/2-640/zoom",             "(ih-720/zoom)*(1-on/{d})",  "zoom-in pan-up"),
]

def _title_card_png(section_name: str, match_name: str, out_path: Path):
    """Render title card PNG via PIL."""
    W, H = 1280, 720
    bg = (13, 13, 43)
    accent_map = {
        "HOOK": (215, 55, 55), "CONTEXT": (46, 160, 70),
        "MATCH_ACTION": (50, 120, 220), "RECORD_MOMENT": (230, 175, 30),
        "LEGACY": (80, 160, 255), "OUTRO": (220, 100, 30),
    }
    accent = accent_map.get(section_name, (100, 100, 200))

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        r = int(bg[0] + (accent[0] - bg[0]) * t * 0.18)
        g = int(bg[1] + (accent[1] - bg[1]) * t * 0.18)
        b = int(bg[2] + (accent[2] - bg[2]) * t * 0.18)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    draw.rectangle([0, 0, W, 8], fill=accent)
    draw.rectangle([0, H - 8, W, H], fill=accent)
    draw.rectangle([0, 0, 10, H], fill=accent)

    f_big = _load_font(100)
    f_sm  = _load_font(30)
    try:
        draw.text((W // 2, H // 2 - 10), section_name.replace("_", " "),
                  font=f_big, fill="white", anchor="mm",
                  stroke_width=3, stroke_fill="black")
        draw.text((W // 2, H // 2 + 80), match_name.upper(),
                  font=f_sm, fill="#AAAAAA", anchor="mm")
    except TypeError:
        draw.text((100, H // 2 - 60), section_name.replace("_", " "),
                  font=f_big, fill="white")
    img.save(out_path, "PNG")

def _static_to_mp4(img_path: Path, duration: float, out_path: Path) -> bool:
    """Freeze a PNG into a fixed-duration MP4."""
    ff = _ffmpeg_exe()
    cmd = [
        ff, "-y", "-loop", "1", "-t", str(duration), "-i", str(img_path),
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
               "pad=1280:720:(ow-iw)/2:(oh-ih)/2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
        "-r", "25", str(out_path),
    ]
    r = subprocess.run(cmd, capture_output=True)
    return r.returncode == 0

def _ken_burns_ffmpeg(img_path: Path, duration: float, kb_var: int, out_path: Path) -> bool:
    """Generate one Ken Burns segment via FFmpeg zoompan."""
    ff = _ffmpeg_exe()
    z_tmpl, x_tmpl, y_tmpl, label = KB_VARIANTS_A[kb_var % len(KB_VARIANTS_A)]
    n_frames = max(1, int(duration * 25))

    # Substitute literal frame count — 'd' is not a valid zoompan expression variable
    z = z_tmpl.format(d=n_frames)
    x = x_tmpl.format(d=n_frames)
    y = y_tmpl.format(d=n_frames)

    # Scale source to 1536×864 (20% larger than 1280×720) for zoom headroom
    vf = (
        f"scale=1536:864:force_original_aspect_ratio=increase,"
        f"crop=1536:864,"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={n_frames}:s=1280x720:fps=25"
    )
    cmd = [
        ff, "-y", "-loop", "1", "-t", f"{duration + 0.5}",
        "-i", str(img_path),
        "-vf", vf,
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
        "-t", str(duration),
        str(out_path),
    ]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        print(f"      [WARN] zoompan failed ({label}): "
              f"{r.stderr[-300:].decode(errors='replace')}")
    return r.returncode == 0

def _xfade_concat(segment_paths: list, durations: list, out_path: Path, fade_dur: float = 0.8) -> bool:
    """Concatenate segments with crossfade via FFmpeg xfade filter."""
    ff  = _ffmpeg_exe()
    n   = len(segment_paths)
    if n == 0:
        return False
    if n == 1:
        shutil.copy(segment_paths[0], out_path)
        return True

    # Build -i inputs
    inputs = []
    for p in segment_paths:
        inputs += ["-i", str(p)]

    # Build chained xfade filter: [prev][next]xfade=...[tmp_i]
    parts = []
    cumulative = 0.0
    prev_label = "[0:v]"
    for i in range(n - 1):
        cumulative += durations[i]
        offset = max(0.0, cumulative - fade_dur * (i + 1))
        next_label = f"[{i + 1}:v]"
        out_label  = "[vout]" if i == n - 2 else f"[tmp{i}]"
        parts.append(
            f"{prev_label}{next_label}"
            f"xfade=transition=fade:duration={fade_dur:.2f}:offset={offset:.3f}"
            f"{out_label}"
        )
        prev_label = out_label

    cmd = [ff, "-y"] + inputs + [
        "-filter_complex", ";".join(parts),
        "-map", "[vout]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
        str(out_path),
    ]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        print(f"    [ERROR] xfade: {r.stderr[-500:].decode(errors='replace')}")
    return r.returncode == 0

def _assign_photos(photos: list, sections: dict, min_per_sec: int = 1, max_per_sec: int = 3) -> dict:
    """Assign photos to sections proportionally by word count."""
    total_words = max(sum(len(v.split()) for v in sections.values()), 1)
    n_photos    = len(photos)
    assignment  = {}
    photo_idx   = 0
    for sec_name, sec_text in sections.items():
        if not sec_text.strip():
            assignment[sec_name] = []
            continue
        words = len(sec_text.split())
        n = max(min_per_sec, min(max_per_sec, round(n_photos * words / total_words)))
        assigned = []
        for _ in range(n):
            assigned.append(photos[photo_idx % n_photos])
            photo_idx += 1
        assignment[sec_name] = assigned
    return assignment

def run_approach_a(photos: list, sections: dict, match_name: str,
                   out_dir: Path, tmp_dir: Path) -> Path:
    print("\n  ── Approach A: FFmpeg zoompan + xfade ──")
    tmp_a = tmp_dir / "A"
    tmp_a.mkdir(exist_ok=True)

    TITLE_DUR = 2.5
    PHOTO_DUR = 12.0
    assignment = _assign_photos(photos, sections)

    segs, durs = [], []
    kb_counter = 0

    for i, (sec_name, sec_photos) in enumerate(assignment.items()):
        # Title card
        title_png = tmp_a / f"title_{i:02d}.png"
        _title_card_png(sec_name, match_name, title_png)
        title_mp4 = tmp_a / f"title_{i:02d}.mp4"
        if _static_to_mp4(title_png, TITLE_DUR, title_mp4):
            segs.append(title_mp4); durs.append(TITLE_DUR)

        # Ken Burns photos
        for j, photo in enumerate(sec_photos):
            seg_mp4 = tmp_a / f"seg_{i:02d}_{j:02d}.mp4"
            print(f"    [{sec_name}] photo {j + 1}/{len(sec_photos)}: "
                  f"{KB_VARIANTS_A[kb_counter % len(KB_VARIANTS_A)][3]}")
            if _ken_burns_ffmpeg(photo, PHOTO_DUR, kb_counter, seg_mp4):
                segs.append(seg_mp4); durs.append(PHOTO_DUR)
            kb_counter += 1

    out_path = out_dir / "compare_A_ffmpeg.mp4"
    if _xfade_concat(segs, durs, out_path):
        print(f"    ✓ Approach A → {out_path.name}")
        return out_path
    print("    ✗ Approach A concat failed")
    return None

# ══════════════════════════════════════════════════════════════════════════════
# APPROACH B — kburns-slideshow (Python/FFmpeg wrapper)
# ══════════════════════════════════════════════════════════════════════════════

KBURNS_DIR = VENDOR_DIR / "kburns-slideshow"

def _setup_kburns() -> bool:
    if KBURNS_DIR.exists() and (KBURNS_DIR / "kbvs-cli.py").exists():
        return True
    VENDOR_DIR.mkdir(exist_ok=True)
    print("  Cloning kburns-slideshow...")
    r = subprocess.run(
        ["git", "clone", "--depth=1",
         "https://github.com/Trekky12/kburns-slideshow.git",
         str(KBURNS_DIR)],
        capture_output=True, text=True
    )
    if r.returncode != 0:
        print(f"  [ERROR] git clone failed: {r.stderr}")
        return False
    req = KBURNS_DIR / "requirements.txt"
    if req.exists():
        print("  Installing kburns-slideshow deps...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-r", str(req)],
            capture_output=True
        )
    return (KBURNS_DIR / "kbvs-cli.py").exists()

def run_approach_b(photos: list, sections: dict, match_name: str,
                   out_dir: Path, tmp_dir: Path) -> Path:
    print("\n  ── Approach B: kburns-slideshow ──")
    if not _setup_kburns():
        print("  [SKIP] kburns-slideshow unavailable")
        return None

    # Patch config.json to use our bundled ffmpeg (kburns defaults to ffmpeg.exe)
    config_path = KBURNS_DIR / "config.json"
    with open(config_path) as f:
        cfg = json.load(f)
    cfg["ffmpeg"] = _ffmpeg_exe()
    with open(config_path, "w") as f:
        json.dump(cfg, f, indent=2)

    cli = KBURNS_DIR / "kbvs-cli.py"
    out_path = out_dir / "compare_B_kburns.mp4"
    photo_args = [str(p) for p in photos]

    cmd = [
        sys.executable, str(cli), str(out_path),
        "-i", *photo_args,
        "-S", "1280x720",
        "-fps", "25",
        "-sd", "12",
        "-fd", "1",
        "-zr", "0.1",
        "-y",
    ]
    print(f"  Running kburns-slideshow with {len(photo_args)} photos ...")
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(KBURNS_DIR))
    if r.returncode != 0:
        print(f"  [ERROR] kburns-slideshow: {r.stderr[-600:]}")
        return None
    if not out_path.exists():
        print("  [ERROR] output file not created")
        return None
    print(f"  ✓ Approach B → {out_path.name}")
    return out_path

# ══════════════════════════════════════════════════════════════════════════════
# APPROACH C — Improved MoviePy (cubic ease-in-out)
# ══════════════════════════════════════════════════════════════════════════════

def _kb_moviepy(img_path: Path, duration: float, kb_var: int):
    """Ken Burns clip with cubic ease-in-out (smoother than linear)."""
    from PIL import Image as _PIL_Image
    import numpy as np
    try:
        from moviepy import ImageSequenceClip
    except ImportError:
        from moviepy.editor import ImageSequenceClip

    SOURCE_W, SOURCE_H = 1536, 864
    OUT_W, OUT_H       = 1280, 720

    zoom_configs = [
        (1.0,  1.15,  0,  0),   # zoom-in center
        (1.15, 1.0,   0,  0),   # zoom-out center
        (1.0,  1.12,  1,  0),   # zoom-in pan-right
        (1.0,  1.12, -1,  0),   # zoom-in pan-left
        (1.0,  1.12,  0,  1),   # zoom-in pan-down
        (1.0,  1.12,  0, -1),   # zoom-in pan-up
    ]
    zoom_start, zoom_end, pan_x, pan_y = zoom_configs[kb_var % len(zoom_configs)]

    img = _PIL_Image.open(img_path).convert("RGB")
    img_ratio = img.width / img.height
    src_ratio  = SOURCE_W / SOURCE_H
    if img_ratio > src_ratio:
        new_h = SOURCE_H;  new_w = int(SOURCE_H * img_ratio)
    else:
        new_w = SOURCE_W;  new_h = int(SOURCE_W / img_ratio)
    img = img.resize((new_w, new_h), _PIL_Image.LANCZOS)
    x0  = (new_w - SOURCE_W) // 2
    y0  = (new_h - SOURCE_H) // 2
    img = img.crop((x0, y0, x0 + SOURCE_W, y0 + SOURCE_H))

    fps      = 25
    n_frames = max(1, int(duration * fps))
    frames   = []

    for i in range(n_frames):
        t_lin = i / max(n_frames - 1, 1)
        # Cubic ease-in-out: slow start, constant middle, slow end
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
        frames.append(np.array(frame))

    return ImageSequenceClip(frames, fps=fps)

def _title_clip_moviepy(section_name: str, match_name: str, duration: float = 2.5):
    import numpy as np
    try:
        from moviepy import ImageClip
    except ImportError:
        from moviepy.editor import ImageClip

    W, H   = 1280, 720
    bg     = (13, 13, 43)
    accent_map = {
        "HOOK": (215, 55, 55), "CONTEXT": (46, 160, 70),
        "MATCH_ACTION": (50, 120, 220), "RECORD_MOMENT": (230, 175, 30),
        "LEGACY": (80, 160, 255), "OUTRO": (220, 100, 30),
    }
    accent = accent_map.get(section_name, (100, 100, 200))

    img  = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        r = int(bg[0] + (accent[0] - bg[0]) * t * 0.18)
        g = int(bg[1] + (accent[1] - bg[1]) * t * 0.18)
        b = int(bg[2] + (accent[2] - bg[2]) * t * 0.18)
        draw.line([(0, y), (W, y)], fill=(r, g, b))
    draw.rectangle([0, 0, W, 8], fill=accent)
    draw.rectangle([0, H - 8, W, H], fill=accent)
    draw.rectangle([0, 0, 10, H], fill=accent)

    f_big = _load_font(100)
    f_sm  = _load_font(30)
    try:
        draw.text((W // 2, H // 2 - 10), section_name.replace("_", " "),
                  font=f_big, fill="white", anchor="mm",
                  stroke_width=3, stroke_fill="black")
        draw.text((W // 2, H // 2 + 80), match_name.upper(),
                  font=f_sm, fill="#AAAAAA", anchor="mm")
    except TypeError:
        draw.text((80, H // 2 - 60), section_name.replace("_", " "),
                  font=f_big, fill="white")
    return ImageClip(np.array(img)).with_duration(duration)

def run_approach_c(photos: list, sections: dict, match_name: str,
                   out_dir: Path, tmp_dir: Path) -> Path:
    print("\n  ── Approach C: Improved MoviePy (cubic ease) ──")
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
        print("  [SKIP] moviepy not installed")
        return None

    assignment = _assign_photos(photos, sections)
    PHOTO_DUR  = 12.0
    all_clips  = []
    kb_counter = 0

    for i, (sec_name, sec_photos) in enumerate(assignment.items()):
        title = _title_clip_moviepy(sec_name, match_name, 2.5)
        try:
            title = _fi(title, 0.4); title = _fo(title, 0.4)
        except Exception:
            pass
        all_clips.append(title)

        for j, photo in enumerate(sec_photos):
            print(f"    [{sec_name}] photo {j + 1}/{len(sec_photos)} "
                  f"(cubic ease variant {kb_counter % 6})")
            clip = _kb_moviepy(photo, PHOTO_DUR, kb_counter)
            if clip is not None:
                try:
                    clip = _fi(clip, 0.4); clip = _fo(clip, 0.4)
                except Exception:
                    pass
                all_clips.append(clip)
            kb_counter += 1

    if not all_clips:
        print("  [ERROR] No clips generated")
        return None

    out_path = out_dir / "compare_C_moviepy.mp4"
    video = concatenate_videoclips(all_clips, method="compose")
    video.write_videofile(
        str(out_path), codec="libx264", audio_codec="aac",
        fps=25, preset="fast", logger=None,
        ffmpeg_params=["-pix_fmt", "yuv420p"],
    )
    video.close()
    print(f"  ✓ Approach C → {out_path.name}")
    return out_path

# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Compare 3 Ken Burns video approaches side-by-side"
    )
    parser.add_argument("--match",     default="Sehwag 309 Multan 2004",
                        help="Match label shown in title cards")
    parser.add_argument("--photos",    default=None,
                        help="Folder with JPG/PNG photos (default: auto-generate test photos)")
    parser.add_argument("--script",    default=None,
                        help="Script file with ## SECTION_NAME headers")
    parser.add_argument("--approaches", default="ABC",
                        help="Which approaches to run: any combo of A, B, C (default: ABC)")
    args = parser.parse_args()

    OUTPUT_DIR.mkdir(exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="cricket_compare_"))

    print(f"\n{'=' * 60}")
    print(f"  Cricket Video — Ken Burns Approach Comparison")
    print(f"  Match: {args.match}")
    print(f"  Approaches: {args.approaches.upper()}")
    print(f"{'=' * 60}")

    # ── Load photos ──
    if args.photos:
        photo_dir = Path(args.photos)
        photos = sorted(photo_dir.glob("*.jpg")) + sorted(photo_dir.glob("*.png"))
        photos = sorted(set(photos), key=lambda p: p.name)

    if not args.photos or not photos:
        if args.photos:
            print(f"\n  No photos found in {args.photos}")
        print("  Auto-generating synthetic test photos...")
        photos = make_test_photos(
            tmp_dir,
            ["HOOK", "CONTEXT", "MATCH_ACTION", "RECORD_MOMENT", "LEGACY", "OUTRO"]
        )
    else:
        print(f"\n  Found {len(photos)} photos: "
              f"{', '.join(p.name for p in photos[:4])}"
              f"{'...' if len(photos) > 4 else ''}")

    # ── Load script ──
    if args.script and Path(args.script).exists():
        sections = parse_script(Path(args.script))
        print(f"  Parsed {len(sections)} script sections: {list(sections.keys())}")
    else:
        sections = default_sections()
        print("  Using built-in default script sections")

    approaches = args.approaches.upper()
    results    = {}

    # ── Run approaches ──
    if "A" in approaches:
        t0   = time.time()
        path = run_approach_a(photos, sections, args.match, OUTPUT_DIR, tmp_dir)
        elapsed = time.time() - t0
        if path:
            results["A — FFmpeg zoompan"] = {"path": path, "time": elapsed,
                                              "check": check_video(path)}

    if "B" in approaches:
        t0   = time.time()
        path = run_approach_b(photos, sections, args.match, OUTPUT_DIR, tmp_dir)
        elapsed = time.time() - t0
        if path:
            results["B — kburns-slideshow"] = {"path": path, "time": elapsed,
                                                "check": check_video(path)}

    if "C" in approaches:
        t0   = time.time()
        path = run_approach_c(photos, sections, args.match, OUTPUT_DIR, tmp_dir)
        elapsed = time.time() - t0
        if path:
            results["C — MoviePy cubic"] = {"path": path, "time": elapsed,
                                             "check": check_video(path)}

    # ── Results summary ──
    print(f"\n{'=' * 60}")
    print("  RESULTS")
    print(f"{'=' * 60}")

    any_issues = False
    for name, r in results.items():
        chk    = r["check"]
        status = "✓ PASS" if chk["ok"] else f"✗ ISSUES: {', '.join(chk['issues'])}"
        print(f"\n  [{name}]")
        print(f"    Status  : {status}")
        print(f"    Time    : {r['time']:.0f}s")
        print(f"    Duration: {chk.get('duration', 0):.0f}s")
        print(f"    File    : {chk.get('size_kb', 0)} KB")
        print(f"    Codec   : {chk.get('codec', '?')} / {chk.get('pix_fmt', '?')}")
        print(f"    Path    : {r['path']}")
        if not chk["ok"]:
            any_issues = True

    if any_issues:
        print("\n  ⚠ Some approaches have issues — check output above")
    else:
        print(f"\n  All {len(results)} approach(es) passed quality checks ✓")

    # ── Open passing videos for visual comparison ──
    passing = [r for r in results.values() if r["check"]["ok"]]
    if passing:
        print(f"\n  Opening {len(passing)} video(s) for comparison...")
        for r in passing:
            subprocess.run(["open", str(r["path"])])
            time.sleep(1.5)
        print("\n  Watch all videos and pick your favourite approach.")
        print("  Then let me know and I'll build make_video.py with that engine.")
    else:
        print("\n  No passing videos to open — see errors above.")

    shutil.rmtree(tmp_dir, ignore_errors=True)

if __name__ == "__main__":
    main()
