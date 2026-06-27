#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  Cricket Video Bot — One-shot setup script
#  Run once: bash setup.sh
# ─────────────────────────────────────────────────────────────────────────────
set -e

GREEN="\033[0;32m"
YELLOW="\033[1;33m"
RED="\033[0;31m"
NC="\033[0m"

ok()   { echo -e "${GREEN}[OK]${NC}  $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
err()  { echo -e "${RED}[ERR]${NC}  $*"; exit 1; }

echo "============================================================"
echo "   Cricket Video Bot — Setup"
echo "============================================================"

# Add Homebrew to PATH (Apple Silicon: /opt/homebrew, Intel: /usr/local)
for BREW_PATH in /opt/homebrew/bin /usr/local/bin; do
    if [[ -x "$BREW_PATH/brew" ]]; then
        export PATH="$BREW_PATH:$PATH"
        eval "$($BREW_PATH/brew shellenv bash)" 2>/dev/null || true
        break
    fi
done

# ── 1. Python version check ─────────────────────────────────────────────────
PYTHON=$(command -v python3 || command -v python || true)
[[ -z "$PYTHON" ]] && err "Python 3.9+ is required. Install from https://python.org"

PY_VER=$($PYTHON -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
PY_MAJOR=$($PYTHON -c "import sys; print(sys.version_info.major)")
PY_MINOR=$($PYTHON -c "import sys; print(sys.version_info.minor)")

[[ $PY_MAJOR -lt 3 || ($PY_MAJOR -eq 3 && $PY_MINOR -lt 9) ]] && \
    err "Python 3.9+ required (found $PY_VER). Please upgrade."

ok "Python $PY_VER found: $PYTHON"

# ── 2. FFmpeg check / install ────────────────────────────────────────────────
echo ""
echo "Checking FFmpeg..."
if command -v ffmpeg &>/dev/null; then
    ok "FFmpeg found: $(ffmpeg -version 2>&1 | head -1)"
else
    warn "FFmpeg not found — attempting to install..."
    if command -v brew &>/dev/null; then
        brew install ffmpeg
        ok "FFmpeg installed via Homebrew"
    elif command -v apt-get &>/dev/null; then
        sudo apt-get update && sudo apt-get install -y ffmpeg
        ok "FFmpeg installed via apt-get"
    elif command -v dnf &>/dev/null; then
        sudo dnf install -y ffmpeg
        ok "FFmpeg installed via dnf"
    else
        err "Cannot install FFmpeg automatically. Install manually: https://ffmpeg.org/download.html"
    fi
fi

# ── 3. Virtual environment ───────────────────────────────────────────────────
echo ""
echo "Setting up Python virtual environment..."
VENV_DIR="$(dirname "$0")/.venv"

if [[ -d "$VENV_DIR" ]]; then
    warn "Virtual environment already exists at $VENV_DIR — reusing."
else
    $PYTHON -m venv "$VENV_DIR"
    ok "Virtual environment created: $VENV_DIR"
fi

# Activate
source "$VENV_DIR/bin/activate"
ok "Virtual environment activated"

# Upgrade pip silently
pip install --upgrade pip --quiet
ok "pip upgraded"

# ── 4. Install Python dependencies ───────────────────────────────────────────
echo ""
echo "Installing Python dependencies (this may take 3-5 minutes)..."

REQS="$(dirname "$0")/requirements.txt"
pip install -r "$REQS" --quiet --progress-bar off
ok "All Python packages installed"

# ── 5. Download Whisper base model (pre-cache it) ────────────────────────────
echo ""
echo "Pre-downloading Whisper base model (~145 MB)..."
$PYTHON -c "
import warnings; warnings.filterwarnings('ignore')
try:
    import whisper
    whisper.load_model('base')
    print('[OK]  Whisper base model cached')
except Exception as e:
    print(f'[WARN] Whisper model pre-download failed: {e}')
    print('       It will be downloaded automatically on first run.')
"

# ── 6. Copy .env if not present ──────────────────────────────────────────────
echo ""
ENV_FILE="$(dirname "$0")/.env"
ENV_EXAMPLE="$(dirname "$0")/.env.example"

if [[ ! -f "$ENV_FILE" ]]; then
    cp "$ENV_EXAMPLE" "$ENV_FILE"
    warn ".env file created from .env.example"
    warn "ACTION REQUIRED: Open .env and add your ANTHROPIC_API_KEY"
else
    ok ".env already exists"
fi

# ── 7. Verify ANTHROPIC_API_KEY ──────────────────────────────────────────────
source "$ENV_FILE" 2>/dev/null || true
if [[ -z "$ANTHROPIC_API_KEY" || "$ANTHROPIC_API_KEY" == "sk-ant-your-key-here" ]]; then
    warn "ANTHROPIC_API_KEY is not set in .env"
    warn "Edit cricket-video-bot/.env and add your key from https://console.anthropic.com/"
else
    ok "ANTHROPIC_API_KEY is set"
fi

# ── 8. Quick import sanity check ────────────────────────────────────────────
echo ""
echo "Verifying imports..."
$PYTHON - <<'PYCHECK'
errors = []
for pkg, imp in [
    ("requests",         "import requests"),
    ("beautifulsoup4",   "from bs4 import BeautifulSoup"),
    ("anthropic",        "import anthropic"),
    ("kokoro",           "from kokoro import KPipeline"),
    ("soundfile",        "import soundfile"),
    ("yt_dlp",           "import yt_dlp"),
    ("whisper",          "import whisper"),
    ("moviepy",          "from moviepy.editor import VideoFileClip"),
    ("Pillow",           "from PIL import Image"),
    ("python_dotenv",    "from dotenv import load_dotenv"),
]:
    try:
        exec(imp)
        print(f"  [OK]   {pkg}")
    except ImportError as e:
        print(f"  [WARN] {pkg} — {e}")
        errors.append(pkg)

if errors:
    print(f"\n  [WARN] Some packages may need manual install: {errors}")
else:
    print("\n  All imports OK!")
PYCHECK

# ── Done ─────────────────────────────────────────────────────────────────────
echo ""
echo "============================================================"
echo "   SETUP COMPLETE!"
echo ""
echo "   To run the pipeline:"
echo ""
echo "   source .venv/bin/activate"
echo '   python main.py --match "Sehwag 309 Multan 2004" \'
echo '                  --cricinfo-url "https://www.espncricinfo.com/..."'
echo ""
echo "   Add --skip-scrape --skip-footage etc. to resume a run."
echo "============================================================"
