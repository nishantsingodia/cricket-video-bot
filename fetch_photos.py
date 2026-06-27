#!/usr/bin/env python3
"""
fetch_photos.py — Intelligent photo fetcher for the Sehwag 309 visual timeline.

Sources (tried in order per slot):
  1. Bing Image Search (scrape, no key)
  2. Wikimedia Commons API (royalty-free, reliable)
  3. Neighbor borrowing (copy adjacent slot's photo)

Query strategy per opt slot:
  opt1 = specific query (verbatim from Claude)
  opt2 = broader variant (drop venue/year)
  opt3 = player portrait / generic match scene

Run: python3 fetch_photos.py  (from cricket-video-bot/ directory)
"""
from __future__ import annotations
import json, os, re, sys, shutil, time, io
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────────
PROJECT_DIR    = Path("projects/sehwag_309_multan_2004")
SCRIPT_PATH    = PROJECT_DIR / "script.txt"
TIMELINE_DIR   = PROJECT_DIR / "photos" / "timeline"
AUDIO_DURATION = 362.9   # measured via mutagen: 6.05 min
N_OPTIONS      = 3
MATCH_NAME     = "Virender Sehwag 309 Multan Test 2004"
MIN_W, MIN_H   = 480, 320
MIN_BYTES      = 25_000

from dotenv import load_dotenv
load_dotenv()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
GOOGLE_API_KEY    = os.getenv("GOOGLE_API_KEY", "")
GOOGLE_CSE_ID     = os.getenv("GOOGLE_CSE_ID", "")

import requests
from PIL import Image

HEADERS_BROWSER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
HEADERS_IMG = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/122.0.0.0",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Referer": "https://www.bing.com/",
}


# ── Download helper ───────────────────────────────────────────────────────────

def download_image(url: str, out: Path) -> bool:
    try:
        r = requests.get(url, timeout=12, headers=HEADERS_IMG)
        if r.status_code != 200 or len(r.content) < MIN_BYTES:
            return False
        img = Image.open(io.BytesIO(r.content))
        img.verify()
        img = Image.open(io.BytesIO(r.content))
        w, h = img.size
        if w < MIN_W or h < MIN_H:
            return False
        # Convert to RGB jpg if needed
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(out, "JPEG", quality=90)
        return True
    except Exception:
        pass
    return False


# ── Search backends ───────────────────────────────────────────────────────────

def search_google(query: str, n: int = 6) -> list[str]:
    if not GOOGLE_API_KEY or not GOOGLE_CSE_ID:
        return []
    try:
        r = requests.get(
            "https://www.googleapis.com/customsearch/v1",
            params={"key": GOOGLE_API_KEY, "cx": GOOGLE_CSE_ID,
                    "searchType": "image", "q": query,
                    "num": min(n, 10), "imgSize": "large"},
            timeout=10,
        )
        return [item["link"] for item in r.json().get("items", [])]
    except Exception:
        return []


def search_bing(query: str, n: int = 10) -> list[str]:
    """Bing image search scrape — reliable, no key."""
    try:
        r = requests.get(
            "https://www.bing.com/images/search",
            params={"q": query, "form": "HDRSC2", "first": 1},
            headers=HEADERS_BROWSER,
            timeout=15,
        )
        if r.status_code != 200:
            return []
        # Bing encodes URLs as HTML entities: murl&quot;:&quot;URL&quot;
        urls = re.findall(r'murl&quot;:&quot;(https?://[^&]+?)&quot;', r.text)
        if not urls:
            # Try alternate format
            urls = re.findall(r'"murl":"(https?://[^"]+)"', r.text)
        # Filter out thumbnails (bing turl) and keep real image URLs
        urls = [u for u in urls if not "bing.com" in u]
        return urls[:n]
    except Exception:
        return []


def search_wikimedia(query: str, n: int = 5) -> list[str]:
    """Wikimedia Commons API — royalty-free cricket photos."""
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrnamespace": "6",   # File namespace
                "gsrsearch": query,
                "gsrlimit": n * 2,
                "prop": "imageinfo",
                "iiprop": "url|size",
                "iiurlwidth": 1280,
                "format": "json",
            },
            timeout=10,
            headers={"User-Agent": "CricketVideoBot/1.0 (educational)"},
        )
        pages = r.json().get("query", {}).get("pages", {})
        urls = []
        for page in pages.values():
            for ii in page.get("imageinfo", []):
                url = ii.get("thumburl") or ii.get("url", "")
                w   = ii.get("thumbwidth", ii.get("width", 0))
                h   = ii.get("thumbheight", ii.get("height", 0))
                if url and w >= MIN_W and h >= MIN_H:
                    urls.append(url)
        return urls[:n]
    except Exception:
        return []


def search_all(query: str, n: int = 10) -> list[str]:
    """Try Google → Bing → Wikimedia."""
    urls = search_google(query, n)
    if len(urls) < 3:
        urls += search_bing(query, n)
    if len(urls) < 3:
        urls += search_wikimedia(query, n)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:n]


