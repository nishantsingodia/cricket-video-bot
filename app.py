#!/usr/bin/env python3
"""
app.py — Cricket Video Bot  ·  Gradio Web UI
Run: python app.py  →  opens http://localhost:7860
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

# ── Patch gradio_client bug: get_type() crashes when schema is bool ───────────
# gradio_client/utils.py get_type() does `if "const" in schema` which fails
# when schema is True/False (JSON Schema additionalProperties: true pattern).
try:
    import gradio_client.utils as _gcu

    _orig_get_type = _gcu.get_type

    def _patched_get_type(schema):
        if not isinstance(schema, dict):
            return {}
        return _orig_get_type(schema)

    _gcu.get_type = _patched_get_type

    _orig_j2p = _gcu._json_schema_to_python_type

    def _patched_j2p(schema, defs=None):
        if not isinstance(schema, dict):
            return "any"
        return _orig_j2p(schema, defs)

    _gcu._json_schema_to_python_type = _patched_j2p
except Exception:
    pass

import gradio as gr

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")
os.environ.setdefault("MAGICK_HOME", "/opt/homebrew")
sys.path.insert(0, str(BASE_DIR))

from make_video import build_video, scan_photos, init_project, parse_script
from main import (
    generate_script,
    generate_voiceover,
    burn_subtitles,
    scrape_match_data,
    parse_script_sections,
    _fallback_photo_queries,
    _auto_download_photos,
    _safe,
)

DEFAULT_MATCH = "Sehwag 309 Multan 2004"
DEFAULT_URL   = ("https://www.espncricinfo.com/series/india-in-pakistan-2003-04-53556/"
                 "pakistan-vs-india-1st-test-65082/full-scorecard")


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _init(match_name):
    """Init project and return (paths, photos, script_text)."""
    paths  = init_project(match_name)
    photos = scan_photos(paths["photos"])
    script_text = (paths["script"].read_text(encoding="utf-8")
                   if paths["script"].exists() else "")
    return paths, photos, script_text


def _current_voiceover(paths):
    """Return (status_str, audio_path_or_None) for the project's cached voiceover."""
    existing = sorted(paths["audio"].glob("*.mp3")) + sorted(paths["audio"].glob("*.wav"))
    if existing:
        f = existing[0]
        sz = f.stat().st_size // 1024
        return f"✓ {f.name}  ({sz} KB)", str(f)
    return "No voiceover yet — generate or upload one.", None


def _project_status(match_name):
    """Return a multi-line status summary for the given project."""
    paths, photos, script_text = _init(match_name)
    vo_status, _ = _current_voiceover(paths)
    has_vo = "No voiceover" not in vo_status
    lines = [
        f"Project:   {_safe(match_name)}",
        f"Photos:    {len(photos)} file(s)",
        f"Script:    {'✓ ready' if script_text else '— not yet generated'}",
        f"Voiceover: {'✓ ready' if has_vo else '— not yet generated'}",
        f"Video:     {'✓ ready' if paths['video'].exists() else '— not yet built'}",
    ]
    return "\n".join(lines)


def _projects_rows():
    projects_dir = BASE_DIR / "projects"
    if not projects_dir.exists():
        return [["No projects yet", 0, "—", "—"]]
    rows = []
    for p in sorted(projects_dir.iterdir()):
        if not p.is_dir():
            continue
        photos = (list((p / "photos").glob("*.jpg")) +
                  list((p / "photos").glob("*.JPG")) +
                  list((p / "photos").glob("*.png")))
        rows.append([
            p.name,
            len(photos),
            "✓" if (p / "video.mp4").exists() else "—",
            "✓" if (p / "thumbnail.jpg").exists() else "—",
        ])
    return rows or [["No projects yet", 0, "—", "—"]]


# ─────────────────────────────────────────────────────────────────────────────
# Event handlers
# ─────────────────────────────────────────────────────────────────────────────

# ── ① Script ──────────────────────────────────────────────────────────────────

