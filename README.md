# 🏏 Cricket Video Bot

**An end-to-end pipeline that turns a single cricket match into a narrated, fully-edited YouTube documentary — automatically.**

Give it a match name and an ESPNcricinfo URL. It scrapes the scorecard, writes a Hinglish storytelling script with Claude, voices it with a production TTS engine, sources and time-aligns photos, animates them with cinematic Ken Burns motion, burns in subtitles, and renders a finished thumbnail — no manual editing.

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white">
  <img alt="License" src="https://img.shields.io/badge/License-MIT-green">
  <img alt="LLM" src="https://img.shields.io/badge/Script-Claude-D97757">
  <img alt="TTS" src="https://img.shields.io/badge/Voice-ElevenLabs%20%2F%20XTTS-5A67D8">
  <img alt="Video" src="https://img.shields.io/badge/Render-MoviePy%20%2B%20FFmpeg-orange">
</p>

---

## Why this is interesting

This isn't a wrapper around one API call. It's a **fault-tolerant media pipeline** that coordinates an LLM, three tiers of text-to-speech, two image-search providers, speech timestamping, and a frame-accurate video compositor — each with graceful fallbacks so a single flaky network call never sinks a 7-minute render.

```mermaid
flowchart LR
    A[Match name +<br/>Cricinfo URL] --> B[Scrape<br/>scorecard]
    B --> C[Generate script<br/>Claude · Hinglish]
    C --> D[Voiceover<br/>ElevenLabs → XTTS → system]
    C --> E[Source photos<br/>Google CSE → DuckDuckGo → Wikimedia]
    D --> F[Align timestamps<br/>Whisper]
    E --> G[Ken Burns track<br/>cubic ease-in-out]
    F --> H[Compose video<br/>MoviePy + FFmpeg]
    G --> H
    H --> I[Burn subtitles<br/>script-based SRT]
    I --> J[Thumbnail<br/>Pillow + ImageMagick]
    J --> K[(Finished MP4<br/>+ thumbnail)]
```

---

## Key features

- **🧠 LLM scriptwriting** — Claude turns a raw scorecard into a punchy, emotionally-paced Hinglish narration, length-targeted to a requested runtime (`--target-minutes`).
- **🎙️ Three-tier TTS with fallback** — ElevenLabs `eleven_multilingual_v2` (best Hinglish quality) → local Coqui **XTTS v2** voice cloning (no API key) → OS system voice as a last resort. Supports cloning a narrator from a 10–30s reference clip.
- **🎞️ Cinematic Ken Burns engine** — smooth pan/zoom on stills using a **cubic ease-in-out** curve (`t = 3t² − 2t³`) instead of linear motion, rendered at 1536×864 with headroom and downscaled to clean 720p `yuv420p` h264.
- **🖼️ Portrait-safe framing** — portrait photos are **letterboxed on a black canvas**, never cropped to fill, so faces are never sliced off.
- **🔎 Resilient photo sourcing** — per-shot queries fan out across Google Custom Search → DuckDuckGo → Wikimedia Commons, with query broadening and neighbor-borrowing when a specific shot can't be found.
- **🗣️ Faithful subtitles** — SRT is built from the *known* script (not a Whisper re-transcription), preserving exact Hinglish spelling; Whisper is used only for word-level timing.
- **🧩 FFmpeg binary shimming** — auto-detects the `imageio-ffmpeg` bundled binary (which ships `libass`/`drawtext`) and symlinks it onto `PATH` so subtitle burning works even when system FFmpeg lacks the right filters.
- **🪄 Auto thumbnail** — colour-graded, glow-enhanced YouTube thumbnail via Pillow + ImageMagick (Wand).
- **♻️ Resumable, stage-skippable pipeline** — every stage has a `--skip-*` flag, so you can re-render visuals without re-paying for TTS, regenerate a script without re-scraping, and so on.
- **🖥️ Two front-ends** — a scriptable CLI and an optional Gradio web UI.

---

## Architecture

The pipeline is a sequence of independent, cache-friendly stages. Each writes its artifact to disk so later runs can skip completed work.