# ── Query expansion ───────────────────────────────────────────────────────────

# Key players for recognition
ALL_PLAYERS = [
    "Virender Sehwag", "Sachin Tendulkar", "Rahul Dravid",
    "Aakash Chopra", "Saqlain Mushtaq", "Shoaib Akhtar",
    "Shabbir Ahmed", "Danish Kaneria", "Inzamam-ul-Haq",
    "Saurav Ganguly", "VVS Laxman",
]

def expand_queries(base: str, opt_n: int, idx: int, total: int) -> list[str]:
    """Return up to 6 queries from specific → general for this slot."""
    # Find players mentioned
    mentioned = [p for p in ALL_PLAYERS if p.split()[-1].lower() in base.lower()
                 or p.lower() in base.lower()]

    # Action words
    actions = [w for w in ["six", "four", "century", "300", "309", "wicket",
                            "batting", "bowling", "celebration", "triple"]
               if w in base.lower()]

    # Angle suffix per opt slot
    suffix = {1: "", 2: "batting action portrait", 3: "close up face HD"}[opt_n]

    variants = []

    # 1. Original + angle
    variants.append(f"{base} {suffix}".strip())

    # 2. Broader: drop venue/year/country words
    broad = base
    for drop in ["Multan", "2004", "Pakistan", "India", "Test", "cricket", "stadium", "match"]:
        broad = re.sub(rf"\b{drop}\b", "", broad, flags=re.IGNORECASE)
    broad = " ".join(broad.split())
    if len(broad.split()) >= 2:
        variants.append(f"{broad} {suffix}".strip())

    # 3. Player + action + year
    if mentioned:
        act = actions[0] if actions else "batting"
        variants.append(f"{mentioned[0]} {act} India Pakistan 2004 Multan")
        variants.append(f"{mentioned[0]} cricket 2003 2004 portrait")

    # 4. Position-based fallback
    if idx <= total // 3:
        variants.append("Multan Cricket Stadium 2004 India Pakistan Test match wide")
        variants.append("India cricket team batting 2004 Test")
    elif idx <= 2 * total // 3:
        variants.append("Virender Sehwag batting 2004 India Pakistan Test Multan")
        variants.append("India Pakistan Test cricket 2004 batsman wicket")
    else:
        variants.append("Virender Sehwag 309 triple century 2004 celebration pavilion")
        variants.append("Virender Sehwag cricket batting portrait")

    # 5. Wikimedia fallback (short, findable)
    if mentioned:
        variants.append(f"{mentioned[0].split()[0]} {mentioned[0].split()[-1]} cricket")
    else:
        variants.append("Virender Sehwag cricket")

    # Dedup
    seen, out = set(), []
    for v in variants:
        v = v.strip()
        if v and v not in seen and len(v.split()) >= 2:
            seen.add(v)
            out.append(v)
    return out[:6]


# ── Timeline generation ───────────────────────────────────────────────────────