def ev_generate(match_name, url, extra, feedback, target_len, session_json):
    """Generate (or regenerate) a script via Claude API."""
    session = json.loads(session_json) if session_json else {}
    if not match_name.strip():
        return session_json, "Enter a match name first.", ""

    match_data = {}
    if url.strip():
        try:
            match_data = scrape_match_data(url.strip(), match_name)
        except Exception:
            pass

    combined_feedback = "\n\n".join(p for p in [extra.strip(), feedback.strip()] if p)

    # Parse target minutes from radio value ("5 min" → 5)
    target_minutes = int(target_len.replace(" min", "").strip())

    try:
        script_text, photo_queries = generate_script(
            match_data, match_name,
            feedback=combined_feedback,
            target_minutes=target_minutes)
    except Exception as e:
        return session_json, f"Error: {e}", ""

    paths = init_project(match_name)
    paths["script"].write_text(script_text, encoding="utf-8")

    session["match_name"]    = match_name
    session["photo_queries"] = photo_queries
    wc = len(script_text.split())
    chars = len(script_text)
    return (json.dumps(session),
            f"✓ Script generated — {wc} words, {chars} chars",
            script_text)


def ev_upload_script(file_obj, session_json):
    """Load a .txt file as the project script."""
    if file_obj is None:
        return session_json, "No file selected.", ""
    try:
        content = Path(file_obj.name).read_text(encoding="utf-8")
    except Exception as e:
        return session_json, f"Error reading file: {e}", ""

    session = json.loads(session_json) if session_json else {}
    match_name = session.get("match_name", DEFAULT_MATCH)
    paths = init_project(match_name)
    paths["script"].write_text(content, encoding="utf-8")
    wc = len(content.split())
    return session_json, f"✓ Script loaded — {wc} words", content


def ev_approve(script_text, session_json):
    session = json.loads(session_json) if session_json else {}
    match_name = session.get("match_name", DEFAULT_MATCH)
    paths = init_project(match_name)
    paths["script"].write_text(script_text, encoding="utf-8")
    wc = len(script_text.split())
    return f"✓ Script approved & saved — {wc} words"


# ── ② Photos ──────────────────────────────────────────────────────────────────

def ev_download_photos(session_json, n_per_section):
    session       = json.loads(session_json) if session_json else {}
    match_name    = session.get("match_name", DEFAULT_MATCH)
    photo_queries = session.get("photo_queries", {})
    paths         = init_project(match_name)
    photo_dir     = paths["photos"]

    if not photo_queries:
        script_text = (paths["script"].read_text(encoding="utf-8")
                       if paths["script"].exists() else "")
        sections    = parse_script_sections(script_text)
        photo_queries = _fallback_photo_queries(match_name, sections)

    n_dl = _auto_download_photos(photo_queries, photo_dir,
                                 n_per_section=int(n_per_section))
    try:
        subprocess.run(["open", str(photo_dir)])
    except Exception:
        pass

    photos = scan_photos(photo_dir)
    return (f"✓ Downloaded {n_dl} photos  ({len(photos)} total in project)\n\n"
            f"Finder is open — review, delete bad shots, add your own.")


def ev_upload_photos(files, session_json):
    """Copy uploaded images into the project photos folder."""
    if not files:
        return "No files selected."
    session = json.loads(session_json) if session_json else {}
    match_name = session.get("match_name", DEFAULT_MATCH)
    paths = init_project(match_name)
    n = 0
    for f in files:
        src = Path(f.name)
        dest = paths["photos"] / src.name
        shutil.copy2(str(src), str(dest))
        n += 1
    total = len(scan_photos(paths["photos"]))
    return f"✓ Uploaded {n} photo(s) — {total} total in project/photos/"


# ── ③ Voiceover ───────────────────────────────────────────────────────────────

def ev_generate_voiceover(session_json, el_voice):
    """Generate voiceover from the current approved script via ElevenLabs/TTS."""
    session = json.loads(session_json) if session_json else {}
    match_name = session.get("match_name", DEFAULT_MATCH)
    paths, _, script_text = _init(match_name)

    if not script_text:
        return "No script found — approve a script first (① Script tab).", None

    try:
        vo_path = generate_voiceover(
            script_text, match_name,
            elevenlabs_voice=el_voice.strip() or "pNInz6obpgDQGcFmaJgB")
        dest = paths["audio"] / vo_path.name
        if str(vo_path) != str(dest):
            shutil.move(str(vo_path), str(dest))
            vo_path = dest
        sz = vo_path.stat().st_size // 1024
        return f"✓ Generated: {vo_path.name}  ({sz} KB)", str(vo_path)
    except Exception as e:
        return f"Error generating voiceover: {e}", None


def ev_upload_voiceover(file_obj, session_json):
    """Copy an uploaded .wav or .mp3 into the project audio folder."""
    if file_obj is None:
        return "No file selected.", None
    session = json.loads(session_json) if session_json else {}
    match_name = session.get("match_name", DEFAULT_MATCH)
    paths = init_project(match_name)
    src  = Path(file_obj.name)
    dest = paths["audio"] / src.name
    shutil.copy2(str(src), str(dest))
    sz = dest.stat().st_size // 1024
    return f"✓ Uploaded: {dest.name}  ({sz} KB)", str(dest)