| Stage | Module | Output |
|-------|--------|--------|
| Scrape scorecard | `main.py` (BeautifulSoup) | match data JSON |
| Generate script | `main.py` → Claude | `input/<slug>/script.txt` |
| Voiceover | `main.py` (ElevenLabs / XTTS / pyttsx3) | `audio/…` |
| Source photos | `main.py`, `fetch_photos.py` | per-shot images |
| Timestamp | `main.py` (Whisper) | word timings |
| Visual track | `make_video.py` (MoviePy) | Ken Burns clip |
| Compose + subtitles | `make_video.py` (FFmpeg) | `output/<slug>/video.mp4` |
| Thumbnail | `main.py` (Pillow + Wand) | `thumbnails/…` |

Each project gets an isolated workspace under `input/<slug>/` and `output/<slug>/`, keyed by a filesystem-safe slug derived from the match name.

---

## Quickstart

### 1. Prerequisites
- Python 3.10+
- [ImageMagick](https://imagemagick.org/) (for thumbnails): `brew install imagemagick`
- FFmpeg is provided automatically via `imageio-ffmpeg`.

### 2. Install
```bash
git clone https://github.com/nishantsingodia/cricket-video-bot.git
cd cricket-video-bot
./setup.sh            # creates .venv and installs requirements.txt
```

### 3. Configure
```bash
cp .env.example .env
# then add your keys:
#   ANTHROPIC_API_KEY   (required — script generation)
#   ELEVENLABS_API_KEY  (optional — best voice; falls back to local XTTS without it)
#   GOOGLE_API_KEY / GOOGLE_CSE_ID  (optional — better photo search)
```

### 4. Run the full pipeline
```bash
./run.sh \
  --match "Sehwag 309 Multan 2004" \
  --cricinfo-url "https://www.espncricinfo.com/series/.../full-scorecard" \
  --target-minutes 6
```

### Or just the visual track (no API keys needed)
```bash
python make_video.py \
  --match "Sehwag 309 Multan 2004" \
  --photos footage/images/ \
  --script input/Sehwag_309_Multan_2004_script.txt \
  --duration 420

# Verify the renderer end-to-end with synthetic photos:
python make_video.py --self-test
```

### Web UI
```bash
pip install gradio
python app.py          # → http://localhost:7860
```

---

## Useful flags

```
--target-minutes N      Target script/video length
--reference-voice PATH  Clone narrator voice from a WAV/MP3 reference
--elevenlabs-voice ID   Choose a specific ElevenLabs voice
--opening-frame PATH    Hero photo shown (6s slow zoom) before the title card
--photos-per-moment N   Number of images per narrated beat
--script-only           Generate the script and stop
--build-only            Re-render video from existing assets
--skip-scrape / --skip-script / --skip-tts / --skip-footage / --skip-photos
```

---

## Project layout

```
cricket-video-bot/
├── main.py            # Orchestrates the full pipeline (scrape → script → TTS → video)
├── make_video.py      # Ken Burns visual engine + FFmpeg composition (standalone-runnable)
├── fetch_photos.py    # Multi-source photo fetcher with fallback chain
├── app.py             # Gradio web UI
├── compare_approaches.py  # R&D harness comparing render approaches
├── requirements.txt
├── setup.sh / run.sh  # Environment bootstrap + launch wrappers
└── input/             # Sample scripts & match data (real outputs are gitignored)
```

> Generated media (`output/`, `audio/`, `thumbnails/`), the virtualenv, scraped `footage/`, and the vendored slideshow tool are intentionally **not** committed — see `.gitignore`.

---

## Tech stack

**LLM:** Anthropic Claude · **TTS:** ElevenLabs, Coqui XTTS v2, pyttsx3 · **Speech timing:** OpenAI Whisper · **Video:** MoviePy + FFmpeg · **Images:** Pillow, Wand (ImageMagick) · **Scraping/search:** BeautifulSoup, Google Custom Search, DuckDuckGo, Wikimedia Commons · **UI:** Gradio

---

## Notes & limitations

- Scraped photographs and downloaded footage are **not redistributed** in this repo (copyright). The pipeline sources them at runtime; only the source code and small sample scripts/data are included.
- Quality of the voiceover depends on the configured TTS tier — ElevenLabs gives the most natural Hinglish; the local XTTS fallback works offline but is rougher.
- Designed and tested on macOS (Apple Silicon).

---

## License

[MIT](LICENSE) © Nishant Singodia