def generate_timeline(script_text: str) -> list[dict]:
    import anthropic
    print(f"\n[TIMELINE] Calling Claude to generate visual moments...")
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    prompt = f"""You are a cricket video editor. Create a visual timeline for a {AUDIO_DURATION:.0f}s YouTube video about {MATCH_NAME}.

SCRIPT:
{script_text}

Break the script into EXACTLY 38-45 "visual moments" (one every ~8-10 seconds for a 6-min video). Rules:
- Cover every sentence — no gaps
- Mix visual types: batting action, bowling close-up, stadium wide, player portrait, team huddle, scoreboard, crowd, celebration
- "query": ultra-specific Google Image Search (player FULL NAME + specific action + venue + year)
  BAD:  "cricket batsman hitting"
  GOOD: "Virender Sehwag six Saqlain Mushtaq Multan 2004 triple century"
- "words": integer word count of the text field

Output ONLY a raw JSON array:
[{{"text":"exact sentences","query":"specific search","words":N}},...]"""

    msg = client.messages.create(
        model="claude-opus-4-6", max_tokens=4000,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = msg.content[0].text
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if not m:
        print("[ERROR] Claude returned no JSON"); sys.exit(1)
    moments = json.loads(m.group(0))

    # Assign timings
    total_w = sum(mo.get("words", len(mo["text"].split())) for mo in moments) or 1
    t = 0.0
    for mo in moments:
        w = mo.get("words", len(mo["text"].split()))
        mo["words"] = w
        mo["start_time"] = t
        mo["end_time"]   = t + (w / total_w) * AUDIO_DURATION
        t = mo["end_time"]

    print(f"  [OK] {len(moments)} moments ({total_w} words, {AUDIO_DURATION:.0f}s)")
    return moments


# ── Main download loop ────────────────────────────────────────────────────────

def fetch_all(moments: list[dict]) -> None:
    TIMELINE_DIR.mkdir(parents=True, exist_ok=True)
    for f in TIMELINE_DIR.glob("*.jpg"):
        f.unlink(missing_ok=True)

    total = len(moments)
    success_map: dict[int, int] = {}
    failed: list[tuple] = []

    for idx, mo in enumerate(moments, 1):
        s, e   = mo["start_time"], mo["end_time"]
        smm, sss = int(s) // 60, int(s) % 60
        emm, ess = int(e) // 60, int(e) % 60
        tstr = f"{smm:02d}m{sss:02d}s-{emm:02d}m{ess:02d}s"
        slug = re.sub(r"[^\w\s]", "", mo["query"])[:30].strip().replace(" ", "_")

        print(f"\n[{idx:02d}/{total}] {tstr}  \"{mo['text'][:65]}\"")
        print(f"  Query: {mo['query']}")

        slot_ok = 0
        for opt_n in range(1, N_OPTIONS + 1):
            fname  = f"{idx:03d}_{tstr}_{slug}_opt{opt_n}.jpg"
            fpath  = TIMELINE_DIR / fname
            qlist  = expand_queries(mo["query"], opt_n, idx, total)
            got_it = False

            for qi, q in enumerate(qlist, 1):
                print(f"    opt{opt_n}.q{qi}: {q[:65]}")
                urls = search_all(q, n=10)
                for url in urls:
                    if download_image(url, fpath):
                        print(f"    ✓ opt{opt_n} saved ({fpath.name})")
                        got_it = True
                        slot_ok += 1
                        break
                if got_it:
                    break
                time.sleep(0.3)

            if not got_it:
                print(f"    ✗ opt{opt_n} FAILED — queued for neighbor borrow")
                failed.append((idx, opt_n, fname, fpath))

        success_map[idx] = slot_ok

    # ── Neighbor borrow ───────────────────────────────────────────────────────
    if failed:
        print(f"\n[BORROW] Filling {len(failed)} failed slots from neighbors...")
    for idx, opt_n, fname, fpath in failed:
        borrowed = False
        for delta in range(1, 8):
            for sign in [1, -1]:
                ni = idx + sign * delta
                if 1 <= ni <= total:
                    cands = sorted(TIMELINE_DIR.glob(f"{ni:03d}_*_opt*.jpg"))
                    if cands:
                        shutil.copy2(cands[0], fpath)
                        print(f"  Borrowed: [{idx:02d}] opt{opt_n} ← [{ni:02d}] {cands[0].name}")
                        borrowed = True
                        break
            if borrowed:
                break
        if not borrowed:
            print(f"  [WARN] No neighbor for [{idx:02d}] opt{opt_n}")

    # ── Summary ───────────────────────────────────────────────────────────────
    all_files = sorted(TIMELINE_DIR.glob("*.jpg"))
    expected  = total * N_OPTIONS
    pct       = 100 * len(all_files) // expected if expected else 0
    zero_slots = [i for i, c in success_map.items() if c == 0]

    print(f"\n{'='*60}")
    print(f"DONE: {len(all_files)}/{expected} photos ({pct}%)")
    print(f"Location: {TIMELINE_DIR.resolve()}")
    if zero_slots:
        print(f"\n[WARN] {len(zero_slots)} slots had zero original downloads (all borrowed):")
        for i in zero_slots:
            print(f"  [{i:02d}] {moments[i-1]['text'][:60]}")
    else:
        print("✓ All slots have at least one original download!")


# ── Entry ─────────────────────────────────────────────────────────────────────

def main():
    os.chdir(Path(__file__).parent)
    print("=" * 60)
    print("SEHWAG 309 — Intelligent Photo Fetcher")
    print("=" * 60)

    if not ANTHROPIC_API_KEY:
        print("[ERROR] ANTHROPIC_API_KEY not set"); sys.exit(1)

    # Quick Bing connectivity check
    print("\n[CHECK] Testing Bing image search...")
    test_urls = search_bing("Virender Sehwag cricket", n=2)
    if test_urls:
        print(f"  ✓ Bing working ({len(test_urls)} URLs)")
    else:
        print("  ✗ Bing returned nothing — will rely on Wikimedia")

    script_text = SCRIPT_PATH.read_text(encoding="utf-8")
    moments = generate_timeline(script_text)

    # Save plan
    plan_path = PROJECT_DIR / "photos" / "timeline_plan.json"
    plan_path.parent.mkdir(exist_ok=True)
    plan_path.write_text(json.dumps(moments, indent=2, ensure_ascii=False))

    print(f"\n{'─'*60}")
    print(f"VISUAL PLAN ({len(moments)} moments for {AUDIO_DURATION:.0f}s):")
    for i, m in enumerate(moments, 1):
        s, e = int(m["start_time"]), int(m["end_time"])
        print(f"  {i:02d}. [{s//60:02d}:{s%60:02d}-{e//60:02d}:{e%60:02d}] {m['query'][:65]}")
    print(f"{'─'*60}\n")

    fetch_all(moments)


if __name__ == "__main__":
    main()