# ── ④ Build Video ─────────────────────────────────────────────────────────────

def ev_build(session_json, hero_filename):
    """Build the final video. Duration is auto-computed from voiceover length."""
    session    = json.loads(session_json) if session_json else {}
    match_name = session.get("match_name", DEFAULT_MATCH)
    paths, photos, script_text = _init(match_name)
    sections   = parse_script_sections(script_text)

    if not script_text:
        return "Approve a script first (① Script tab).", None, None

    # Voiceover — must be pre-generated or uploaded in § ③
    existing = sorted(paths["audio"].glob("*.mp3")) + sorted(paths["audio"].glob("*.wav"))
    if not existing:
        return ("No voiceover found.\n"
                "Use the ③ Voiceover tab to generate or upload one first."), None, None
    vo_path = existing[0]
    print(f"  Using voiceover: {vo_path.name}")

    # Auto-compute target duration from voiceover length
    target_dur = 480  # fallback: 8 min
    try:
        from moviepy import AudioFileClip
        target_dur = int(AudioFileClip(str(vo_path)).duration)
        print(f"  Voiceover duration: {target_dur}s ({target_dur // 60}m {target_dur % 60}s)")
    except Exception as e:
        print(f"  [WARN] Could not read voiceover duration: {e}")

    # Opening frame
    opening = None
    if hero_filename.strip():
        c = paths["photos"] / hero_filename.strip()
        if c.exists():
            opening = c

    # Build visual track + thumbnails
    ok = build_video(photos, sections, match_name, paths["video"],
                     target_duration=target_dur, opening_frame=opening)
    if not ok:
        return "Video build failed — check terminal.", None, None

    # Burn subtitles
    final = paths["video"]
    if vo_path and vo_path.exists():
        try:
            final = burn_subtitles(paths["video"], vo_path, match_name,
                                   script_sections=sections)
        except Exception as e:
            print(f"Subtitle error: {e}")

    thumb = str(paths["thumbnail"]) if paths["thumbnail"].exists() else None
    dur_str = f"{target_dur // 60}m {target_dur % 60}s"
    status = (f"✓ Done!  ({dur_str})\n"
              f"Project: {paths['root']}\n"
              f"Video:   {final}\n"
              f"Thumb:   {thumb or '—'}")
    return status, str(final), thumb


# ── Projects tab ──────────────────────────────────────────────────────────────

def ev_load_project(slug, session_json):
    session  = json.loads(session_json) if session_json else {}
    slug     = slug.strip()
    if not slug:
        return session_json, "Enter a project slug.", "", "No voiceover yet.", None
    proj_path = BASE_DIR / "projects" / slug
    if not proj_path.exists():
        return session_json, f"Not found: {slug}", "", "No voiceover yet.", None

    match_name = slug.replace("_", " ").title()
    script_file = proj_path / "script.txt"
    script_text = (script_file.read_text(encoding="utf-8")
                   if script_file.exists() else "")
    photos = scan_photos(proj_path / "photos")

    paths = init_project(match_name)
    vo_status, vo_audio = _current_voiceover(paths)

    session["match_name"]    = match_name
    session["photo_queries"] = {}
    return (json.dumps(session),
            f"✓ Loaded: {match_name}  ({len(photos)} photos, "
            f"{'script ready' if script_text else 'no script yet'})",
            script_text,
            vo_status,
            vo_audio)


# ─────────────────────────────────────────────────────────────────────────────
# UI
# ─────────────────────────────────────────────────────────────────────────────

def build_ui():
    # Pre-load the existing Sehwag project
    paths0, photos0, script0 = _init(DEFAULT_MATCH)
    vo_status0, vo_audio0 = _current_voiceover(paths0)
    proj_status0 = _project_status(DEFAULT_MATCH)
    init_session = json.dumps({
        "match_name":    DEFAULT_MATCH,
        "photo_queries": {},
    })

    with gr.Blocks(
        title="Cricket Video Bot",
        theme=gr.themes.Soft(primary_hue="orange"),
    ) as demo:

        gr.Markdown("# 🏏 Cricket Video Bot\n"
                    "Generate Hinglish cricket YouTube videos — script → voiceover → video.")

        # ── Persistent top bar ─────────────────────────────────────────────
        with gr.Row():
            with gr.Column(scale=3):
                match_box = gr.Textbox(
                    label="Match Name",
                    value=DEFAULT_MATCH,
                    placeholder="e.g. Kohli 183 Lahore 2008",
                    info="Used as the project folder name.")
                url_box = gr.Textbox(
                    label="Cricinfo URL (optional)",
                    value=DEFAULT_URL,
                    info="Scorecard + commentary scraped for richer script.")
            with gr.Column(scale=1):
                proj_status_box = gr.Textbox(
                    label="Project Status",
                    value=proj_status0,
                    interactive=False,
                    lines=5)

        # Session state stored as JSON string (avoids Gradio schema bool bug)
        session_box = gr.Textbox(
            value=init_session, visible=False, label="session")

        gr.Markdown("---")

        with gr.Tabs():

            # ── Tab ① Script ──────────────────────────────────────────────
            with gr.Tab("① Script"):
                gr.Markdown(
                    "Generate a Hinglish script via Claude, or upload your own `.txt` file.\n\n"
                    "**Acting cues** like `(excited)`, `(whisper)`, `(dramatic pause)` are "
                    "embedded automatically — ElevenLabs uses them to vary delivery.")

                with gr.Row():
                    target_len_radio = gr.Radio(
                        choices=["5 min", "7 min", "10 min"],
                        value="7 min",
                        label="Target length",
                        info="Sets the word-count target sent to Claude.")
                    extra_box = gr.Textbox(
                        label="Extra instructions for Claude (optional)",
                        placeholder='e.g. "Focus on the 299→300 moment, make it more emotional."',
                        lines=3, scale=2)

                feedback_box = gr.Textbox(
                    label="Feedback for regeneration (leave blank for a fresh script)",
                    placeholder='e.g. "Make the HOOK more intense. Cut the CONTEXT section shorter."',
                    lines=2)

                with gr.Row():
                    gen_btn   = gr.Button("Generate Script", variant="primary", scale=2)
                    regen_btn = gr.Button("Regenerate with Feedback", scale=2)

                gr.Markdown("*— OR upload your own script —*")

                with gr.Row():
                    script_file_upload = gr.File(
                        label="Upload script (.txt)",
                        file_types=[".txt"],
                        scale=3)
                    upload_script_btn = gr.Button(
                        "Load from File →", variant="secondary", scale=1)

                script_box = gr.Textbox(
                    label="Script  (editable — make changes directly before approving)",
                    lines=22, interactive=True, value=script0)

                with gr.Row():
                    approve_btn   = gr.Button("✓ Approve & Save Script", variant="secondary")
                    script_status = gr.Textbox(
                        label="Status", interactive=False, lines=1,
                        value="", scale=3)

            # ── Tab ② Photos ──────────────────────────────────────────────
            with gr.Tab("② Photos"):
                gr.Markdown(
                    "Auto-download match photos from the web, or upload your own.\n\n"
                    "*Generate the script first — photo search queries come from it.*")

                with gr.Row():
                    n_slider = gr.Slider(1, 5, step=1, value=3,
                                         label="Photos per section", scale=2)
                    dl_btn   = gr.Button("Auto-Download Photos",
                                         variant="primary", scale=1)

                gr.Markdown("*— OR upload your own photos —*")

                with gr.Row():
                    photos_upload = gr.File(
                        label="Upload photos (jpg / png)",
                        file_count="multiple",
                        file_types=[".jpg", ".jpeg", ".png", ".JPG", ".PNG"],
                        scale=3)
                    upload_photos_btn = gr.Button(
                        "Upload Photos →", variant="secondary", scale=1)

                photo_status = gr.Textbox(
                    label="Status", interactive=False, lines=3,
                    value=f"{len(photos0)} photo(s) in project — ready to build.")

            # ── Tab ③ Voiceover ───────────────────────────────────────────
            with gr.Tab("③ Voiceover"):
                gr.Markdown(
                    "Generate a voiceover from the approved script (ElevenLabs → XTTS fallback), "
                    "or upload your own `.wav` / `.mp3`.\n\n"
                    "The **video duration** is derived automatically from this audio file — "
                    "no manual duration setting needed.")

                with gr.Row():
                    vo_voice_box = gr.Textbox(
                        label="ElevenLabs Voice ID",
                        value="pNInz6obpgDQGcFmaJgB",
                        info="Default: Adam. Find IDs at elevenlabs.io/voice-library.",
                        scale=3)
                    gen_vo_btn = gr.Button(
                        "Generate Voiceover", variant="primary", scale=1)

                gr.Markdown("*— OR upload your own voiceover —*")

                with gr.Row():
                    vo_file_upload = gr.File(
                        label="Upload voiceover (.wav or .mp3)",
                        file_types=[".wav", ".mp3"],
                        scale=3)
                    upload_vo_btn = gr.Button(
                        "Use This File →", variant="secondary", scale=1)

                vo_status_box = gr.Textbox(
                    label="Status", interactive=False, lines=1,
                    value=vo_status0)

                vo_audio_player = gr.Audio(
                    label="Preview Voiceover",
                    value=vo_audio0,
                    interactive=False)

            # ── Tab ④ Build ───────────────────────────────────────────────
            with gr.Tab("④ Build Video"):
                gr.Markdown(
                    "Build the final video. The duration is automatically matched to the "
                    "voiceover length — just make sure ①②③ are complete first.")

                hero_box = gr.Textbox(
                    label="Opening hero frame (optional) — plays 6 s before the first section",
                    placeholder="Filename from project/photos/, e.g. 01.jpg",
                    lines=1)

                build_btn    = gr.Button("🎬 Build Video", variant="primary", size="lg")
                build_status = gr.Textbox(
                    label="Build Status", lines=5, interactive=False)

                with gr.Row():
                    video_out = gr.Video(label="Output Video",   interactive=False)
                    thumb_out = gr.Image(label="Thumbnail",      interactive=False)

            # ── Tab Projects ──────────────────────────────────────────────
            with gr.Tab("📁 Projects"):
                gr.Markdown("### Your Projects")
                refresh_btn = gr.Button("↻ Refresh")
                projects_df = gr.Dataframe(
                    headers=["Slug", "Photos", "Video", "Thumbnail"],
                    datatype=["str", "number", "str", "str"],
                    value=_projects_rows(),
                    interactive=False,
                )
                gr.Markdown("Copy a **Slug** above, paste below, then Load:")
                with gr.Row():
                    load_slug = gr.Textbox(
                        label="Project Slug",
                        placeholder="sehwag_309_multan_2004")
                    load_btn  = gr.Button("Load Project →", variant="secondary")
                load_status = gr.Textbox(
                    label="Load Status", interactive=False, lines=2)

        # ── Event wiring ──────────────────────────────────────────────────

        # Script — AI generate / regenerate
        gen_btn.click(
            fn=ev_generate,
            inputs=[match_box, url_box, extra_box, feedback_box,
                    target_len_radio, session_box],
            outputs=[session_box, script_status, script_box],
        )
        regen_btn.click(
            fn=ev_generate,
            inputs=[match_box, url_box, extra_box, feedback_box,
                    target_len_radio, session_box],
            outputs=[session_box, script_status, script_box],
        )
        # Script — upload file
        upload_script_btn.click(
            fn=ev_upload_script,
            inputs=[script_file_upload, session_box],
            outputs=[session_box, script_status, script_box],
        )
        # Script — approve/save
        approve_btn.click(
            fn=ev_approve,
            inputs=[script_box, session_box],
            outputs=[script_status],
        )

        # Photos — auto-download
        dl_btn.click(
            fn=ev_download_photos,
            inputs=[session_box, n_slider],
            outputs=[photo_status],
        )
        # Photos — upload
        upload_photos_btn.click(
            fn=ev_upload_photos,
            inputs=[photos_upload, session_box],
            outputs=[photo_status],
        )

        # Voiceover — generate
        gen_vo_btn.click(
            fn=ev_generate_voiceover,
            inputs=[session_box, vo_voice_box],
            outputs=[vo_status_box, vo_audio_player],
        )
        # Voiceover — upload
        upload_vo_btn.click(
            fn=ev_upload_voiceover,
            inputs=[vo_file_upload, session_box],
            outputs=[vo_status_box, vo_audio_player],
        )

        # Build video (duration auto-computed from voiceover)
        build_btn.click(
            fn=ev_build,
            inputs=[session_box, hero_box],
            outputs=[build_status, video_out, thumb_out],
        )

        # Projects tab
        refresh_btn.click(
            fn=_projects_rows,
            outputs=[projects_df],
        )
        load_btn.click(
            fn=ev_load_project,
            inputs=[load_slug, session_box],
            outputs=[session_box, load_status, script_box,
                     vo_status_box, vo_audio_player],
        )

    return demo


if __name__ == "__main__":
    ui = build_ui()
    ui.launch(
        server_name="0.0.0.0",
        server_port=7860,
        share=False,
        inbrowser=True,
        show_api=False,
    )
