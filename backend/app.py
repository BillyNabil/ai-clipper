"""AI Clipper backend.

High-level flow:
1) /api/clip or /api/clip/upload creates a job and starts analyze thread.
2) process_job_analyze() prepares transcript + AI clip suggestions.
3) /api/job/<id>/confirm starts process_job_clip() and builds subtitle preview data.
4) /api/job/<id>/render starts _cut_and_finalize_clips() for final files.
5) Frontend polls /api/job/<id> to drive UI state transitions.
"""

import os
import re
import json
import csv
import io
import uuid
import glob
import shutil
import subprocess
import socket
import random
import tempfile
from pathlib import Path
from flask import Flask, request, jsonify, send_from_directory, send_file, Response
from flask_cors import CORS
from dotenv import load_dotenv
from werkzeug.utils import secure_filename
from werkzeug.exceptions import RequestEntityTooLarge
from google import genai
from google.genai import types as genai_types
from youtube_transcript_api import YouTubeTranscriptApi
import yt_dlp
import threading
import time

load_dotenv()

# ─── Rate Limit / Anti-Ban Config ─────────────────────────────────────────────
# Global settings to avoid YouTube detection and bans
_RATE_LIMIT_BYTES = 5_000_000  # 5 MB/s download speed limit
_REQUEST_DELAY = (2, 5)        # random delay (min, max) seconds between yt-dlp requests
_last_ytdlp_call = 0.0

def _rate_limit_wait():
    """Enforce a random delay between consecutive yt-dlp requests to avoid detection."""
    global _last_ytdlp_call
    import random as _rnd
    now = time.time()
    elapsed = now - _last_ytdlp_call
    min_delay, max_delay = _REQUEST_DELAY
    if elapsed < min_delay:
        wait = _rnd.uniform(min_delay - elapsed, max_delay - elapsed)
        print(f"⏳ Rate limit: waiting {wait:.1f}s before next YouTube request...")
        time.sleep(wait)
    _last_ytdlp_call = time.time()

def _apply_rate_limit_opts(ydl_opts: dict) -> dict:
    """Apply anti-ban options to any yt-dlp options dict."""
    ydl_opts.setdefault("ratelimit", _RATE_LIMIT_BYTES)
    ydl_opts.setdefault("sleep_interval", 1)
    ydl_opts.setdefault("max_sleep_interval", 4)
    ydl_opts.setdefault("sleep_interval_requests", 1)
    # Enable EJS remote component solver for YouTube n-challenge (required since 2025)
    ydl_opts.setdefault("remote_components", {"ejs:github"})
    # Cookie-based auth is intentionally disabled.
    # This app runs yt-dlp using anonymous session settings only.
    # Randomize user-agent to look like a real browser
    ydl_opts.setdefault("headers", {})
    if isinstance(ydl_opts.get("headers"), dict):
        ydl_opts["headers"].setdefault(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    return ydl_opts

# ─── DNS Cache Patch ──────────────────────────────────────────────────────────
# Cache DNS lookups in-memory so the app survives intermittent DNS failures
_dns_cache = {}
_original_getaddrinfo = socket.getaddrinfo

def _cached_getaddrinfo(*args, **kwargs):
    # Use (host, port, family) as cache key
    key = (args[0], args[1]) if len(args) >= 2 else args
    try:
        result = _original_getaddrinfo(*args, **kwargs)
        _dns_cache[key] = result  # cache successful lookups
        return result
    except socket.gaierror:
        if key in _dns_cache:
            print(f"⚠️ DNS failed for {args[0]}, using cached result")
            return _dns_cache[key]
        raise

socket.getaddrinfo = _cached_getaddrinfo
# ──────────────────────────────────────────────────────────────────────────────

app = Flask(__name__, static_folder="../frontend", static_url_path="")
CORS(app)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024  # 2 GB upload cap


@app.errorhandler(RequestEntityTooLarge)
def handle_large_upload(_e):
    return jsonify({"error": "File too large. Maximum upload size is 2 GB."}), 413

# Configuration
def _load_api_keys() -> list[str]:
    """Load Gemini API keys from .env, supporting multiple comma-separated keys."""
    load_dotenv(override=True)  # reload .env every time
    raw = os.getenv("GEMINI_API_KEY", "")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    return keys

def get_gemini_client() -> genai.Client:
    """Get a Gemini client with a rotated API key.
    Rotates through available keys round-robin to distribute quota."""
    keys = _load_api_keys()
    if not keys:
        raise ValueError("No GEMINI_API_KEY set in .env")
    # Round-robin rotation
    idx = getattr(get_gemini_client, '_idx', 0) % len(keys)
    get_gemini_client._idx = idx + 1
    key = keys[idx]
    # Show partial key for debugging
    masked = key[:8] + "..." + key[-4:] if len(key) > 12 else key
    print(f"🔑 Using API key: {masked} ({idx + 1}/{len(keys)})")
    return genai.Client(api_key=key)

# Keep GEMINI_API_KEY for backward compat checks (non-empty = configured)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

CLIPS_DIR = Path("clips")
DOWNLOADS_DIR = Path("downloads")
CLIPS_DIR.mkdir(exist_ok=True)
DOWNLOADS_DIR.mkdir(exist_ok=True)
HISTORY_FILE = Path("jobs_history.json")
EXPERIMENT_LOG_FILE = Path("experiment_runs.jsonl")
WATERMARK_DIR = Path("watermarks")
WATERMARK_DIR.mkdir(exist_ok=True)

MAX_LOCAL_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
ALLOWED_LOCAL_VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpg", ".mpeg", ".wmv"
}

# ─── Translation Cache ────────────────────────────────────────────────────────
import hashlib
_translation_cache: dict[str, list[str]] = {}   # key = hash(texts+lang) → translated texts

def _translation_cache_key(texts: list[str], lang: str) -> str:
    """Create a deterministic cache key from segment texts + target language."""
    raw = lang + "|" + "\n".join(texts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

# ─── Subtitle Languages ──────────────────────────────────────────────────────
SUBTITLE_LANGUAGES = [
    {"code": "original", "name": "Original (No Translation)"},
    {"code": "en", "name": "English"},
    {"code": "id", "name": "Indonesian"},
    {"code": "es", "name": "Spanish"},
    {"code": "fr", "name": "French"},
    {"code": "de", "name": "German"},
    {"code": "pt", "name": "Portuguese"},
    {"code": "ja", "name": "Japanese"},
    {"code": "ko", "name": "Korean"},
    {"code": "zh", "name": "Chinese"},
    {"code": "hi", "name": "Hindi"},
    {"code": "ar", "name": "Arabic"},
    {"code": "ru", "name": "Russian"},
    {"code": "th", "name": "Thai"},
    {"code": "vi", "name": "Vietnamese"},
]

# ─── Aspect Ratio Configs ─────────────────────────────────────────────────────
ASPECT_CONFIGS = {
    "9:16": {"w": 1080, "h": 1920, "margin_v": 180, "font_scale": 1.0},
    "3:4":  {"w": 1080, "h": 1440, "margin_v": 140, "font_scale": 0.95},
    "16:9": {"w": 1920, "h": 1080, "margin_v": 60, "font_scale": 0.7},
    "1:1":  {"w": 1080, "h": 1080, "margin_v": 100, "font_scale": 0.85},
}

# ─── LLM JSON Sanitiser ──────────────────────────────────────────────────────
def sanitize_llm_json(raw: str) -> str:
    """Fix common LLM JSON issues: literal newlines inside strings, trailing commas,
    unescaped control chars.  Returns a string that json.loads() can handle."""
    # 1) Escape literal newlines / tabs that sit inside JSON string values.
    #    Walk char-by-char, tracking whether we're inside a quoted string.
    out: list[str] = []
    in_str = False
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == '"' and (i == 0 or raw[i - 1] != '\\'):
            in_str = not in_str
            out.append(ch)
        elif in_str and ch == '\n':
            out.append('\\n')
        elif in_str and ch == '\r':
            out.append('\\r')
        elif in_str and ch == '\t':
            out.append('\\t')
        else:
            out.append(ch)
        i += 1
    text = ''.join(out)

    # 2) Remove trailing commas before ] or }  (e.g.  ", ]" → " ]")
    text = re.sub(r',\s*([\]\}])', r'\1', text)

    return text


# ─── Gemini API: model fallback list + retry helper ──────────────────────────
GEMINI_MODELS = ["gemini-2.5-flash"]

def call_gemini(client, *, contents, config, models=None):
    """Call Gemini generate_content with retry + automatic model fallback + key rotation.

    On 429 RESOURCE_EXHAUSTED for one model the next model in the list is
    tried (each model has its own free-tier quota).  Within each model we
    retry up to 3 times with exponential back-off.  If all models fail with
    the current API key, rotate to the next key and retry all models.
    """
    from google.genai.errors import ClientError

    models = models or GEMINI_MODELS
    api_keys = _load_api_keys()
    last_err = None

    # Try each available API key
    keys_to_try = len(api_keys) if api_keys else 1
    for key_attempt in range(keys_to_try):
        current_client = client if key_attempt == 0 else get_gemini_client()

        for model in models:
            max_retries = 3
            for attempt in range(1, max_retries + 1):
                try:
                    print(f"🤖 Calling {model} (attempt {attempt}/{max_retries})")
                    return current_client.models.generate_content(
                        model=model, contents=contents, config=config,
                    )
                except ClientError as e:
                    last_err = e
                    if e.code == 429:
                        # Parse suggested delay from error message
                        delay = 2 ** attempt          # 2, 4, 8 s default
                        match = re.search(r"retry in ([\d.]+)s", str(e), re.I)
                        if match:
                            delay = max(float(match.group(1)), delay)
                        print(f"⚠️  429 rate-limit on {model}, "
                              f"waiting {delay:.1f}s (attempt {attempt}/{max_retries})")
                        time.sleep(delay)
                    else:
                        raise  # non-rate-limit error → propagate immediately
            # Exhausted retries for this model → try next model
            print(f"⏭️  Quota exhausted on {model}, trying next model...")

        # All models exhausted for this key → try next key
        if key_attempt + 1 < keys_to_try:
            print(f"🔄 All models exhausted on current key, rotating to next API key...")

    # All keys and models exhausted
    raise last_err  # type: ignore[misc]

# ─── Subtitle Style Presets ───────────────────────────────────────────────────
# ASS Style format: Name,Font,Size,Primary,Secondary,Outline,Back,Bold,Italic,...
# Animation tags are prepended to each Dialogue event text
SUBTITLE_STYLES = {
    "bold": {
        "name": "Bold Pop",
        "style": "Style: Default,Arial Black,108,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,7,2,2,40,40,180,1",
        "anim": "pop",
    },
    "minimal": {
        "name": "Minimal",
        "style": "Style: Default,Arial,92,&H00FFFFFF,&H000000FF,&H50000000,&H00000000,0,0,0,0,100,100,0,0,1,4,0,2,40,40,200,1",
        "anim": "fade",
    },
    "neon": {
        "name": "Neon Glow",
        "style": "Style: Default,Impact,112,&H0000FFFF,&H000000FF,&H00FF00FF,&HA000AAAA,-1,0,0,0,100,100,0,0,1,6,3,2,40,40,170,1",
        "anim": "glow",
    },
    "karaoke": {
        "name": "Karaoke",
        "style": "Style: Default,Arial Black,104,&H0000FFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,7,2,2,40,40,180,1",
        "anim": "karaoke",
    },
    "none": {
        "name": "No Subtitles",
        "style": None,
        "anim": None,
    },
}


def hex_to_ass_color(hex_color: str) -> str:
    """Convert HTML hex color (#RRGGBB or #RGB) to ASS format (&H00BBGGRR)."""
    hex_color = hex_color.lstrip('#')
    if len(hex_color) == 3:
        hex_color = ''.join(c * 2 for c in hex_color)
    if len(hex_color) != 6:
        return "&H00FFFFFF"  # default white
    r, g, b = hex_color[0:2], hex_color[2:4], hex_color[4:6]
    return f"&H00{b.upper()}{g.upper()}{r.upper()}"


def build_subtitle_animation(anim_type: str, chunk_text: str, chunk_dur_ms: int, word_timings: list = None) -> str:
    """Build ASS override tag string for subtitle animation.

    anim_type: 'pop', 'fade', 'glow', 'karaoke'
    chunk_text: the text content (used for karaoke word splitting)
    chunk_dur_ms: total chunk duration in milliseconds
    word_timings: list of {word, start, end} dicts with precise per-word timing
    Returns: override tag string to prepend to Dialogue text
    """
    if not anim_type or anim_type == "none":
        return ""

    if anim_type == "pop":
        # Pop-in: scale 0% → overshoot 108% → settle 100%, then fade out
        return (
            r"{\fscx5\fscy5"
            r"\t(0,70,1.2,\fscx108\fscy108)"
            r"\t(70,140,0.8,\fscx100\fscy100)"
            r"\fad(0,60)"
            r"\blur1\t(0,70,\blur0)}"
        )

    elif anim_type == "fade":
        # Clean fade in/out with soft blur
        return r"{\fad(180,120)\blur0.5}"

    elif anim_type == "glow":
        # Blur-to-sharp materialization + glow border shrink
        return (
            r"{\blur8\bord6"
            r"\t(0,120,\blur0.8\bord4)"
            r"\fad(80,100)}"
        )

    elif anim_type == "karaoke":
        # Word-by-word color fill using \kf (smooth karaoke)
        # Use real per-word timing from WhisperX when available
        if word_timings and len(word_timings) > 0:
            tagged = []
            for wt in word_timings:
                # Duration of this word in centiseconds (ASS \kf unit)
                w_dur_cs = max(5, int((wt["end"] - wt["start"]) * 100))
                tagged.append(f"{{\\kf{w_dur_cs}}}{wt['word']}")
            return " ".join(tagged)

        # Fallback: proportional distribution by character count
        words = chunk_text.split()
        if not words or chunk_dur_ms < 100:
            return r"{\fad(100,80)}"
        total_chars = max(sum(len(w) for w in words), 1)
        tagged = []
        for w in words:
            w_dur = max(5, int((len(w) / total_chars) * (chunk_dur_ms / 10)))
            tagged.append(f"{{\\kf{w_dur}}}{w}")
        return " ".join(tagged)

    return ""

# ─── Speaker Colors (ASS BGR format: &HBBGGRR) ──────────────────────────────
SPEAKER_COLORS = [
    {"name": "Cyan",    "primary": "&H00FFFF00", "outline": "&H00000000"},  # Speaker 1
    {"name": "Yellow",  "primary": "&H0000FFFF", "outline": "&H00000000"},  # Speaker 2
    {"name": "Pink",    "primary": "&H00FF88FF", "outline": "&H00000000"},  # Speaker 3
    {"name": "Green",   "primary": "&H0000FF88", "outline": "&H00000000"},  # Speaker 4
    {"name": "Orange",  "primary": "&H000088FF", "outline": "&H00000000"},  # Speaker 5
    {"name": "Blue",    "primary": "&H00FF8800", "outline": "&H00000000"},  # Speaker 6
    {"name": "Red",     "primary": "&H000000FF", "outline": "&H00000000"},  # Speaker 7
    {"name": "Purple",  "primary": "&H00FF0088", "outline": "&H00000000"},  # Speaker 8
]

# In-memory job store (with thread-safe lock)
jobs = {}
jobs_lock = threading.Lock()
experiments_lock = threading.Lock()


# ─── Job Persistence ─────────────────────────────────────────────────────────
def _save_job_to_disk(job: dict):
    """Save the full job dict as JSON inside the clips directory so it survives restarts."""
    try:
        job_id = job["id"]
        job_dir = CLIPS_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        # Filter out non-serializable / internal fields
        saveable = {k: v for k, v in job.items() if not k.startswith("_")}
        job_file = job_dir / "job_data.json"
        with open(job_file, "w", encoding="utf-8") as f:
            json.dump(saveable, f, indent=2, default=str)
    except Exception as e:
        print(f"⚠️ Could not persist job {job.get('id', '?')} to disk: {e}")


def _restore_job_from_disk(job_id: str) -> dict | None:
    """Try to restore a completed job from disk (job_data.json in clips dir).
    Returns the job dict if found, or None."""
    job_file = CLIPS_DIR / job_id / "job_data.json"
    if not job_file.exists():
        return None
    try:
        with open(job_file, "r", encoding="utf-8") as f:
            job = json.load(f)
        # Restore into in-memory store so subsequent requests are fast
        with jobs_lock:
            jobs[job_id] = job
        print(f"♻️ Restored job {job_id} from disk")
        return job
    except Exception as e:
        print(f"⚠️ Could not restore job {job_id} from disk: {e}")
        return None


def _get_job(job_id: str) -> dict | None:
    """Get a job from memory, or try to restore from disk."""
    job = jobs.get(job_id)
    if job:
        return job
    return _restore_job_from_disk(job_id)


# ─── Startup: backfill job_data.json for existing clip folders ────────────────
def _backfill_existing_jobs():
    """On first startup, reconstruct job_data.json for clip folders that don't have one.
    Uses jobs_history.json metadata + files on disk."""
    if not CLIPS_DIR.exists():
        return
    history = load_job_history()
    history_map = {h["id"]: h for h in history}

    for job_dir in CLIPS_DIR.iterdir():
        if not job_dir.is_dir():
            continue
        job_id = job_dir.name
        job_file = job_dir / "job_data.json"
        if job_file.exists():
            continue  # already has persistent data

        # Scan for clip mp4 files
        mp4_files = sorted(job_dir.glob("clip_*.mp4"))
        if not mp4_files:
            continue

        hist = history_map.get(job_id, {})
        clips = []
        for mp4 in mp4_files:
            fname = mp4.name
            # Extract clip index from filename like clip_1_Title.mp4
            m = re.match(r"clip_(\d+)_(.+)\.mp4$", fname)
            if not m:
                continue
            idx = int(m.group(1))
            title = m.group(2).replace("_", " ")

            clip_info = {
                "clip_index": idx,
                "filename": fname,
                "title": title,
                "thumbnail": f"clip_{idx}_thumb.jpg" if (job_dir / f"clip_{idx}_thumb.jpg").exists() else None,
                "thumbnail_variants": [],
                "seo_file": f"clip_{idx}_seo.txt" if (job_dir / f"clip_{idx}_seo.txt").exists() else None,
            }
            # Collect thumbnail variants
            for tv in sorted(job_dir.glob(f"clip_{idx}_thumb_*.jpg")):
                clip_info["thumbnail_variants"].append({
                    "filename": tv.name,
                    "timestamp": 0,
                })

            # Try to parse SEO file for extra metadata
            seo_path = job_dir / f"clip_{idx}_seo.txt"
            if seo_path.exists():
                try:
                    seo_text = seo_path.read_text(encoding="utf-8")
                    # Extract viral score
                    vs_m = re.search(r"Viral Score:\s*(\d+)", seo_text)
                    if vs_m:
                        clip_info["viral_score"] = int(vs_m.group(1))
                    # Extract sentiment
                    sent_m = re.search(r"Sentiment:\s*(\w+)", seo_text)
                    if sent_m:
                        clip_info["sentiment"] = sent_m.group(1)
                except Exception:
                    pass

            clips.append(clip_info)

        if not clips:
            continue

        job_data = {
            "id": job_id,
            "status": "complete",
            "video_url": hist.get("video_url", ""),
            "video_info": {"title": hist.get("video_title", "Unknown Video")},
            "clips": sorted(clips, key=lambda c: c["clip_index"]),
            "created_at": hist.get("created_at", 0),
            "step": f"Restored: {len(clips)} clips",
            "progress": {"current": len(clips), "total": len(clips), "percent": 100},
        }
        try:
            with open(job_file, "w", encoding="utf-8") as f:
                json.dump(job_data, f, indent=2, default=str)
            print(f"♻️ Backfilled job_data.json for {job_id} ({len(clips)} clips)")
        except Exception as e:
            print(f"⚠️ Could not backfill {job_id}: {e}")


# ─── Periodic Cleanup ────────────────────────────────────────────────────────
def _start_cleanup_timer():
    """Run cleanup_old_jobs every 30 minutes in a background thread."""
    def _loop():
        while True:
            time.sleep(1800)  # 30 minutes
            try:
                with jobs_lock:
                    cleanup_old_jobs()
            except Exception as e:
                print(f"⚠️ Periodic cleanup error: {e}")
    t = threading.Thread(target=_loop, daemon=True)
    t.start()

_start_cleanup_timer()


# ─── ASS Writer from User-Edited Chunks ──────────────────────────────────────

def _write_ass_from_chunks(chunks: list[dict], clip_dur: float, output_path: str,
                           sub_style: str = "bold", aspect_ratio: str = "9:16",
                           speaker_detect: bool = False, sub_color: str = "",
                           stroke_color: str = "", speaker_color_map: dict = None) -> bool:
    """Write an ASS subtitle file from pre-computed/user-edited chunks.
    chunks: list of {start, end, text, speaker}
    stroke_color: hex color for outline (#RRGGBB), empty = use style default
    Returns True if file was written."""
    if sub_style == "none" or not chunks:
        return False

    def secs_to_ass(s):
        s = max(0, s)
        h = int(s // 3600)
        m = int((s % 3600) // 60)
        sec = int(s % 60)
        cs_val = int((s % 1) * 100)
        return f"{h}:{m:02d}:{sec:02d}.{cs_val:02d}"

    style_preset = SUBTITLE_STYLES.get(sub_style, SUBTITLE_STYLES["bold"])
    style_line = style_preset["style"]
    anim_type = style_preset.get("anim", "pop")
    if not style_line:
        return False

    # Apply custom primary color (font color)
    if sub_color and not speaker_detect and not speaker_color_map:
        ass_color = hex_to_ass_color(sub_color)
        parts_tmp = style_line.split(",")
        if len(parts_tmp) >= 23:
            parts_tmp[3] = ass_color
            style_line = ",".join(parts_tmp)

    # Apply custom stroke/outline color
    if stroke_color and not speaker_detect and not speaker_color_map:
        ass_stroke = hex_to_ass_color(stroke_color)
        parts_tmp = style_line.split(",")
        if len(parts_tmp) >= 23:
            parts_tmp[5] = ass_stroke
            style_line = ",".join(parts_tmp)

    # Adapt to aspect ratio
    ar_cfg = ASPECT_CONFIGS.get(aspect_ratio, ASPECT_CONFIGS["9:16"])
    parts = style_line.split(",")
    if len(parts) >= 23:
        try:
            orig_size = int(parts[2])
            parts[2] = str(int(orig_size * ar_cfg["font_scale"]))
        except (ValueError, IndexError):
            pass
        parts[21] = str(ar_cfg["margin_v"])
        style_line = ",".join(parts)

    # Detect unique speakers
    unique_speakers = sorted(set(c.get("speaker", "Speaker 1") for c in chunks if c.get("text", "").strip()))
    has_multi = len(unique_speakers) > 1 and (speaker_detect or speaker_color_map)

    if has_multi:
        speaker_style_map = {}
        all_style_lines = []
        base_parts = style_line.split(",")
        DEFAULT_SPK_HEX = ["#00ffff", "#ffff00", "#ff88ff", "#00ff88", "#ff8800", "#0088ff", "#ff0000", "#ff0088"]
        for idx, speaker in enumerate(unique_speakers):
            s_parts = list(base_parts)
            style_name = f"Speaker{idx + 1}"
            s_parts[0] = f"Style: {style_name}"
            hex_c = (speaker_color_map or {}).get(speaker, DEFAULT_SPK_HEX[idx % len(DEFAULT_SPK_HEX)])
            s_parts[3] = hex_to_ass_color(hex_c)
            if stroke_color:
                s_parts[5] = hex_to_ass_color(stroke_color)
            else:
                s_parts[5] = "&H00000000"
            all_style_lines.append(",".join(s_parts))
            speaker_style_map[speaker] = style_name
        styles_block = "\n".join(all_style_lines)
    else:
        styles_block = style_line
        speaker_style_map = {spk: "Default" for spk in unique_speakers}

    ass_content = f"""[Script Info]
Title: AI Clipper Subtitles
ScriptType: v4.00+
WrapStyle: 0
PlayResX: {ar_cfg['w']}
PlayResY: {ar_cfg['h']}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{styles_block}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for chunk in chunks:
        cs = float(chunk.get("start", 0))
        ce = float(chunk.get("end", 0))
        text = chunk.get("text", "").strip()
        speaker = chunk.get("speaker", "Speaker 1")
        if not text or cs >= ce:
            continue
        cs = max(0, min(cs, clip_dur))
        ce = max(0, min(ce, clip_dur))
        if cs >= ce:
            continue

        display_text = text.upper()
        chunk_dur_ms = int((ce - cs) * 1000)
        style_name = speaker_style_map.get(speaker, "Default")
        if anim_type == "karaoke":
            animated_text = build_subtitle_animation("karaoke", display_text, chunk_dur_ms)
        else:
            anim_tag = build_subtitle_animation(anim_type, display_text, chunk_dur_ms)
            animated_text = f"{anim_tag}{display_text}"
        events.append(f"Dialogue: 0,{secs_to_ass(cs)},{secs_to_ass(ce)},{style_name},,0,0,0,,{animated_text}")

    if not events:
        return False

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(ass_content)
        f.write("\n".join(events))
        f.write("\n")
    return True


# ─── Job History ──────────────────────────────────────────────────────────────
def load_job_history():
    """Load completed jobs from disk."""
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_to_history(job: dict):
    """Append a completed job summary to history file."""
    history = load_job_history()
    vi = job.get("video_info") or {}
    summary = {
        "id": job["id"],
        "video_url": job.get("video_url", ""),
        "video_title": vi.get("title", "Unknown Video"),
        "clip_count": len(job.get("clips", [])),
        "created_at": job.get("created_at", time.time()),
        "completed_at": time.time(),
    }
    # Avoid duplicates
    history = [h for h in history if h["id"] != summary["id"]]
    history.insert(0, summary)
    # Keep last 50
    history = history[:50]
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=2)
    except Exception as e:
        print(f"⚠️ Could not save history: {e}")


def _build_experiment_row(job: dict, outcome: str) -> dict:
    """Build one thesis-friendly experiment row from current job state."""
    created_at = float(job.get("created_at") or time.time())
    finished_at = time.time()
    selected_clip_count = len(job.get("_selected_clips", []))
    if not selected_clip_count and isinstance(job.get("_webhook_num_selected"), int):
        selected_clip_count = job.get("_webhook_num_selected")

    vi = job.get("video_info") or {}
    return {
        "job_id": job.get("id", ""),
        "outcome": outcome,
        "status": job.get("status", ""),
        "source_type": job.get("source_type", "youtube"),
        "video_url": job.get("video_url", ""),
        "video_title": vi.get("title", ""),
        "requested_num_clips": job.get("requested_num_clips", ""),
        "requested_clip_duration": job.get("requested_clip_duration", ""),
        "selected_clip_count": selected_clip_count,
        "rendered_clip_count": len(job.get("clips", [])),
        "sub_style": job.get("sub_style", ""),
        "aspect_ratio": job.get("aspect_ratio", ""),
        "sub_language": job.get("sub_language", ""),
        "source_lang": job.get("source_lang", job.get("requested_source_lang", "auto")),
        "speech_model": job.get("speech_model", job.get("requested_speech_model", "")),
        "watermark": bool(job.get("watermark", False)),
        "speaker_detect": bool(job.get("speaker_detect", False) or job.get("_speaker_detect", False)),
        "crop_style": job.get("crop_style", ""),
        "funny_edit": job.get("funny_edit", ""),
        "dead_air_skip": bool(job.get("dead_air_skip", False)),
        "curiosity_loop": bool(job.get("curiosity_loop", False)),
        "jump_cut": bool(job.get("jump_cut", False)),
        "emoji_subtitles": bool(job.get("emoji_subtitles", False)),
        "custom_prompt_used": bool(job.get("requested_custom_prompt", "")),
        "created_at": created_at,
        "finished_at": finished_at,
        "elapsed_seconds": round(max(0.0, finished_at - created_at), 2),
        "error": job.get("error", ""),
    }


def log_experiment_once(job: dict, outcome: str):
    """Persist one experiment row per job to JSONL; safe to call multiple times."""
    if job.get("_experiment_logged"):
        return
    row = _build_experiment_row(job, outcome)
    line = json.dumps(row, ensure_ascii=False)
    with experiments_lock:
        try:
            with open(EXPERIMENT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            job["_experiment_logged"] = True
        except Exception as e:
            print(f"⚠️ Could not save experiment log: {e}")


def load_experiment_logs(limit: int = 200) -> list[dict]:
    """Load experiment rows (newest first) for API and CSV export."""
    if not EXPERIMENT_LOG_FILE.exists():
        return []

    rows = []
    with experiments_lock:
        try:
            with open(EXPERIMENT_LOG_FILE, "r", encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        rows.append(json.loads(raw))
                    except Exception:
                        continue
        except Exception:
            return []

    rows.sort(key=lambda r: float(r.get("finished_at", r.get("created_at", 0)) or 0), reverse=True)
    if limit and limit > 0:
        rows = rows[:limit]
    return rows


def cleanup_old_jobs(max_age_seconds=86400):
    """Remove jobs older than max_age_seconds (default 24 hours) and delete their clip files.
    Only clean up jobs that are in a terminal state (complete/error/cancelled).
    Jobs still in progress are never cleaned regardless of age."""
    now = time.time()
    terminal_states = {"complete", "error", "cancelled", "failed"}
    expired = [
        jid for jid, j in jobs.items()
        if now - j.get("created_at", now) > max_age_seconds
        and j.get("status", "") in terminal_states
    ]
    for jid in expired:
        # Delete clip files
        clip_dir = CLIPS_DIR / jid
        if clip_dir.exists():
            shutil.rmtree(clip_dir, ignore_errors=True)
        # Delete downloaded source video
        dl_path = DOWNLOADS_DIR / f"{jid}.mp4"
        if dl_path.exists():
            dl_path.unlink(missing_ok=True)
        del jobs[jid]
    if expired:
        print(f"🧹 Cleaned up {len(expired)} old job(s)")


def generate_thumbnail(clip_path: str, output_path: str, clip_duration: float) -> bool:
    """Extract a frame from the clip at ~30% as a JPEG thumbnail."""
    seek_time = max(0.5, clip_duration * 0.3)
    cmd = [
        "ffmpeg", "-y",
        "-ss", str(seek_time),
        "-i", clip_path,
        "-vframes", "1",
        "-q:v", "2",
        output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    return os.path.exists(output_path)


def generate_thumbnail_variants(clip_path: str, output_dir: str, clip_index: int,
                                 clip_duration: float, count: int = 4) -> list:
    """Generate multiple thumbnail variants at different timestamps for A/B selection."""
    variants = []
    for i in range(count):
        pct = (i + 1) / (count + 1)
        seek_time = max(0.5, clip_duration * pct)

        thumb_filename = f"clip_{clip_index}_thumb_{i + 1}.jpg"
        thumb_path = os.path.join(output_dir, thumb_filename)

        cmd = [
            "ffmpeg", "-y",
            "-ss", str(seek_time),
            "-i", clip_path,
            "-vframes", "1",
            "-q:v", "2",
            thumb_path,
        ]
        subprocess.run(cmd, capture_output=True, text=True)
        if os.path.exists(thumb_path):
            variants.append({
                "filename": thumb_filename,
                "timestamp": round(seek_time, 1),
                "index": i + 1,
            })
    return variants


# ─── SEO File Generator ───────────────────────────────────────────────────────
def generate_seo_file(clip_data: dict, output_path: str, video_title: str, channel_name: str):
    """Generate a .txt file with SEO data, community post, and A/B titles for a clip."""
    lines = []
    lines.append(f"═══ SEO DATA FOR: {clip_data.get('title', 'Clip')} ═══")
    lines.append(f"Source: {video_title}")
    lines.append(f"Channel: {channel_name}")
    lines.append("")

    # Viral score
    vs = clip_data.get("viral_score", clip_data.get("score", 0))
    vr = clip_data.get("viral_reason", "")
    sentiment = clip_data.get("sentiment", "")
    lines.append(f"🔥 Viral Score: {vs}/100")
    if vr:
        lines.append(f"   Reason: {vr}")
    if sentiment:
        lines.append(f"🎭 Sentiment: {sentiment}")
    lines.append("")

    # Primary titles
    lines.append("═══ TITLES ═══")
    lines.append(f"EN: {clip_data.get('social_title', clip_data.get('title', ''))}")
    lines.append(f"ID: {clip_data.get('social_title_id', '')}")
    lines.append("")

    # A/B Title variants
    variants = clip_data.get("title_variants", [])
    if variants:
        lines.append("═══ A/B TITLE VARIANTS ═══")
        for j, v in enumerate(variants, 1):
            lines.append(f"  {j}. {v}")
        lines.append("")

    # Hook text
    hook = clip_data.get("hook_text", "")
    if hook:
        lines.append(f"═══ HOOK TEXT (first 2 sec) ═══")
        lines.append(f"  {hook}")
        lines.append("")

    # Context card
    ctx = clip_data.get("context_card")
    if ctx:
        lines.append(f"═══ CONTEXT CARD ═══")
        lines.append(f"  {ctx}")
        lines.append("")

    # SEO Description
    desc = clip_data.get("seo_description", "")
    if desc:
        lines.append("═══ YOUTUBE DESCRIPTION ═══")
        lines.append(desc)
        lines.append("")
        lines.append(f"📺 Original video: {video_title}")
        lines.append(f"🎬 Channel: @{channel_name}")
        lines.append("")

    # Captions
    lines.append("═══ CAPTIONS ═══")
    lines.append(f"EN: {clip_data.get('caption', '')}")
    lines.append(f"ID: {clip_data.get('caption_id', '')}")
    lines.append("")

    # Tags
    tags = clip_data.get("seo_tags", [])
    if tags:
        lines.append("═══ YOUTUBE TAGS ═══")
        lines.append(", ".join(tags))
        lines.append("")

    # Niche hashtags
    niche = clip_data.get("niche_hashtags", [])
    if niche:
        lines.append("═══ NICHE HASHTAGS ═══")
        lines.append(" ".join(niche))
        lines.append("")

    # Community post
    cp = clip_data.get("community_post", "")
    if cp:
        lines.append("═══ COMMUNITY POST ═══")
        lines.append(cp)
        lines.append("")

    # Best posting time
    bpt = clip_data.get("best_posting_time", {})
    if bpt:
        lines.append("═══ BEST POSTING TIME ═══")
        for platform, time_str in bpt.items():
            lines.append(f"  {platform.upper()}: {time_str}")
        lines.append("")

    # Engagement prediction
    ep = clip_data.get("engagement_prediction", {})
    if ep:
        lines.append("═══ ENGAGEMENT PREDICTION ═══")
        lines.append(f"  💬 Comments: {ep.get('comments_potential', 'N/A')}")
        lines.append(f"  🔄 Shares: {ep.get('share_potential', 'N/A')}")
        lines.append(f"  📌 Saves: {ep.get('save_potential', 'N/A')}")
        hook = ep.get("predicted_hook", "")
        if hook:
            lines.append(f"  🎯 Hook: {hook}")
        lines.append("")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return True


# ─── Credits / Attribution Overlay ────────────────────────────────────────────
def add_credits_overlay(subtitle_path: str, channel_name: str, clip_duration: float,
                        ar_cfg: dict):
    """Add a credits line to the ASS subtitle file: '📺 Original: @ChannelName'.
    Shows for the first 4 seconds at the top of the video."""
    if not channel_name or not os.path.exists(subtitle_path):
        return

    # Build credits dialogue line (top-center, smaller font, semi-transparent)
    def secs_to_ass(s):
        s = max(0, s)
        h = int(s // 3600)
        m = int((s % 3600) // 60)
        sec = int(s % 60)
        cs_val = int((s % 1) * 100)
        return f"{h}:{m:02d}:{sec:02d}.{cs_val:02d}"

    credit_text = f"📺 @{channel_name}"
    font_size = int(ar_cfg.get("w", 1080) * 0.032)
    show_dur = min(4.0, clip_duration - 0.5)
    if show_dur < 1:
        return

    # Append a new style and dialogue to the ASS file
    credit_style = f"Style: Credit,Arial,{font_size},&H80FFFFFF,&H000000FF,&H80000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,8,20,20,20,1"
    credit_event = f"Dialogue: 1,{secs_to_ass(0)},{secs_to_ass(show_dur)},Credit,,0,0,0,,{{\\fad(300,200)}}{credit_text}"

    with open(subtitle_path, "r", encoding="utf-8") as f:
        content = f.read()

    # Insert credit style after existing styles
    content = content.replace("[Events]", f"{credit_style}\n\n[Events]")
    # Append credit event
    content = content.rstrip() + "\n" + credit_event + "\n"

    with open(subtitle_path, "w", encoding="utf-8") as f:
        f.write(content)


# ─── Dead Air Skipper ─────────────────────────────────────────────────────────
def skip_dead_air(input_path: str, output_path: str, silence_threshold: float = -35,
                  min_silence_dur: float = 1.5, speed_factor: float = 4.0):
    """Detect silent segments and speed them up to remove dead air.
    Uses ffmpeg silencedetect to find quiet parts, then builds a filter
    that speeds up those segments while keeping loud parts at normal speed."""
    # Step 1: Detect silence
    cmd = [
        "ffmpeg", "-i", input_path,
        "-af", f"silencedetect=noise={silence_threshold}dB:d={min_silence_dur}",
        "-f", "null", "-"
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    stderr = result.stderr

    # Parse silence start/end from stderr
    silence_ranges = []
    starts = re.findall(r'silence_start: ([\d.]+)', stderr)
    ends = re.findall(r'silence_end: ([\d.]+)', stderr)

    for s, e in zip(starts, ends):
        silence_ranges.append((float(s), float(e)))

    if not silence_ranges:
        # No dead air found
        shutil.copy2(input_path, output_path)
        return False

    print(f"  🔇 Found {len(silence_ranges)} silent segments, speeding them up {speed_factor}x")

    # Step 2: Build complex filter to speed up silent parts
    # Strategy: use select+setpts for each segment, then concat
    # Simpler approach: use atempo for audio + setpts for video in silent ranges
    # Even simpler: just use the between() expression with setpts
    # Simplest reliable approach: build a trim+concat filter

    segments = []
    last_end = 0.0

    # Get total duration
    probe_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", input_path]
    probe = subprocess.run(probe_cmd, capture_output=True, text=True)
    try:
        total_dur = float(json.loads(probe.stdout)["format"]["duration"])
    except Exception:
        total_dur = 9999

    seg_idx = 0
    filter_parts = []
    concat_inputs = []

    for s_start, s_end in silence_ranges:
        # Normal segment before silence
        if s_start > last_end + 0.1:
            filter_parts.append(
                f"[0:v]trim=start={last_end}:end={s_start},setpts=PTS-STARTPTS[v{seg_idx}];"
                f"[0:a]atrim=start={last_end}:end={s_start},asetpts=PTS-STARTPTS[a{seg_idx}]"
            )
            concat_inputs.append(f"[v{seg_idx}][a{seg_idx}]")
            seg_idx += 1

        # Sped-up silence segment
        atempo = min(speed_factor, 4.0)  # atempo max is 4.0
        filter_parts.append(
            f"[0:v]trim=start={s_start}:end={s_end},setpts=PTS/{speed_factor}-STARTPTS[v{seg_idx}];"
            f"[0:a]atrim=start={s_start}:end={s_end},asetpts=PTS-STARTPTS,atempo={atempo}[a{seg_idx}]"
        )
        concat_inputs.append(f"[v{seg_idx}][a{seg_idx}]")
        seg_idx += 1
        last_end = s_end

    # Final segment after last silence
    if last_end < total_dur - 0.1:
        filter_parts.append(
            f"[0:v]trim=start={last_end},setpts=PTS-STARTPTS[v{seg_idx}];"
            f"[0:a]atrim=start={last_end},asetpts=PTS-STARTPTS[a{seg_idx}]"
        )
        concat_inputs.append(f"[v{seg_idx}][a{seg_idx}]")
        seg_idx += 1

    if seg_idx == 0:
        shutil.copy2(input_path, output_path)
        return False

    filter_complex = ";".join(filter_parts)
    filter_complex += f";{''.join(concat_inputs)}concat=n={seg_idx}:v=1:a=1[outv][outa]"

    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-c:a", "aac",
        "-preset", "fast", "-crf", "18",
        "-movflags", "+faststart",
        output_path,
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  ⚠️ Dead air skip failed: {result.stderr[-200:] if result.stderr else 'unknown'}")
        shutil.copy2(input_path, output_path)
        return False
    return True


# ─── Curiosity Loop (Teaser Rewind) ──────────────────────────────────────────
def apply_curiosity_loop(input_path: str, output_path: str, teaser_duration: float = 2.5):
    """Take the last N seconds of the clip (the 'punchline'), put it at the beginning
    as a teaser, then play the full clip. Creates curiosity → viewer watches to the end.

    Result: [teaser 2.5s] → [full clip]
    The teaser gets a slight zoom + speed boost effect."""
    # Get total duration
    probe_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", input_path]
    probe = subprocess.run(probe_cmd, capture_output=True, text=True)
    try:
        total_dur = float(json.loads(probe.stdout)["format"]["duration"])
    except Exception:
        shutil.copy2(input_path, output_path)
        return False

    if total_dur < 8:  # Too short for curiosity loop
        shutil.copy2(input_path, output_path)
        return False

    teaser_start = max(0, total_dur - teaser_duration - 0.5)
    teaser_end = total_dur - 0.3

    # Build filter: teaser (zoomed, slightly sped up) + full clip
    filter_complex = (
        f"[0:v]trim=start={teaser_start}:end={teaser_end},setpts=PTS/{1.15}-STARTPTS,"
        f"crop=iw*0.85:ih*0.85:iw*0.075:ih*0.075,scale=iw*{1/0.85:.4f}:ih*{1/0.85:.4f}:flags=lanczos,"
        f"eq=brightness=0.03:saturation=1.15[teaser_v];"
        f"[0:a]atrim=start={teaser_start}:end={teaser_end},asetpts=PTS-STARTPTS,atempo=1.15[teaser_a];"
        f"[0:v]trim=start=0:end={total_dur},setpts=PTS-STARTPTS[main_v];"
        f"[0:a]atrim=start=0:end={total_dur},asetpts=PTS-STARTPTS[main_a];"
        f"[teaser_v][teaser_a][main_v][main_a]concat=n=2:v=1:a=1[outv][outa]"
    )

    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-c:a", "aac",
        "-preset", "fast", "-crf", "18",
        "-movflags", "+faststart",
        output_path,
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  ⚠️ Curiosity loop failed: {result.stderr[-200:] if result.stderr else 'unknown'}")
        shutil.copy2(input_path, output_path)
        return False

    print(f"  🔄 Curiosity loop applied: {teaser_duration}s teaser from end")
    return True


# ─── Trending Video Scanner ──────────────────────────────────────────────────
def scan_trending_videos(region: str = "ID", count: int = 15) -> list:
    """Fetch trending YouTube videos using yt-dlp."""
    try:
        _rate_limit_wait()
        url = f"https://www.youtube.com/feed/trending"
        ydl_opts = _apply_rate_limit_opts({
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "playlist_items": f"1-{count}",
            "geo_bypass_country": region,
        })
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            entries = info.get("entries", [])
            results = []
            for e in entries:
                if not e:
                    continue
                results.append({
                    "title": e.get("title", ""),
                    "url": f"https://www.youtube.com/watch?v={e.get('id', '')}",
                    "channel": e.get("uploader", e.get("channel", "")),
                    "duration": e.get("duration", 0),
                    "views": e.get("view_count", 0),
                    "thumbnail": e.get("thumbnail", ""),
                })
            return results
    except Exception as e:
        print(f"⚠️ Trending scan failed: {e}")
        return []


# ─── Emoji Subtitle Enhancement ──────────────────────────────────────────────

# Default emoji keyword map (used when Gemini doesn't provide emoji_keywords)
DEFAULT_EMOJI_MAP = {
    # Emotions
    "funny": "😂", "hilarious": "😂", "laugh": "😂", "lol": "😂", "lmao": "🤣",
    "sad": "😢", "cry": "😭", "crying": "😭", "tears": "😭",
    "angry": "😡", "mad": "😤", "furious": "🤬",
    "shocked": "😱", "shock": "😱", "surprising": "😱", "omg": "😱", "unexpected": "😮",
    "love": "❤️", "heart": "❤️", "beautiful": "💕", "cute": "🥰",
    "fire": "🔥", "hot": "🔥", "lit": "🔥", "amazing": "🔥", "insane": "🔥",
    "cool": "😎", "awesome": "🤩", "incredible": "🤩",
    "scary": "😨", "horror": "👻", "creepy": "💀",
    "think": "🤔", "confused": "😕", "what": "❓", "why": "❓",
    "money": "💰", "rich": "💰", "expensive": "💸", "million": "💰",
    "win": "🏆", "winner": "🏆", "champion": "🏆", "victory": "✌️",
    "fail": "💀", "rip": "💀", "dead": "💀", "oof": "💀",
    "food": "🍔", "eat": "🍽️", "delicious": "😋", "yummy": "😋",
    "music": "🎵", "sing": "🎤", "song": "🎶",
    "game": "🎮", "gaming": "🎮", "play": "🎮",
    "strong": "💪", "power": "⚡", "energy": "⚡",
    "smart": "🧠", "genius": "🧠", "brain": "🧠",
    "sleep": "😴", "tired": "😴", "boring": "😴",
    "party": "🎉", "celebrate": "🎉", "congrats": "🎊",
    "warning": "⚠️", "danger": "🚨", "careful": "⚠️",
    "fast": "💨", "speed": "💨", "quick": "⚡",
    "yes": "✅", "right": "✅", "correct": "✅", "true": "✅",
    "no": "❌", "wrong": "❌", "false": "❌", "stop": "🛑",
    "wait": "⏳", "hold": "✋", "pause": "⏸️",
    # Indonesian
    "lucu": "😂", "ngakak": "🤣", "wkwk": "😂", "gokil": "🤣",
    "sedih": "😢", "nangis": "😭",
    "marah": "😡", "kesel": "😤",
    "kaget": "😱", "anjir": "😱", "gila": "🤯",
    "keren": "🔥", "mantap": "🔥", "gacor": "🔥",
    "sayang": "❤️", "cinta": "💕",
    "makan": "🍔", "enak": "😋",
    "takut": "😨", "serem": "👻",
    "menang": "🏆", "kalah": "💀",
    "uang": "💰", "duit": "💰",
    "tidur": "😴", "capek": "😴", "cape": "😴",
}


def build_emoji_map(clip_data: dict) -> dict:
    """Build an emoji mapping from Gemini's emoji_keywords + defaults."""
    emoji_map = dict(DEFAULT_EMOJI_MAP)

    # Parse Gemini's emoji_keywords if available
    keywords = clip_data.get("emoji_keywords", [])
    for entry in keywords:
        if isinstance(entry, str) and " " in entry:
            parts = entry.rsplit(" ", 1)
            if len(parts) == 2:
                word, emoji = parts[0].strip().lower(), parts[1].strip()
                if emoji:  # has at least one char that could be emoji
                    emoji_map[word] = emoji

    return emoji_map


def add_emojis_to_subtitle_text(text: str, emoji_map: dict) -> str:
    """Insert relevant emojis into subtitle text based on keyword matching.
    Adds emoji AFTER the matching word. Max 2 emojis per chunk to avoid clutter."""
    words = text.split()
    result = []
    emoji_count = 0
    max_emojis = 2

    for word in words:
        result.append(word)
        if emoji_count >= max_emojis:
            continue
        clean_word = word.lower().strip(",.!?;:\"'()[]{}#@")
        if clean_word in emoji_map:
            result.append(emoji_map[clean_word])
            emoji_count += 1

    return " ".join(result)


# ─── Jump Cut Mode ────────────────────────────────────────────────────────────
def apply_jump_cuts(input_path: str, output_path: str, silence_threshold: float = -35,
                    min_silence_dur: float = 0.6):
    """Remove silent segments entirely (hard jump-cuts) for fast-paced TikTok style.
    Unlike dead_air_skip which speeds up silence, this REMOVES it completely."""
    # Step 1: Detect silence
    cmd = [
        "ffmpeg", "-i", input_path,
        "-af", f"silencedetect=noise={silence_threshold}dB:d={min_silence_dur}",
        "-f", "null", "-"
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    stderr = result.stderr

    # Parse silence ranges
    silence_ranges = []
    starts = re.findall(r'silence_start: ([\d.]+)', stderr)
    ends = re.findall(r'silence_end: ([\d.]+)', stderr)

    for s, e in zip(starts, ends):
        silence_ranges.append((float(s), float(e)))

    if not silence_ranges:
        shutil.copy2(input_path, output_path)
        return False

    # Get total duration
    probe_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", input_path]
    probe = subprocess.run(probe_cmd, capture_output=True, text=True)
    try:
        total_dur = float(json.loads(probe.stdout)["format"]["duration"])
    except Exception:
        total_dur = 9999

    # Step 2: Build filter keeping ONLY the non-silent parts
    segments = []
    last_end = 0.0

    for s_start, s_end in silence_ranges:
        if s_start > last_end + 0.05:
            segments.append((last_end, s_start))
        last_end = s_end

    # Final segment after last silence
    if last_end < total_dur - 0.05:
        segments.append((last_end, total_dur))

    if not segments:
        shutil.copy2(input_path, output_path)
        return False

    removed_dur = sum(e - s for s, e in silence_ranges)
    print(f"  ✂️ Jump cuts: removing {len(silence_ranges)} silent segments ({removed_dur:.1f}s removed)")

    # Build trim+concat filter
    filter_parts = []
    concat_inputs = []
    for idx, (seg_s, seg_e) in enumerate(segments):
        filter_parts.append(
            f"[0:v]trim=start={seg_s}:end={seg_e},setpts=PTS-STARTPTS[v{idx}];"
            f"[0:a]atrim=start={seg_s}:end={seg_e},asetpts=PTS-STARTPTS[a{idx}]"
        )
        concat_inputs.append(f"[v{idx}][a{idx}]")

    n = len(segments)
    filter_complex = ";".join(filter_parts)
    filter_complex += f";{''.join(concat_inputs)}concat=n={n}:v=1:a=1[outv][outa]"

    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-c:a", "aac",
        "-preset", "fast", "-crf", "18",
        "-movflags", "+faststart",
        output_path,
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  ⚠️ Jump cut failed: {result.stderr[-200:] if result.stderr else 'unknown'}")
        shutil.copy2(input_path, output_path)
        return False
    return True


# ─── Channel Branding Kit ─────────────────────────────────────────────────────
BRANDING_FILE = Path("branding.json")

DEFAULT_BRANDING = {
    "channel_name": "",
    "accent_color": "#8b5cf6",
    "sub_color": "#ffffff",
    "sub_style": "bold",
    "font": "Arial Black",
    "credits": True,
    "watermark": False,
    "funny_edit": "off",
    "dead_air_skip": False,
    "curiosity_loop": False,
    "jump_cut": False,
    "emoji_subtitles": False,
    "crop_style": "blur",
    "aspect_ratio": "9:16",
}


def load_branding() -> dict:
    """Load channel branding from disk."""
    if BRANDING_FILE.exists():
        try:
            with open(BRANDING_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                # Merge with defaults to ensure all keys exist
                merged = dict(DEFAULT_BRANDING)
                merged.update(data)
                return merged
        except Exception:
            pass
    return dict(DEFAULT_BRANDING)


def save_branding(data: dict):
    """Save channel branding to disk."""
    with open(BRANDING_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


# ─── #105 Webhook Notifications ──────────────────────────────────────────────
WEBHOOK_FILE = Path("webhook_config.json")

DEFAULT_WEBHOOK_CONFIG = {
    "enabled": False,
    "discord_url": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "custom_url": "",
}


def load_webhook_config() -> dict:
    """Load webhook configuration from disk."""
    if WEBHOOK_FILE.exists():
        try:
            with open(WEBHOOK_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                merged = dict(DEFAULT_WEBHOOK_CONFIG)
                merged.update(data)
                return merged
        except Exception:
            pass
    return dict(DEFAULT_WEBHOOK_CONFIG)


def save_webhook_config(data: dict):
    """Save webhook configuration to disk."""
    with open(WEBHOOK_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def send_webhook_notification(job: dict, event: str = "job_complete"):
    """Send webhook notifications to configured services.
    
    Supported events:
      - clips_selected:         User confirmed which clips to process
      - subtitle_preview_ready: Subtitles are ready for review before render
      - job_complete:           All clips rendered successfully
    """
    import urllib.request
    import urllib.error

    config = load_webhook_config()
    if not config.get("enabled"):
        return

    video_title = job.get("video_info", {}).get("title", "Unknown")
    job_id = job.get("id", "")
    status = job.get("status", "unknown")

    # Build message based on event type
    if event == "clips_selected":
        num_selected = job.get("_webhook_num_selected", 0)
        total_suggested = job.get("_webhook_total_suggested", 0)
        message = (f"🎬 AI Clipper — Clips Selected\n"
                   f"📹 {video_title}\n"
                   f"✂️ {num_selected} of {total_suggested} clips selected\n"
                   f"⏳ Processing started...\n"
                   f"🆔 {job_id}")
    elif event == "subtitle_preview_ready":
        num_clips = len(job.get("_selected_clips", []))
        message = (f"🎬 AI Clipper — Subtitle Preview Ready\n"
                   f"📹 {video_title}\n"
                   f"📝 {num_clips} clip(s) ready for subtitle review\n"
                   f"👀 Waiting for user to review & edit before rendering\n"
                   f"🆔 {job_id}")
    else:  # job_complete
        num_clips = len(job.get("clips", []))
        message = (f"🎬 AI Clipper — Job Complete!\n"
                   f"📹 {video_title}\n"
                   f"✅ {num_clips} clips created\n"
                   f"🆔 {job_id}")

    # Custom webhook payload (for generic/custom URLs)
    custom_payload_data = {
        "event": event,
        "job_id": job_id,
        "video_title": video_title,
        "status": status,
        "message": message,
    }
    if event == "clips_selected":
        custom_payload_data["clips_selected"] = job.get("_webhook_num_selected", 0)
        custom_payload_data["clips_total"] = job.get("_webhook_total_suggested", 0)
    elif event == "subtitle_preview_ready":
        custom_payload_data["clips_count"] = len(job.get("_selected_clips", []))
    else:
        custom_payload_data["clips_count"] = len(job.get("clips", []))

    print(f"  📨 Sending webhook [{event}] for job {job_id}")

    # Discord webhook
    discord_url = config.get("discord_url", "").strip()
    if discord_url:
        try:
            payload = json.dumps({"content": message}).encode("utf-8")
            req = urllib.request.Request(
                discord_url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "AI-Clipper/1.0",
                },
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
            print(f"  📨 Discord webhook sent [{event}]")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            print(f"  ⚠️ Discord webhook failed: {e} — {body}")
        except Exception as e:
            print(f"  ⚠️ Discord webhook failed: {e}")

    # Telegram bot
    tg_token = config.get("telegram_bot_token", "").strip()
    tg_chat = config.get("telegram_chat_id", "").strip()
    if tg_token and tg_chat:
        try:
            tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            # Escape markdown special chars for Telegram
            tg_text = message.replace("_", "\\_").replace("*", "\\*").replace("[", "\\[").replace("]", "\\]")
            payload = json.dumps({"chat_id": tg_chat, "text": tg_text, "parse_mode": "Markdown"}).encode("utf-8")
            req = urllib.request.Request(
                tg_url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
            print(f"  📨 Telegram webhook sent [{event}]")
        except Exception as e:
            print(f"  ⚠️ Telegram webhook failed: {e}")

    # Custom webhook (generic POST, auto-detect Discord/Slack format)
    custom_url = config.get("custom_url", "").strip()
    if custom_url:
        try:
            # Auto-detect Discord URLs and use their expected format
            if "discord.com/api/webhooks" in custom_url or "discordapp.com/api/webhooks" in custom_url:
                payload = json.dumps({"content": message}).encode("utf-8")
            elif "hooks.slack.com" in custom_url:
                payload = json.dumps({"text": message}).encode("utf-8")
            else:
                payload = json.dumps(custom_payload_data).encode("utf-8")
            req = urllib.request.Request(
                custom_url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "AI-Clipper/1.0",
                },
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
            print(f"  📨 Custom webhook sent [{event}]")
        except Exception as e:
            print(f"  ⚠️ Custom webhook failed: {e}")


# ─── #92 Smart Recap Generator ───────────────────────────────────────────────
def generate_smart_recap(transcript_text: str, video_title: str) -> dict:
    """Generate a 60-second narration recap script using Gemini AI."""
    client = get_gemini_client()

    prompt = f"""You are a professional video narrator. Your job is to create a compelling 60-second recap/summary narration script from this video.

Video Title: "{video_title}"

Transcript:
{transcript_text[:12000]}

YOUR TASK: Write a narration script that summarizes the ENTIRE video into a 60-second voiceover.

RULES:
- The narration must be 120-160 words (approximately 60 seconds when spoken)
- Start with a strong hook that grabs attention
- Cover the 3-5 most important points/moments
- End with a memorable conclusion or call-to-action
- Use conversational, engaging language
- Write in the same language as the original transcript
- Include timestamps of key moments referenced

Respond ONLY with valid JSON (no markdown, no code fences):
{{
    "recap_script": "The full narration script text here...",
    "key_moments": [
        {{"timestamp": 120.0, "label": "Key moment description"}},
        {{"timestamp": 300.0, "label": "Another key moment"}}
    ],
    "word_count": 145,
    "estimated_duration_seconds": 58,
    "language": "en",
    "hook_line": "The attention-grabbing opening line",
    "summary_bullets": ["Point 1", "Point 2", "Point 3"]
}}"""

    response = call_gemini(
        client,
        contents=prompt,
        config={
            "temperature": 0.5,
            "max_output_tokens": 4096,
            "system_instruction": "You are a professional video narrator who creates compelling recap scripts. Respond with valid JSON only.",
        },
    )

    content = response.text.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\n?", "", content)
        content = re.sub(r"\n?```$", "", content)

    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        # Try to extract JSON object
        start = content.find("{")
        end = content.rfind("}") + 1
        if start != -1 and end > start:
            result = json.loads(content[start:end])
        else:
            raise ValueError(f"Could not parse recap response: {content[:300]}")

    return result


# ─── #102 Niche Gap Finder ────────────────────────────────────────────────────
def find_niche_gaps(niche: str, competitors: list[str] = None) -> dict:
    """Use Gemini AI to analyze a niche and find content gaps and opportunities."""
    client = get_gemini_client()

    competitors_section = ""
    if competitors:
        competitors_section = f"\nCompetitor channels to analyze: {', '.join(competitors)}\n"

    prompt = f"""You are a YouTube growth strategist and niche researcher. Analyze this content niche and find untapped opportunities.

Niche: "{niche}"
{competitors_section}
YOUR TASK: Identify content gaps, underserved audiences, and viral opportunities in this niche.

Analyze and provide:
1. CONTENT GAPS: Topics that are searched but not well-covered
2. UNDERSERVED AUDIENCES: Viewer segments that existing creators ignore
3. VIRAL ANGLES: Unique content angles that could go viral
4. LOW-COMPETITION KEYWORDS: Search terms with demand but few good videos
5. COLLAB OPPORTUNITIES: Types of creators to collaborate with
6. TRENDING SUBTOPICS: Rising trends within the niche

Respond ONLY with valid JSON (no markdown, no code fences):
{{
    "niche": "{niche}",
    "content_gaps": [
        {{"topic": "Topic name", "opportunity_score": 85, "reasoning": "Why this is a gap", "suggested_titles": ["Title 1", "Title 2"]}},
        {{"topic": "Topic 2", "opportunity_score": 72, "reasoning": "Why", "suggested_titles": ["Title 1"]}}
    ],
    "underserved_audiences": [
        {{"segment": "Audience group", "size_estimate": "medium", "content_idea": "What to make for them"}}
    ],
    "viral_angles": [
        {{"angle": "The angle", "viral_potential": "high", "format": "shorts/long-form/both", "example_title": "Example"}}
    ],
    "low_competition_keywords": [
        {{"keyword": "search term", "estimated_demand": "high/medium", "competition": "low", "suggested_video": "Video idea"}}
    ],
    "collab_opportunities": [
        {{"creator_type": "Type of creator", "why": "Why this works", "content_idea": "Collab concept"}}
    ],
    "trending_subtopics": [
        {{"subtopic": "Name", "growth_direction": "rising/stable/declining", "action": "What to do"}}
    ],
    "overall_assessment": "A 2-3 sentence summary of the niche opportunity"
}}"""

    response = call_gemini(
        client,
        contents=prompt,
        config={
            "temperature": 0.6,
            "max_output_tokens": 8192,
            "system_instruction": "You are a YouTube growth strategist who helps creators find untapped content opportunities. Respond with valid, detailed JSON only. Be specific and actionable.",
        },
    )

    content = response.text.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\n?", "", content)
        content = re.sub(r"\n?```$", "", content)

    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}") + 1
        if start != -1 and end > start:
            result = json.loads(content[start:end])
        else:
            raise ValueError(f"Could not parse niche gap response: {content[:300]}")

    return result


# ─── #103 Viral Pattern Analyzer ─────────────────────────────────────────────
def analyze_viral_patterns(videos: list[dict]) -> dict:
    """Analyze a list of trending/viral videos to extract patterns using Gemini AI."""
    client = get_gemini_client()

    # Prepare video summaries for the prompt
    video_summaries = []
    for v in videos[:20]:  # Limit to 20 videos
        video_summaries.append(f"- Title: \"{v.get('title', 'N/A')}\" | Channel: {v.get('channel', 'N/A')} | Views: {v.get('views', 'N/A')} | Duration: {v.get('duration', 'N/A')}s")

    videos_text = "\n".join(video_summaries)

    prompt = f"""You are a viral content analyst who studies trends and patterns in successful YouTube videos. Analyze these trending/popular videos and extract actionable patterns.

TRENDING VIDEOS:
{videos_text}

YOUR TASK: Identify patterns, trends, and actionable insights from these videos.

Analyze:
1. TITLE PATTERNS: Common title structures, power words, patterns
2. DURATION SWEET SPOTS: Optimal video lengths
3. CONTENT THEMES: Recurring topics and themes
4. HOOK STRATEGIES: How top videos grab attention
5. FORMAT PATTERNS: Common video formats (reaction, tutorial, story, etc.)
6. POSTING PATTERNS: When these videos were likely posted
7. ENGAGEMENT DRIVERS: What makes these videos shareable

Respond ONLY with valid JSON (no markdown, no code fences):
{{
    "analysis_date": "today",
    "videos_analyzed": {len(videos[:20])},
    "title_patterns": [
        {{"pattern": "Pattern description", "frequency": "common/frequent/rare", "example": "Example title", "tip": "How to use this"}}
    ],
    "duration_insights": {{
        "average_seconds": 0,
        "sweet_spot": "30-60s or 8-12min etc",
        "recommendation": "What duration to target"
    }},
    "content_themes": [
        {{"theme": "Theme name", "prevalence": "high/medium/low", "saturation": "high/medium/low", "opportunity": "Whether to pursue"}}
    ],
    "hook_strategies": [
        {{"strategy": "Hook type", "effectiveness": "high/medium", "example": "Example hook", "template": "Reusable template"}}
    ],
    "format_breakdown": [
        {{"format": "Format name", "percentage": 30, "trending_direction": "up/stable/down"}}
    ],
    "engagement_drivers": [
        {{"driver": "What drives engagement", "impact": "high/medium/low", "how_to_apply": "Action step"}}
    ],
    "actionable_recommendations": [
        "Specific action 1",
        "Specific action 2",
        "Specific action 3"
    ],
    "overall_trend_summary": "2-3 sentence summary of what's trending and why"
}}"""

    response = call_gemini(
        client,
        contents=prompt,
        config={
            "temperature": 0.5,
            "max_output_tokens": 8192,
            "system_instruction": "You are a viral content analyst. Analyze video trends and return structured, actionable insights. Respond with valid JSON only.",
        },
    )

    content = response.text.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\n?", "", content)
        content = re.sub(r"\n?```$", "", content)

    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}") + 1
        if start != -1 and end > start:
            result = json.loads(content[start:end])
        else:
            raise ValueError(f"Could not parse viral patterns response: {content[:300]}")

    return result


def detect_face_position(video_path: str, timestamp: float = None) -> dict | None:
    """Detect the main face/speaker position in a video frame using Gemini Vision.
    Returns {"x": 0-100, "y": 0-100} percentages, or None if detection fails."""
    if not GEMINI_API_KEY:
        return None

    # Determine a good timestamp to sample
    if timestamp is None:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", video_path]
        result = subprocess.run(cmd, capture_output=True, text=True)
        try:
            duration = float(json.loads(result.stdout)["format"]["duration"])
            timestamp = duration * 0.3
        except Exception:
            timestamp = 10.0

    frame_path = video_path + "_face_detect.jpg"
    cmd = [
        "ffmpeg", "-y", "-ss", str(timestamp),
        "-i", video_path, "-vframes", "1", "-q:v", "3", frame_path,
    ]
    subprocess.run(cmd, capture_output=True, text=True)

    if not os.path.exists(frame_path):
        return None

    try:
        client = get_gemini_client()
        uploaded = client.files.upload(file=frame_path)

        response = call_gemini(
            client,
            contents=[uploaded, """Look at this video frame. Find the main person/speaker's face.
Return ONLY a JSON object with no extra text: {"x": <number>, "y": <number>}
where x and y are percentages (0-100) of the frame dimensions indicating the center of the face.
x=0 means left edge, x=100 means right edge, y=0 means top, y=100 means bottom.
If no face is found, return {"x": 50, "y": 40}."""],
            config={"temperature": 0.1, "max_output_tokens": 100},
        )

        text = response.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)

        pos = json.loads(text)

        # Clean up uploaded file
        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass

        return {
            "x": max(0, min(100, float(pos.get("x", 50)))),
            "y": max(0, min(100, float(pos.get("y", 40)))),
        }
    except Exception as e:
        print(f"⚠️ Face detection failed: {e}")
        return None
    finally:
        try:
            os.remove(frame_path)
        except Exception:
            pass


def get_active_watermark() -> str | None:
    """Return path to the current watermark file, or None."""
    for f in WATERMARK_DIR.glob("watermark.*"):
        return str(f)
    return None


def translate_segments_with_ai(segments: list[dict], target_language: str) -> list[dict]:
    """Translate transcript segments to target language using Gemini.

    Optimisations:
    - batch_size = 200 (was 80) → fewer API calls
    - In-memory cache → identical requests are served instantly
    """
    if not GEMINI_API_KEY or target_language == "original":
        return segments

    texts = [seg["text"] for seg in segments]

    # ── Check cache first ──────────────────────────────────────────────────
    cache_key = _translation_cache_key(texts, target_language)
    if cache_key in _translation_cache:
        print(f"⚡ Translation cache HIT for {target_language} ({len(texts)} segments)")
        cached = _translation_cache[cache_key]
        translated_segments = []
        for idx, seg in enumerate(segments):
            new_seg = dict(seg)
            if idx < len(cached):
                new_seg["text"] = str(cached[idx])
            translated_segments.append(new_seg)
        return translated_segments

    # ── Call Gemini in large batches ───────────────────────────────────────
    client = get_gemini_client()
    batch_size = 200          # ← was 80, now 2.5× fewer API calls
    translated_texts: list[str] = []

    total_batches = -(-len(texts) // batch_size)  # ceil division
    print(f"🌐 Translating {len(texts)} segments → {target_language} in {total_batches} batch(es)")

    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        prompt = f"""Translate each line below to {target_language}.
Return ONLY a JSON array of translated strings in the EXACT same order.
Do NOT add or remove any lines. Keep the same number of elements.

Lines:
{json.dumps(batch, ensure_ascii=False)}"""

        response = call_gemini(
            client,
            contents=prompt,
            config={"temperature": 0.1, "max_output_tokens": 16384},
        )

        text = response.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)

        try:
            translated_batch = json.loads(text)
        except json.JSONDecodeError:
            print(f"⚠️ Translation batch {i} failed to parse, using original")
            translated_batch = batch

        # Ensure same length
        if len(translated_batch) != len(batch):
            print(f"⚠️ Translation length mismatch ({len(translated_batch)} vs {len(batch)}), using original")
            translated_batch = batch

        translated_texts.extend(translated_batch)

    # ── Save to cache ──────────────────────────────────────────────────────
    _translation_cache[cache_key] = translated_texts
    # Keep cache bounded (max 50 entries)
    if len(_translation_cache) > 50:
        oldest_key = next(iter(_translation_cache))
        del _translation_cache[oldest_key]

    translated_segments = []
    for idx, seg in enumerate(segments):
        new_seg = dict(seg)
        if idx < len(translated_texts):
            new_seg["text"] = str(translated_texts[idx])
        translated_segments.append(new_seg)

    print(f"✅ Translated {len(translated_segments)} segments to {target_language}")
    return translated_segments


def extract_video_id(url: str) -> str | None:
    """Extract YouTube video ID from various URL formats."""
    patterns = [
        r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/)([a-zA-Z0-9_-]{11})",
        r"^([a-zA-Z0-9_-]{11})$",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def get_transcript(video_id: str) -> list[dict]:
    """Fetch transcript for a YouTube video, with multi-language and translation fallback.
    Retries on network errors (DNS, timeout)."""
    max_retries = 3

    for attempt in range(max_retries):
        try:
            return _fetch_transcript(video_id)
        except Exception as e:
            err_str = str(e).lower()
            is_network_error = any(k in err_str for k in ["getaddrinfo", "nameresolution", "timeout", "connectionerror", "max retries"])
            if is_network_error and attempt < max_retries - 1:
                wait = (attempt + 1) * 3  # 3s, 6s
                print(f"⚠️ Network error (attempt {attempt + 1}/{max_retries}), retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise

def _fetch_transcript(video_id: str) -> list[dict]:
    """Internal: fetch transcript with language fallback."""
    ytt_api = YouTubeTranscriptApi()

    # 1) Try fetching directly in preferred languages
    preferred_languages = ['en', 'en-US', 'en-GB', 'id', 'es', 'fr', 'de', 'pt', 'ja', 'ko', 'hi']
    try:
        transcript = ytt_api.fetch(video_id, languages=preferred_languages)
    except Exception:
        # 2) List all available transcripts and try to translate one to English
        transcript_list = ytt_api.list(video_id)
        transcript = None

        for t in transcript_list:
            if t.is_translatable:
                # Check if English is in the available translation languages
                available_codes = [lang.language_code for lang in t.translation_languages]
                if 'en' in available_codes:
                    transcript = t.translate('en').fetch()
                    break

        # 3) If no translatable transcript found, just grab the first one available
        if transcript is None:
            for t in transcript_list:
                transcript = t.fetch()
                break

        if transcript is None:
            raise Exception("No transcripts available for this video.")

    segments = []
    for entry in transcript:
        segments.append({
            "start": entry.start,
            "duration": entry.duration,
            "text": entry.text,
        })
    return segments


def fetch_word_timestamps(video_url: str) -> list[dict] | None:
    """Fetch word-level timestamps from YouTube auto-generated captions (json3 format).
    Returns list of {word, start, end} dicts in absolute seconds, or None if unavailable.
    This provides much more accurate subtitle timing than segment-level timestamps."""
    _rate_limit_wait()
    tmp_dir = tempfile.mkdtemp(prefix="ai_clipper_subs_")
    try:
        ydl_opts = _apply_rate_limit_opts({
            "writeautomaticsub": True,
            "subtitlesformat": "json3",
            "skip_download": True,
            "outtmpl": os.path.join(tmp_dir, "subs"),
            "quiet": True,
            "no_warnings": True,
        })
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(video_url, download=True)

        # Find the downloaded json3 file
        json3_files = glob.glob(os.path.join(tmp_dir, "*.json3"))
        if not json3_files:
            print("\u26a0\ufe0f No json3 auto-subs found, using segment-level timing")
            return None

        with open(json3_files[0], "r", encoding="utf-8") as f:
            data = json.load(f)

        words = []
        for event in data.get("events", []):
            event_start_ms = event.get("tStartMs", 0)
            segs = event.get("segs", [])
            if not segs:
                continue
            for seg in segs:
                text = seg.get("utf8", "").strip()
                if not text or text == "\\n" or text == "\n":
                    continue
                # Clean transcript artifacts
                text = re.sub(r'\[.*?\]', '', text).strip()
                if not text:
                    continue
                offset_ms = seg.get("tOffsetMs", 0)
                word_start = (event_start_ms + offset_ms) / 1000.0
                words.append({
                    "word": text,
                    "start": round(word_start, 3),
                })

        if not words:
            return None

        # Calculate end times: each word ends when the next one starts
        for i in range(len(words) - 1):
            words[i]["end"] = words[i + 1]["start"]
        # Last word: estimate 0.4s duration
        if words:
            words[-1]["end"] = round(words[-1]["start"] + 0.4, 3)

        # Filter out zero-duration words
        words = [w for w in words if w["end"] > w["start"]]

        print(f"\u2705 Fetched {len(words)} word-level timestamps for precise subtitles")
        return words if words else None

    except Exception as e:
        print(f"\u26a0\ufe0f Could not fetch word-level timestamps: {e}")
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ─── WhisperX Word-Level Timestamps (Forced Alignment) ────────────────────────
_whisperx_model = None  # lazy-loaded singleton
_whisperx_device = "cpu"
_whisperx_compute_type = "int8"

def _get_whisperx_model():
    """Lazy-load the WhisperX model (singleton to avoid reloading)."""
    global _whisperx_model, _whisperx_device, _whisperx_compute_type
    if _whisperx_model is None:
        try:
            import whisperx
            import torch

            # --- GPU Detection with diagnostics ---
            cuda_available = torch.cuda.is_available()
            print(f"🔍 PyTorch version: {torch.__version__}")
            print(f"🔍 CUDA available: {cuda_available}")
            if cuda_available:
                print(f"🔍 CUDA version: {torch.version.cuda}")
                print(f"🔍 GPU: {torch.cuda.get_device_name(0)}")
                vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
                print(f"🔍 VRAM: {vram_gb:.1f} GB")
            else:
                print("⚠️ CUDA not available! Check that you have the CUDA version of PyTorch:")
                print("   pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu121")
                vram_gb = 0

            _whisperx_device = "cuda" if cuda_available else "cpu"
            model_size = os.getenv("WHISPER_MODEL", "medium")

            # Auto-select compute type based on model size & VRAM
            if _whisperx_device == "cuda":
                if model_size.startswith("large") and vram_gb <= 10:
                    _whisperx_compute_type = "int8_float16"  # ~6GB VRAM for large
                elif vram_gb <= 6:
                    _whisperx_compute_type = "int8_float16"
                else:
                    _whisperx_compute_type = "float16"
            else:
                _whisperx_compute_type = "int8"

            print(f"🔄 Loading WhisperX model '{model_size}' on {_whisperx_device} ({_whisperx_compute_type})...")
            _whisperx_model = whisperx.load_model(
                model_size, _whisperx_device, compute_type=_whisperx_compute_type,
                language=os.getenv("WHISPER_LANGUAGE", None)
            )
            if _whisperx_device == "cuda":
                print(f"")
                print(f"  ┌─────────────────────────────────────────────┐")
                print(f"  │ ✅ WhisperX loaded on GPU ({torch.cuda.get_device_name(0)}) │")
                print(f"  │    Model: {model_size}, Compute: {_whisperx_compute_type:<18} │")
                print(f"  └─────────────────────────────────────────────┘")
            else:
                print(f"")
                print(f"  ┌─────────────────────────────────────────────┐")
                print(f"  │ ⚠️  WhisperX loaded on CPU (will be slow!)  │")
                print(f"  │    Model: {model_size}, Compute: {_whisperx_compute_type:<18} │")
                print(f"  └─────────────────────────────────────────────┘")
        except ImportError as ie:
            print(f"⚠️ whisperx import failed: {ie}")
            print(f"   Try: pip install whisperx")
            return None
        except Exception as e:
            print(f"⚠️ Failed to load WhisperX model on {_whisperx_device}: {e}")
            import traceback
            traceback.print_exc()
            # Fallback: try CPU with int8 if CUDA failed
            if _whisperx_device == "cuda":
                try:
                    import whisperx
                    _whisperx_device = "cpu"
                    _whisperx_compute_type = "int8"
                    model_size = os.getenv("WHISPER_MODEL", "medium")
                    print(f"🔄 Retrying WhisperX model '{model_size}' on CPU (int8)...")
                    _whisperx_model = whisperx.load_model(model_size, "cpu", compute_type="int8")
                    print(f"✅ WhisperX model loaded on CPU (fallback)")
                except Exception as e2:
                    print(f"❌ WhisperX model failed completely: {e2}")
                    return None
            else:
                return None
    return _whisperx_model


def whisper_word_timestamps(video_path: str, language: str = None) -> list[dict] | None:
    """Extract word-level timestamps from a video/audio file using WhisperX.
    WhisperX uses forced phoneme alignment (wav2vec2) for ~10-30ms precision.
    language: force language code (e.g. 'en', 'id', 'ja'). None = auto-detect.
    Returns list of {word, start, end} dicts, or None if unavailable."""
    model = _get_whisperx_model()
    if model is None:
        return None

    try:
        import whisperx

        if not os.path.exists(video_path):
            print(f"⚠️ Video file not found: {video_path}")
            return None

        file_size_mb = os.path.getsize(video_path) / (1024 * 1024)
        print(f"🎤 Transcribing with WhisperX + forced alignment... ({file_size_mb:.1f} MB)")

        # Step 1: Load audio
        audio = whisperx.load_audio(video_path)

        # Step 2: Transcribe with Whisper (force language if specified)
        transcribe_opts = {"batch_size": 16 if _whisperx_device == "cuda" else 4}
        # Priority: explicit param > env variable > auto-detect
        force_lang = language or os.getenv("WHISPER_LANGUAGE", "")
        if force_lang:
            transcribe_opts["language"] = force_lang
            print(f"  Forcing language: {force_lang}")
        result = model.transcribe(audio, **transcribe_opts)
        detected_lang = force_lang or result.get("language", "en")
        print(f"📝 WhisperX transcribed (language: {detected_lang}), aligning...")

        # Step 3: Forced alignment with wav2vec2 for precise word timestamps
        try:
            align_model, align_metadata = whisperx.load_align_model(
                language_code=detected_lang,
                device=_whisperx_device
            )
            result = whisperx.align(
                result["segments"],
                align_model,
                align_metadata,
                audio,
                _whisperx_device,
                return_char_alignments=False
            )

            # Free alignment model memory
            del align_model, align_metadata
            if _whisperx_device == "cuda":
                import torch
                torch.cuda.empty_cache()
        except ValueError as e:
            if "No default align-model for language" in str(e):
                print(f"⚠️ No alignment model for language '{detected_lang}', "
                      f"using segment-level timestamps from WhisperX transcription")
            else:
                raise

        # Step 4: Extract word-level timestamps
        words = []
        for segment in result.get("segments", []):
            seg_words = segment.get("words", [])
            if seg_words:
                # Use aligned word-level timestamps
                for w in seg_words:
                    clean_text = w.get("word", "").strip()
                    w_start = w.get("start")
                    w_end = w.get("end")
                    if not clean_text or w_start is None or w_end is None:
                        continue
                    words.append({
                        "word": clean_text,
                        "start": round(w_start, 3),
                        "end": round(w_end, 3),
                    })
            else:
                # Fallback: distribute segment text evenly as pseudo word timestamps
                seg_start = segment.get("start")
                seg_end = segment.get("end")
                seg_text = segment.get("text", "").strip()
                if not seg_text or seg_start is None or seg_end is None:
                    continue
                seg_tokens = seg_text.split()
                if not seg_tokens:
                    continue
                duration = seg_end - seg_start
                token_dur = duration / len(seg_tokens)
                for i, token in enumerate(seg_tokens):
                    words.append({
                        "word": token,
                        "start": round(seg_start + i * token_dur, 3),
                        "end": round(seg_start + (i + 1) * token_dur, 3),
                    })

        # Filter out zero-duration words
        words = [w for w in words if w["end"] > w["start"]]

        if words:
            precision = "forced-aligned" if any(
                w for seg in result.get("segments", []) for w in seg.get("words", [])
            ) else "segment-distributed"
            print(f"✅ WhisperX extracted {len(words)} word-level timestamps "
                  f"(language: {detected_lang}, precision: {precision})")
            return words
        else:
            print("⚠️ WhisperX produced no word timestamps")
            return None

    except Exception as e:
        print(f"⚠️ WhisperX transcription failed: {e}")
        import traceback
        traceback.print_exc()
        return None


# ─── Faster-Whisper (Lightweight, good for Indonesian) ────────────────────────
_faster_whisper_model = None  # lazy-loaded singleton
_faster_whisper_device = "cpu"  # track which device the model is on

def _get_faster_whisper_model():
    """Lazy-load a faster-whisper model (CTranslate2-based, very lightweight)."""
    global _faster_whisper_model, _faster_whisper_device, _whisperx_model
    import torch

    cuda_available = torch.cuda.is_available()

    # If model is cached on CPU but CUDA is available → reload on GPU
    if _faster_whisper_model is not None and _faster_whisper_device == "cpu" and cuda_available:
        print("🔄 Faster-Whisper was on CPU but GPU is available — reloading on GPU...")
        import gc
        del _faster_whisper_model
        _faster_whisper_model = None
        gc.collect()
        torch.cuda.empty_cache()

    if _faster_whisper_model is None:
        # Free WhisperX model first to make VRAM available
        if _whisperx_model is not None:
            print("🧹 Freeing WhisperX model from VRAM before loading Faster-Whisper...")
            import gc
            del _whisperx_model
            _whisperx_model = None
            gc.collect()
            if cuda_available:
                torch.cuda.empty_cache()
                time.sleep(1)  # let VRAM settle

        try:
            from faster_whisper import WhisperModel

            device = "cuda" if cuda_available else "cpu"
            model_size = os.getenv("FASTER_WHISPER_MODEL", "large-v3")

            print(f"🔍 Faster-Whisper CUDA check: torch.cuda.is_available() = {cuda_available}")
            if cuda_available:
                gpu_name = torch.cuda.get_device_name(0)
                vram_total = torch.cuda.get_device_properties(0).total_memory / (1024**3)
                vram_used = torch.cuda.memory_allocated(0) / (1024**3)
                vram_free = vram_total - vram_used
                print(f"  GPU: {gpu_name}, VRAM: {vram_used:.1f} / {vram_total:.1f} GB (free: {vram_free:.1f} GB)")
                # Auto-select compute type based on VRAM
                if vram_free >= 6:
                    compute_type = "float16"       # best quality, needs ~6GB for large-v3
                elif vram_free >= 4:
                    compute_type = "int8_float16"   # balanced, ~4GB for large-v3
                else:
                    compute_type = "int8"           # minimal VRAM
            else:
                compute_type = "int8"  # CPU always uses int8

            print(f"🔄 Loading Faster-Whisper model '{model_size}' on {device} ({compute_type})...")
            _faster_whisper_model = WhisperModel(model_size, device=device, compute_type=compute_type)
            _faster_whisper_device = device
            if device == "cuda":
                print(f"")
                print(f"  ┌──────────────────────────────────────────────────┐")
                print(f"  │ ✅ Faster-Whisper loaded on GPU ({torch.cuda.get_device_name(0)}) │")
                print(f"  │    Model: {model_size}, Compute: {compute_type:<18}      │")
                print(f"  └──────────────────────────────────────────────────┘")
            else:
                print(f"")
                print(f"  ┌──────────────────────────────────────────────────┐")
                print(f"  │ ⚠️  Faster-Whisper loaded on CPU (will be slow!) │")
                print(f"  │    Model: {model_size}, Compute: {compute_type:<18}      │")
                print(f"  └──────────────────────────────────────────────────┘")
        except ImportError as ie:
            print(f"⚠️ faster-whisper import failed: {ie}")
            print(f"   Try: pip install faster-whisper")
            return None
        except Exception as e:
            print(f"⚠️ Failed to load Faster-Whisper model on {device}: {e}")
            import traceback
            traceback.print_exc()
            # Retry: try CUDA with lower compute type first
            if cuda_available:
                for fallback_ct in ["int8_float16", "int8"]:
                    try:
                        from faster_whisper import WhisperModel
                        print(f"🔄 Retrying Faster-Whisper '{model_size}' on CUDA ({fallback_ct})...")
                        _faster_whisper_model = WhisperModel(model_size, device="cuda", compute_type=fallback_ct)
                        _faster_whisper_device = "cuda"
                        print(f"")
                        print(f"  ┌──────────────────────────────────────────────────────┐")
                        print(f"  │ ✅ Faster-Whisper loaded on GPU (fallback {fallback_ct}) │")
                        print(f"  │    Model: {model_size:<42}  │")
                        print(f"  └──────────────────────────────────────────────────────┘")
                        return _faster_whisper_model
                    except Exception:
                        continue
            # Final fallback: CPU with int8
            try:
                from faster_whisper import WhisperModel
                model_size = os.getenv("FASTER_WHISPER_MODEL", "large-v3")
                print(f"🔄 Retrying Faster-Whisper '{model_size}' on CPU (int8)...")
                _faster_whisper_model = WhisperModel(model_size, device="cpu", compute_type="int8")
                _faster_whisper_device = "cpu"
                print(f"")
                print(f"  ┌──────────────────────────────────────────────────┐")
                print(f"  │ ⚠️  Faster-Whisper FALLBACK to CPU (will be slow) │")
                print(f"  │    GPU load failed — using CPU int8              │")
                print(f"  │    Model: {model_size:<37} │")
                print(f"  └──────────────────────────────────────────────────┘")
            except Exception as e2:
                print(f"❌ Faster-Whisper model failed completely: {e2}")
                return None
    return _faster_whisper_model


def faster_whisper_word_timestamps(video_path: str, language: str = None) -> list[dict] | None:
    """Extract word-level timestamps using faster-whisper (CTranslate2).
    Lightweight and fast — ideal for Indonesian and other languages.
    language: force language code (e.g. 'id', 'en'). None = auto-detect.
    Returns list of {word, start, end} dicts, or None if unavailable."""
    model = _get_faster_whisper_model()
    if model is None:
        return None

    try:
        if not os.path.exists(video_path):
            print(f"⚠️ Video file not found: {video_path}")
            return None

        file_size_mb = os.path.getsize(video_path) / (1024 * 1024)
        print(f"🎤 Transcribing with Faster-Whisper (word_timestamps=True)... ({file_size_mb:.1f} MB)")

        # Build transcription options
        transcribe_opts = {
            "word_timestamps": True,
            "beam_size": 5,
            "vad_filter": True,
            "vad_parameters": {"min_silence_duration_ms": 500},
        }
        force_lang = language or os.getenv("WHISPER_LANGUAGE", "")
        if force_lang:
            transcribe_opts["language"] = force_lang
            print(f"  Forcing language: {force_lang}")

        segments_gen, info = model.transcribe(video_path, **transcribe_opts)
        detected_lang = force_lang or info.language
        print(f"📝 Faster-Whisper detected language: {detected_lang} (prob: {info.language_probability:.2f})")

        # Extract word-level timestamps
        words = []
        for segment in segments_gen:
            if segment.words:
                for w in segment.words:
                    clean_text = w.word.strip()
                    if not clean_text or w.start is None or w.end is None:
                        continue
                    words.append({
                        "word": clean_text,
                        "start": round(w.start, 3),
                        "end": round(w.end, 3),
                    })
            else:
                # Fallback: distribute segment text evenly
                seg_text = segment.text.strip()
                if not seg_text or segment.start is None or segment.end is None:
                    continue
                seg_tokens = seg_text.split()
                if not seg_tokens:
                    continue
                duration = segment.end - segment.start
                token_dur = duration / len(seg_tokens)
                for i, token in enumerate(seg_tokens):
                    words.append({
                        "word": token,
                        "start": round(segment.start + i * token_dur, 3),
                        "end": round(segment.start + (i + 1) * token_dur, 3),
                    })

        # Filter out zero-duration words
        words = [w for w in words if w["end"] > w["start"]]

        if words:
            print(f"✅ Faster-Whisper extracted {len(words)} word-level timestamps "
                  f"(language: {detected_lang})")
            return words
        else:
            print("⚠️ Faster-Whisper produced no word timestamps")
            return None

    except Exception as e:
        print(f"⚠️ Faster-Whisper transcription failed: {e}")
        import traceback
        traceback.print_exc()
        return None


def _free_whisper_models(keep: str = None):
    """Free GPU VRAM by unloading whisper models not currently needed.
    keep: 'whisperx' or 'faster_whisper' — the one to keep loaded."""
    global _whisperx_model, _faster_whisper_model
    import gc
    freed = False
    if keep != "whisperx" and _whisperx_model is not None:
        print("🧹 Freeing WhisperX model from VRAM...")
        del _whisperx_model
        _whisperx_model = None
        freed = True
    if keep != "faster_whisper" and _faster_whisper_model is not None:
        print("🧹 Freeing Faster-Whisper model from VRAM...")
        del _faster_whisper_model
        _faster_whisper_model = None
        freed = True
    if freed:
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                print("✅ GPU memory cache cleared")
        except Exception:
            pass


def get_word_timestamps(video_path: str, language: str = None, speech_model: str = "whisperx") -> list[dict] | None:
    """Dispatcher: pick the right speech recognition engine.
    speech_model: 'whisperx' (default, heavy, precise) or 'faster_whisper' (lightweight, fast)."""
    # Free the OTHER engine's model to avoid VRAM conflicts
    _free_whisper_models(keep=speech_model)

    import torch
    cuda_ok = torch.cuda.is_available()
    if cuda_ok:
        gpu_name = torch.cuda.get_device_name(0)
        vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
        vram_used = torch.cuda.memory_allocated(0) / (1024**3)
        vram_free = vram_gb - vram_used
        print(f"")
        print(f"╔══════════════════════════════════════════════════════════╗")
        print(f"║  🟢 WHISPER RUNNING ON: GPU (CUDA)                      ║")
        print(f"║  🎮 GPU: {gpu_name:<46} ║")
        print(f"║  💾 VRAM: {vram_used:.1f} / {vram_gb:.1f} GB (free: {vram_free:.1f} GB) {'':>18}║")
        print(f"║  ⚡ Engine: {speech_model:<44} ║")
        print(f"╚══════════════════════════════════════════════════════════╝")
    else:
        print(f"")
        print(f"╔══════════════════════════════════════════════════════════╗")
        print(f"║  🔴 WHISPER RUNNING ON: CPU (SLOW!)                     ║")
        print(f"║  ⚠️  No CUDA GPU detected — this will be very slow      ║")
        print(f"║  💡 Install CUDA PyTorch for 10x speed boost             ║")
        print(f"║  ⚡ Engine: {speech_model:<44} ║")
        print(f"╚══════════════════════════════════════════════════════════╝")
    print(f"")

    if speech_model == "faster_whisper":
        print(f"🔊 Using Faster-Whisper engine (lightweight)")
        return faster_whisper_word_timestamps(video_path, language=language)
    else:
        print(f"🔊 Using WhisperX engine (forced alignment)")
        return whisper_word_timestamps(video_path, language=language)


def format_transcript_for_ai(segments: list[dict]) -> str:
    """Format transcript segments with precise second-level timestamps."""
    lines = []
    for seg in segments:
        start = seg["start"]
        end_time = start + seg["duration"]
        lines.append(f"[{start:.1f}s-{end_time:.1f}s] {seg['text']}")
    return "\n".join(lines)


def _clean_segment_text(text: str) -> str:
    """Normalize spacing and punctuation for generated transcript segments."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return re.sub(r"\s+([,.;:!?])", r"\1", text)


def segments_from_word_timestamps(
    word_timestamps: list[dict],
    max_words: int = 18,
    max_duration: float = 8.0,
    gap_threshold: float = 0.9,
) -> list[dict]:
    """Build sentence-like transcript segments from Whisper word timestamps."""
    if not word_timestamps:
        return []

    # Keep stable ordering and valid boundaries
    words = sorted(
        [w for w in word_timestamps if w.get("end", 0) > w.get("start", 0)],
        key=lambda w: (float(w.get("start", 0)), float(w.get("end", 0))),
    )
    if not words:
        return []

    segments = []
    current = []

    def flush_current():
        if not current:
            return
        s = float(current[0]["start"])
        e = float(current[-1]["end"])
        if e <= s:
            current.clear()
            return
        text = _clean_segment_text(" ".join(str(w.get("word", "")).strip() for w in current if w.get("word")))
        if text:
            segments.append({
                "start": round(s, 3),
                "duration": round(e - s, 3),
                "text": text,
            })
        current.clear()

    for w in words:
        if not current:
            current.append(w)
            continue

        prev = current[-1]
        seg_start = float(current[0]["start"])
        next_end = float(w["end"])
        gap = float(w["start"]) - float(prev["end"])
        seg_duration = next_end - seg_start

        should_split = (
            gap >= gap_threshold
            or len(current) >= max_words
            or seg_duration >= max_duration
        )
        if should_split:
            flush_current()
        current.append(w)

    flush_current()
    return segments


def get_media_duration_seconds(media_path: str) -> float:
    """Read media duration using ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        media_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return 0.0
    try:
        return max(0.0, float((result.stdout or "0").strip()))
    except Exception:
        return 0.0


def extract_audio_from_media(media_path: str, output_path: str):
    """Extract mono AAC audio from any local media file for AI transcription fallback."""
    cmd = [
        "ffmpeg", "-y",
        "-i", media_path,
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-c:a", "aac",
        output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg audio extract error: {result.stderr[-500:] if result.stderr else 'unknown'}")


def prepare_local_video_for_pipeline(upload_path: str, pipeline_path: str):
    """Normalize uploaded local video into pipeline MP4 path (copy/remux/re-encode)."""
    if not os.path.exists(upload_path):
        raise FileNotFoundError(f"Uploaded file not found: {upload_path}")

    # Fast path: already mp4
    if Path(upload_path).suffix.lower() == ".mp4":
        if os.path.exists(pipeline_path):
            os.remove(pipeline_path)
        shutil.move(upload_path, pipeline_path)
        return

    # Try remux first (faster, no quality loss)
    remux_cmd = [
        "ffmpeg", "-y",
        "-i", upload_path,
        "-c", "copy",
        "-movflags", "+faststart",
        pipeline_path,
    ]
    remux = subprocess.run(remux_cmd, capture_output=True, text=True)
    if remux.returncode == 0 and os.path.exists(pipeline_path) and os.path.getsize(pipeline_path) > 0:
        return

    # Fallback: re-encode for broad compatibility
    encode_cmd = [
        "ffmpeg", "-y",
        "-i", upload_path,
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "19",
        "-c:a", "aac",
        "-movflags", "+faststart",
        pipeline_path,
    ]
    encoded = subprocess.run(encode_cmd, capture_output=True, text=True)
    if encoded.returncode != 0:
        raise RuntimeError(f"ffmpeg convert error: {encoded.stderr[-500:] if encoded.stderr else 'unknown'}")


def download_audio_only(video_url: str, output_dir: str, filename_base: str) -> str:
    """Download only the audio track from a YouTube video (fast, small file).
    Returns the path to the downloaded audio file."""
    _rate_limit_wait()
    output_template = os.path.join(output_dir, filename_base + ".%(ext)s")
    ydl_opts = _apply_rate_limit_opts({
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best[height<=480]/best",
        "outtmpl": output_template,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 60,
        "retries": 10,
        "fragment_retries": 10,
        "retry_sleep_functions": {"http": lambda n: min(2 ** n, 30), "fragment": lambda n: min(2 ** n, 30)},
        "file_access_retries": 5,
    })
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([video_url])

    # Find the actual downloaded file (extension may vary)
    pattern = os.path.join(output_dir, filename_base + ".*")
    files = glob.glob(pattern)
    audio_extensions = ('.m4a', '.webm', '.opus', '.ogg', '.mp3', '.wav', '.aac')
    for f in files:
        if f.lower().endswith(audio_extensions):
            return f
    if files:
        return files[0]
    raise Exception("Audio download failed — no output file found")


def transcribe_with_gemini(audio_path: str) -> list[dict]:
    """Transcribe audio using Gemini AI. Returns segments with start, duration, text."""
    client = get_gemini_client()

    print(f"📤 Uploading audio to Gemini for transcription...")
    uploaded_file = client.files.upload(file=audio_path)

    # Wait for file to be processed
    while uploaded_file.state and str(uploaded_file.state) == "PROCESSING":
        print("⏳ Waiting for audio processing...")
        time.sleep(3)
        uploaded_file = client.files.get(name=uploaded_file.name)

    prompt = """Transcribe this audio completely with precise timestamps.

Return ONLY a JSON array. Each element must have:
- "start": start time in seconds (float)
- "duration": duration in seconds (float)
- "text": the transcribed text for that segment

Rules:
- Keep each segment between 3-10 seconds long
- Segments must cover the ENTIRE audio without gaps
- Use the ORIGINAL language of the audio (do NOT translate)
- Be very precise with timestamps
- Include every word spoken

Example:
[
  {"start": 0.0, "duration": 4.5, "text": "Hello everyone welcome to the show"},
  {"start": 4.5, "duration": 3.2, "text": "today we are going to talk about"}
]

Return ONLY the JSON array, nothing else."""

    print("🎙️ Transcribing audio with Gemini AI...")
    response = call_gemini(
        client,
        contents=[uploaded_file, prompt],
        config={
            "temperature": 0.1,
            "max_output_tokens": 65536,
        },
    )

    text = response.text.strip()

    # Remove markdown code block if present
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    # Parse JSON (handle possible truncation like analyze_with_ai)
    try:
        segments = json.loads(text)
    except json.JSONDecodeError:
        # Try to recover truncated JSON
        if not text.endswith("]"):
            # Find the last complete object
            last_brace = text.rfind("}")
            if last_brace > 0:
                text = text[:last_brace + 1] + "]"
                segments = json.loads(text)
            else:
                raise Exception("Gemini returned invalid transcription format")
        else:
            raise

    # Validate and clean segments
    clean_segments = []
    for seg in segments:
        if isinstance(seg, dict) and "start" in seg and "text" in seg:
            clean_segments.append({
                "start": float(seg["start"]),
                "duration": float(seg.get("duration", 5.0)),
                "text": str(seg["text"]).strip(),
            })

    if not clean_segments:
        raise Exception("Gemini transcription returned no valid segments")

    # Clean up uploaded file from Gemini
    try:
        client.files.delete(name=uploaded_file.name)
    except Exception:
        pass

    print(f"✅ Transcribed {len(clean_segments)} segments from audio")
    return clean_segments


def diarize_speakers_with_ai(segments: list[dict], video_title: str) -> list[dict]:
    """Use Gemini to identify different speakers in transcript segments.
    Returns segments with 'speaker' field added (e.g. 'Speaker 1', 'Speaker 2')."""
    client = get_gemini_client()

    # Build transcript text with indices for mapping back
    lines = []
    for i, seg in enumerate(segments):
        lines.append(f"[{i}] [{seg['start']:.1f}s] {seg['text']}")

    transcript_block = "\n".join(lines)

    prompt = f"""You are a speaker diarization expert. Analyze this transcript and identify which speaker is talking in each segment.

Video Title: "{video_title}"

Transcript (each line has [index] [timestamp] text):
{transcript_block}

RULES:
- Identify different speakers by analyzing speech patterns, topic shifts, conversation flow, and contextual clues
- Assign each segment a speaker label: "Speaker 1", "Speaker 2", etc.
- VTubers and streamers often have collabs — look for dialogue patterns, different personalities, or conversation turns
- If only one person is speaking throughout, assign all segments to "Speaker 1"
- Be consistent — the same speaker should always get the same label
- Maximum 8 speakers

Return ONLY a JSON array mapping segment index to speaker:
[
  {{"index": 0, "speaker": "Speaker 1"}},
  {{"index": 1, "speaker": "Speaker 2"}},
  {{"index": 2, "speaker": "Speaker 1"}}
]

Return the FULL list for ALL {len(segments)} segments. No markdown, no code fences."""

    try:
        response = call_gemini(
            client,
            contents=prompt,
            config={
                "temperature": 0.2,
                "max_output_tokens": 65536,
                "system_instruction": "You are a speaker diarization expert. Return valid JSON only.",
            },
        )

        content = response.text.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\n?", "", content)
            content = re.sub(r"\n?```$", "", content)

        try:
            diarization = json.loads(content)
        except json.JSONDecodeError:
            # Try to recover
            bracket_pos = content.find('[')
            if bracket_pos != -1:
                content = content[bracket_pos:]
                if ']' not in content:
                    content += ']'
                last_brace = content.rfind('}')
                if last_brace != -1:
                    content = content[:last_brace + 1].rstrip().rstrip(',') + ']'
                diarization = json.loads(content)
            else:
                raise

        # Build index -> speaker map
        speaker_map = {}
        for entry in diarization:
            idx = entry.get("index", -1)
            speaker = entry.get("speaker", "Speaker 1")
            speaker_map[idx] = speaker

        # Apply speaker labels to segments
        result_segments = []
        unique_speakers = set()
        for i, seg in enumerate(segments):
            new_seg = dict(seg)
            new_seg["speaker"] = speaker_map.get(i, "Speaker 1")
            unique_speakers.add(new_seg["speaker"])
            result_segments.append(new_seg)

        print(f"✅ Speaker diarization complete: {len(unique_speakers)} speakers detected")
        return result_segments

    except Exception as e:
        print(f"⚠️ Speaker diarization failed: {e}, assigning all to Speaker 1")
        return [dict(seg, speaker="Speaker 1") for seg in segments]


def get_video_context_from_google(video_title: str, channel_name: str, video_id: str) -> str:
    """Use Gemini with Google Search grounding to research the video, channel, and topic.
    Returns a context string with relevant background information."""
    try:
        client = get_gemini_client()
        search_query = f"""Research the following YouTube video and its creator to provide useful context:

Video Title: "{video_title}"
Channel: "{channel_name}"
YouTube Video ID: {video_id}

Please search Google and provide:
1. **About the Creator/Channel**: Who is this person/channel? What are they known for? What's their niche/audience?
2. **Video Context**: What is this video about? Any trending topics, events, or controversies related to it?
3. **Audience & Niche**: What kind of audience watches this channel? What content style do they prefer?
4. **Viral Potential**: What topics from this creator/niche tend to go viral? What are current trending topics in this space?
5. **Clip Strategy**: Based on the creator's style and audience, what types of moments (funny, dramatic, educational, controversial) tend to perform best as short-form clips?

Provide a concise but information-rich summary (max 500 words). Focus on facts that would help a clip editor choose the BEST viral moments."""

        print(f"🔍 Google Grounding: Researching '{video_title}' by '{channel_name}'...")
        response = call_gemini(
            client,
            contents=search_query,
            config={
                "temperature": 0.3,
                "max_output_tokens": 2048,
                "tools": [genai_types.Tool(google_search=genai_types.GoogleSearch())],
            },
        )
        context = response.text.strip()
        print(f"✅ Google Grounding: Got {len(context)} chars of context")
        return context
    except Exception as e:
        print(f"⚠️ Google Grounding failed (non-fatal): {e}")
        return ""


def analyze_with_ai(transcript_text: str, video_title: str, num_clips: int = 5, clip_duration: str = "30-90", custom_prompt: str = "", google_context: str = "") -> list[dict]:
    """Use Gemini 2.5 Flash to analyze transcript and find the best clip moments."""
    client = get_gemini_client()

    # Parse min duration from clip_duration string (e.g. "30-90" -> 30)
    try:
        min_dur = int(clip_duration.split('-')[0])
    except (ValueError, IndexError):
        min_dur = 30
    min_dur = max(min_dur, 20)  # absolute minimum 20 seconds

    # Build optional custom instructions section
    custom_section = ""
    if custom_prompt:
        custom_section = f"\nADDITIONAL USER INSTRUCTIONS (follow these carefully):\n{custom_prompt}\n"

    # Build Google grounding context section
    google_section = ""
    if google_context:
        google_section = f"""\n\n=== BACKGROUND RESEARCH (from Google) ===
The following context was gathered from Google Search about this video and creator.
Use this information to make BETTER clip selections — understanding the creator's style,
audience preferences, and what tends to go viral in this niche:

{google_context}
=== END BACKGROUND RESEARCH ===\n"""

    prompt = f"""You are a world-class short-form video editor who creates viral TikTok, YouTube Shorts, and Instagram Reels content. Your job is to find the {num_clips} absolute BEST moments from this video that will hook viewers instantly.
{google_section}
Video Title: "{video_title}"

The transcript below has PRECISE timestamps in seconds format [start-end] for every line.
Use these timestamps to set accurate clip boundaries.

Transcript:
{transcript_text}

YOUR TASK: Identify the {num_clips} most CLIP-WORTHY moments. Think like a viral content creator.

WHAT MAKES A GREAT CLIP:
- A complete story arc or thought (beginning, middle, end)
- Strong emotional hook in the first 3 seconds
- Surprising revelations, plot twists, or "aha" moments
- Funny or dramatic moments that make people stop scrolling
- Controversial or thought-provoking statements
- Personal stories with emotional weight
- Motivational or inspirational quotes
- Moments where the speaker gets passionate/animated

ANTI-HANGING / CONTEXT RULES (THIS IS THE MOST CRITICAL RULE):
Viewers complain when clips feel "cut off" or "hanging". To avoid this:
1. **NEVER start mid-sentence or mid-thought.** Always start at the BEGINNING of a topic/story/argument.
   Include the setup/introduction so viewers understand the context.
2. **NEVER end mid-sentence, mid-argument, or before the conclusion.** Always end AFTER:
   - The punchline is delivered
   - The point/argument is concluded
   - The reaction/response is complete
   - There is a natural pause or topic change
3. **Include full context:** If someone asks a question, include both the question AND the full answer.
   If someone tells a story, include the setup, buildup, AND conclusion.
4. **Buffer rule:** Add 5-8 seconds of "breathing room" BEFORE the main content starts (intro/setup)
   and 3-5 seconds AFTER the conclusion (reaction/pause) to avoid abrupt cuts.
5. **The "stranger test":** A person who has NEVER seen this video must be able to watch the clip
   and fully understand what's happening, what the point is, and feel satisfied (not confused) at the end.
6. **If in doubt, make the clip LONGER, not shorter.** It's much better to have a 90-second complete clip
   than a 45-second clip that leaves viewers confused.
7. **Look for natural boundaries:** Topic changes, questions, "so basically...", "the thing is...",
   "let me tell you...", laughter/applause, or silence gaps are great start/end points.

TIMESTAMP RULES (VERY IMPORTANT):
- Use the EXACT second values from the transcript timestamps
- "start" = the timestamp of the FIRST transcript line of the clip (including context/setup)
- "end" = the END timestamp of the LAST transcript line of the clip (including conclusion/reaction)
- Each clip MUST be between {clip_duration} seconds long
- MINIMUM {min_dur} seconds per clip — NO EXCEPTIONS
- When the moment is great but short, expand by including more buildup before and reaction after

CLIP QUALITY RULES:
- Each clip must make sense WITHOUT any other context — a stranger should understand it
- The clip should have a clear POINT or PUNCHLINE that is fully delivered
- Avoid starting mid-conversation without context
- Avoid ending abruptly — ALWAYS find a natural stopping point where the thought is COMPLETE
- If the best moment is short, include surrounding buildup and reaction
- Space clips across the video — don't cluster them together
- Every clip must be genuinely interesting AND self-contained

CRITICAL RULE — CLIP COUNT:
- You MUST return EXACTLY {num_clips} clips. No more, no less.
- Do NOT skip clips just because the required duration is long — expand the context, include more buildup/reaction to meet the duration.
- If the video is short, you may allow slight overlap between clips, but still return EXACTLY {num_clips} clips.
- NEVER return fewer than {num_clips} clips. This is a hard requirement.

NAMING RULE (VERY IMPORTANT):
- In titles and captions, ALWAYS use the ACTUAL NAME of the person/channel/creator from the video (e.g. "Kronii", "Zeta", "Felix Siauw", "Mrbeast", etc.)
- Extract the name from the video title or the transcript context
- NEVER use generic terms like "streamer", "creator", "content creator", "YouTuber", "speaker", "host", "pembicara", "narasumber", "si ini"
- If multiple people are talking, identify each by their actual name when possible
- The video title "{video_title}" usually contains the channel/person name — USE IT
{custom_section}
Respond ONLY with a valid JSON array (no markdown, no code fences):
[
  {{
    "title": "Short Catchy Title",
    "start": 120.0,
    "end": 180.0,
    "description": "Brief reason this is clip-worthy",
    "score": 8,
    "social_title": "Judul YouTube Shorts yang santai, lucu, clickbait, pakai bahasa gaul anak muda (with emojis, max 80 chars)",
    "caption": "Caption YouTube yang fun dan santai: pakai bahasa gaul, humor, 2-3 kalimat pendek, ajakan subscribe/like, dan 5-8 hashtag trending",
    "social_title_id": "Judul YouTube Shorts bahasa Indonesia gaul, lucu, bikin penasaran (pakai emoji, maks 80 karakter)",
    "caption_id": "Caption YouTube bahasa Indonesia yang santai dan kocak, pakai bahasa anak muda/slang, 2-3 kalimat, ajakan subscribe, dan 5-8 hashtag relevan",
    "viral_score": 85,
    "viral_reason": "Why this clip will go viral (1 sentence)",
    "sentiment": "shock/funny/wholesome/controversial/dramatic/inspirational/sad/angry",
    "context_card": "Optional dramatic context overlay text like '3 hours earlier...' or 'he didn't know yet...' or null if not needed",
    "hook_text": "Short punchy hook for first 2 seconds: 'WAIT FOR IT 😱' or 'HE ACTUALLY SAID THIS??'",
    "title_variants": ["Alt Title 1", "Alt Title 2", "Alt Title 3"],
    "seo_tags": ["tag1", "tag2", "tag3", "... 15-20 YouTube search tags for discoverability"],
    "seo_description": "Full YouTube video description (200-400 chars): hook line, brief summary, call to action, credit to original creator",
    "community_post": "YouTube community post text to promote this clip: engaging question or teaser with emojis, 2-3 sentences",
    "niche_hashtags": ["#lowCompetition1", "#lowCompetition2", "... 5-8 niche-specific hashtags with lower competition but relevant audience"],
    "best_posting_time": {{"tiktok": "Day HH:MM timezone", "youtube": "Day HH:MM timezone", "instagram": "Day HH:MM timezone"}},
    "engagement_prediction": {{"comments_potential": "high/medium/low", "share_potential": "high/medium/low", "save_potential": "high/medium/low", "predicted_hook": "why people will engage"}},
    "emoji_keywords": ["keyword1 emoji1", "keyword2 emoji2", "... 5-10 word→emoji mappings for subtitle enhancement, e.g. 'funny 😂', 'love ❤️', 'shocked 😱', 'fire 🔥'"]
  }}
]"""

    response = call_gemini(
        client,
        contents=prompt,
        config={
            "temperature": 0.4,
            "max_output_tokens": 65536,
            "system_instruction": "You are a Gen-Z content creator and YouTube SEO expert who makes viral Shorts. Your style is casual, funny, uses trendy slang. ALWAYS use the actual name of the person/channel (e.g. 'Kronii', 'Zeta', 'Felix Siauw') — NEVER say 'streamer', 'creator', 'YouTuber'. YOUR #1 PRIORITY: Every clip must be SELF-CONTAINED and COMPLETE. Never cut mid-thought, mid-sentence, or mid-argument. Always include the full setup/question AND the full answer/punchline/conclusion. Viewers must NEVER feel the clip is 'hanging' or 'cut off'. When in doubt, make clips LONGER to include full context. Respond with valid, complete JSON only. For viral_score, rate 1-100 honestly based on hook strength, emotional impact, shareability. For sentiment, pick the dominant emotion. For context_card, only include if the moment benefits from dramatic context (otherwise null). For hook_text, write what would appear as big text in first 2 seconds to stop scrolling. For seo_tags, include mix of broad and niche tags. For title_variants, give 3 genuinely different angles/framings. For niche_hashtags, find specific hashtags relevant to the topic with lower competition. For best_posting_time, suggest platform-specific optimal upload times based on the content niche and target audience (use WIB/Jakarta timezone for Indonesian content). For engagement_prediction, honestly assess comment/share/save potential and explain why. For emoji_keywords, provide word-to-emoji mappings relevant to the clip content for subtitle enhancement. Keep titles under 8 words and descriptions under 15 words. Use precise timestamps.",
        },
    )

    content = response.text.strip()
    # Strip markdown code fences if present
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\n?", "", content)
        content = re.sub(r"\n?```$", "", content)

    # Sanitise common LLM JSON issues (literal newlines inside strings, trailing commas)
    content = sanitize_llm_json(content)

    # Try parsing as-is first
    try:
        clips = json.loads(content)
    except json.JSONDecodeError:
        # Try to salvage truncated JSON
        json_str = content

        # Find the start of the JSON array
        bracket_pos = json_str.find('[')
        if bracket_pos == -1:
            raise ValueError(f"No JSON array found in AI response. Raw:\n{content[:500]}")
        json_str = json_str[bracket_pos:]

        # Try with closing bracket if missing
        if ']' not in json_str:
            json_str = json_str + ']'

        # Try parsing
        try:
            clips = json.loads(json_str)
        except json.JSONDecodeError:
            # Remove the last incomplete object and try again
            # Find the last complete object (ends with })
            last_complete = json_str.rfind('}')
            if last_complete != -1:
                # Take everything up to and including the last complete }
                json_str = json_str[:last_complete + 1]
                # Remove any trailing comma
                json_str = json_str.rstrip().rstrip(',')
                # Close the array
                json_str = json_str + ']'
                try:
                    clips = json.loads(json_str)
                except json.JSONDecodeError:
                    raise ValueError(f"Could not parse AI response as JSON after recovery. Raw:\n{content[:500]}")
            else:
                raise ValueError(f"Could not parse AI response as JSON. Raw:\n{content[:500]}")

    if not clips:
        raise ValueError("AI returned an empty clip list.")

    # Post-process: enforce minimum clip duration and add breathing room
    for clip in clips:
        duration = clip.get("end", 0) - clip.get("start", 0)
        if duration < min_dur:
            # Expand the clip to meet minimum duration
            needed = min_dur - duration
            # Add more context before (40%) and after (60%) — ending buffer matters more
            clip["start"] = max(0, clip["start"] - needed * 0.4)
            clip["end"] = clip["end"] + needed * 0.6

        # Always add a small safety buffer to avoid abrupt cuts
        # 2s before for intro breathing room, 3s after for conclusion
        clip["start"] = max(0, clip["start"] - 2)
        clip["end"] = clip["end"] + 3

    # Retry if AI returned fewer clips than requested
    if len(clips) < num_clips:
        print(f"⚠️ AI returned {len(clips)} clips instead of {num_clips}. Retrying with stricter prompt...")
        retry_prompt = f"""You previously returned only {len(clips)} clips but I need EXACTLY {num_clips} clips.
Go through the transcript again and find {num_clips - len(clips)} MORE unique moments that are {clip_duration} seconds long.
Do NOT repeat any of these already-selected time ranges: {json.dumps([{'start': c['start'], 'end': c['end']} for c in clips])}

Video Title: "{video_title}"

Transcript:
{transcript_text}

Return ONLY the {num_clips - len(clips)} NEW clips as a JSON array. Same format as before:
[{{{{
  "title": "Short Catchy Title",
  "start": 120.0,
  "end": 180.0,
  "description": "Brief reason this is clip-worthy",
  "score": 7,
  "social_title": "Fun clickbait YouTube title (with emojis, max 80 chars)",
  "caption": "Casual fun YouTube caption with hashtags"
}}}}]"""
        try:
            retry_response = call_gemini(
                client,
                contents=retry_prompt,
                config={
                    "temperature": 0.6,
                    "max_output_tokens": 8192,
                    "system_instruction": "Return valid JSON only. Find additional clip-worthy moments from different parts of the video.",
                },
            )
            retry_content = retry_response.text.strip()
            if retry_content.startswith("```"):
                retry_content = re.sub(r"^```(?:json)?\n?", "", retry_content)
                retry_content = re.sub(r"\n?```$", "", retry_content)
            try:
                extra_clips = json.loads(retry_content)
                # Enforce minimum duration on extra clips too
                for clip in extra_clips:
                    duration = clip.get("end", 0) - clip.get("start", 0)
                    if duration < min_dur:
                        needed = min_dur - duration
                        clip["start"] = max(0, clip["start"] - needed / 2)
                        clip["end"] = clip["end"] + needed / 2
                clips.extend(extra_clips)
                print(f"✅ Retry returned {len(extra_clips)} additional clips (total: {len(clips)})")
            except json.JSONDecodeError:
                print("⚠️ Retry response was not valid JSON, using original clips")
        except Exception as e:
            print(f"⚠️ Retry failed: {e}, using original clips")

    # Sort by score descending
    clips.sort(key=lambda x: x.get("score", 0), reverse=True)
    return clips


def generate_subtitle_file(segments: list[dict], start: float, end: float, output_path: str, sub_style: str = "bold", aspect_ratio: str = "9:16", speaker_detect: bool = False, sub_color: str = "", emoji_map: dict = None, word_timestamps: list[dict] = None, speaker_color_map: dict = None, stroke_color: str = ""):
    """Generate an ASS subtitle file with animations and optional custom color.
    Shows 1 line at a time with accurate timing based on segment boundaries.
    sub_style: bold, minimal, neon, karaoke, none
    speaker_detect: if True, use per-speaker colored styles
    stroke_color: hex color (#RRGGBB) for outline, empty = use style default
    sub_color: hex color (#RRGGBB) for subtitle text, empty = use default
    emoji_map: dict of word→emoji mappings for emoji subtitle mode
    speaker_color_map: dict of speaker_name -> hex color for custom speaker colors"""
    if sub_style == "none":
        return False

    # Step 1: Collect segments that overlap with clip range and sort by start time
    clip_segments = []
    for seg in segments:
        seg_start = seg["start"]
        seg_end = seg_start + seg["duration"]
        if seg_end > start and seg_start < end:
            # Clean transcript artifacts (>>, --, [music], etc.)
            clean_text = seg["text"].strip()
            clean_text = re.sub(r'^[>\-–—]+\s*', '', clean_text)       # leading >> or --
            clean_text = re.sub(r'\[.*?\]', '', clean_text)             # [music], [applause], etc.
            clean_text = clean_text.strip()
            if not clean_text:
                continue
            clip_segments.append({
                "start": seg_start,
                "end": seg_end,
                "text": clean_text,
                "speaker": seg.get("speaker", "Speaker 1"),
            })

    if not clip_segments:
        return False

    clip_segments.sort(key=lambda x: x["start"])

    # Step 2: Fix segment end times using the NEXT segment's start time
    # This is more accurate than the duration field from youtube-transcript-api
    for i in range(len(clip_segments) - 1):
        next_start = clip_segments[i + 1]["start"]
        # If the current segment's end overlaps or goes past the next segment's start,
        # trim it to end when the next one begins
        if clip_segments[i]["end"] > next_start:
            clip_segments[i]["end"] = next_start
        # Also cap long gaps — if segment duration > 8s, it's likely a timing artifact
        actual_dur = clip_segments[i]["end"] - clip_segments[i]["start"]
        if actual_dur > 8.0:
            clip_segments[i]["end"] = clip_segments[i]["start"] + 8.0

    # Cap last segment too
    last = clip_segments[-1]
    if last["end"] - last["start"] > 8.0:
        last["end"] = last["start"] + 8.0

    # Step 3: Smart phrase-based chunking for natural subtitle display
    # Instead of blindly splitting every N words, break at natural phrase boundaries
    chunks = []

    # Natural break words — subtitle should break BEFORE these words
    BREAK_BEFORE = {
        # English conjunctions & connectors
        "and", "but", "or", "so", "because", "when", "while", "if", "then",
        "that", "which", "where", "who", "how", "what", "why", "since",
        "although", "however", "therefore", "also", "just", "like",
        "actually", "basically", "literally", "honestly", "definitely",
        # Indonesian conjunctions
        "dan", "tapi", "atau", "karena", "kalau", "jadi", "yang", "untuk",
        "dengan", "dari", "ke", "di", "ini", "itu", "ada", "akan",
        "sudah", "bisa", "harus", "mau", "lalu", "terus", "makanya",
        "soalnya", "padahal", "walaupun", "meskipun", "supaya", "agar",
        # Japanese particles (romanized)
        "wa", "ga", "wo", "ni", "de", "to", "ka", "mo", "ne", "yo",
    }

    MIN_WORDS = 2   # minimum words per chunk (allow short phrases)
    MAX_WORDS = 4   # maximum words per chunk (shorter = tighter sync with speech)
    IDEAL_WORDS = 3 # preferred target chunk size

    def smart_split(words: list[str]) -> list[str]:
        """Split words into natural phrase groups."""
        if len(words) <= MAX_WORDS:
            return [" ".join(words)]

        groups = []
        current_group = []

        for i, word in enumerate(words):
            current_group.append(word)
            word_count = len(current_group)
            remaining = len(words) - (i + 1)

            # Check if this is a good break point
            is_punctuation_end = word.rstrip().endswith((",", ".", "!", "?", ":", ";", "...", "—", "–"))
            next_is_break_word = (i + 1 < len(words) and words[i + 1].lower().strip(",.!?") in BREAK_BEFORE)
            at_max = word_count >= MAX_WORDS
            at_ideal = word_count >= IDEAL_WORDS

            should_break = False
            if at_max:
                should_break = True
            elif word_count >= MIN_WORDS:
                if is_punctuation_end:
                    should_break = True
                elif next_is_break_word and at_ideal:
                    should_break = True
                elif next_is_break_word and word_count >= MIN_WORDS + 1:
                    should_break = True

            # Don't break if remaining words would be too few (orphan prevention)
            if should_break and 0 < remaining < MIN_WORDS and word_count + remaining <= MAX_WORDS:
                should_break = False

            if should_break:
                groups.append(" ".join(current_group))
                current_group = []

        # Add remaining words
        if current_group:
            # If leftover is very short, merge with previous group
            if len(groups) > 0 and len(current_group) < MIN_WORDS:
                prev = groups[-1].split()
                if len(prev) + len(current_group) <= MAX_WORDS + 2:
                    groups[-1] = " ".join(prev + current_group)
                else:
                    groups.append(" ".join(current_group))
            else:
                groups.append(" ".join(current_group))

        return groups

    # ── Word-level timing path (precise) ──────────────────────────────────
    # When word_timestamps are available (from Whisper or YouTube json3),
    # use actual per-word timing for accurate subtitle sync.
    clip_dur = end - start

    # Subtitle timing offset — large models have accurate timing,
    # smaller models detect word onset early and need a small delay.
    _model_name = os.getenv("WHISPER_MODEL", "medium")
    SUB_DELAY = 0.0 if _model_name.startswith("large") else 0.08

    if word_timestamps:
        print(f"📝 Subtitle: using word-by-word timing (clip {start:.1f}s-{end:.1f}s)")
        # Filter words that fall within the clip range
        clip_words = []
        for w in word_timestamps:
            if w["end"] > start and w["start"] < end:
                clean = re.sub(r'^[>\-–—]+\s*', '', w["word"])
                clean = re.sub(r'\[.*?\]', '', clean).strip()
                if clean:
                    clip_words.append({
                        "word": clean,
                        "start": w["start"],
                        "end": w["end"],
                    })

        if clip_words:
            # ── Word-by-word mode: each word = 1 subtitle event ──
            # Exact timing from WhisperX forced alignment.
            # No text when silence, 1 word when 1 word spoken.
            for w_idx, cw in enumerate(clip_words):
                w_start = cw["start"] - start + SUB_DELAY
                w_end = cw["end"] - start + SUB_DELAY

                # Clamp to clip boundaries
                w_start = max(0.0, w_start)
                w_end = min(clip_dur, w_end)

                # Minimum display time so word is readable
                if w_end - w_start < 0.1:
                    w_end = min(w_start + 0.1, clip_dur)

                if w_start >= w_end:
                    continue

                display_text = cw["word"].upper()
                if emoji_map:
                    display_text = add_emojis_to_subtitle_text(display_text, emoji_map)

                # Find speaker
                speaker = "Speaker 1"
                for seg in clip_segments:
                    if seg["start"] <= cw["start"] <= seg["end"]:
                        speaker = seg.get("speaker", "Speaker 1")
                        break

                word_timings = [{
                    "word": cw["word"].upper(),
                    "start": 0.0,
                    "end": round(w_end - w_start, 3),
                }]

                chunks.append((
                    round(w_start, 3),
                    round(w_end, 3),
                    display_text,
                    speaker,
                    word_timings
                ))

    # ── Fallback: segment-level timing (character-proportional) ────────────
    if not chunks:
        print(f"⚠️ Subtitle: falling back to segment-level timing (no word timestamps matched clip range)")
        for seg in clip_segments:
            words = seg["text"].split()
            if not words:
                continue

            # Relative to clip start + small delay for speech onset compensation
            seg_start_rel = seg["start"] - start + SUB_DELAY
            seg_end_rel = seg["end"] - start + SUB_DELAY
            speaker = seg.get("speaker", "Speaker 1")

            # Clamp to clip boundaries (0 to clip_duration)
            seg_start_rel = max(0.0, seg_start_rel)
            seg_end_rel = min(clip_dur, seg_end_rel)
            if seg_start_rel >= seg_end_rel:
                continue

            seg_dur = seg_end_rel - seg_start_rel

            # Smart phrase-based word grouping
            word_groups = smart_split(words)

            n_groups = len(word_groups)
            if n_groups == 0:
                continue

            # Calculate time per character for proportional distribution
            total_chars = sum(len(g) for g in word_groups)
            if total_chars == 0:
                continue

            current_time = seg_start_rel
            for g_idx, group_text in enumerate(word_groups):
                # Proportional duration based on character count
                proportion = len(group_text) / total_chars
                group_dur = seg_dur * proportion
                # Minimum display time: 0.5s per chunk for readability
                group_dur = max(group_dur, 0.5)

                chunk_end = min(current_time + group_dur, seg_end_rel)

                if current_time < chunk_end:
                    display_text = group_text.upper()
                    # Add emojis if emoji map is provided
                    if emoji_map:
                        display_text = add_emojis_to_subtitle_text(display_text, emoji_map)
                    chunks.append((
                        round(current_time, 2),
                        round(chunk_end, 2),
                        display_text,
                        speaker,
                        []  # no word-level timing in fallback mode
                    ))

                current_time = chunk_end

    if not chunks:
        return False

    # Step 4: Final cleanup — remove overlaps and tiny gaps
    chunks.sort(key=lambda x: x[0])
    clean_chunks = []
    for i, chunk in enumerate(chunks):
        cs, ce, text, spk = chunk[0], chunk[1], chunk[2], chunk[3]
        wt = chunk[4] if len(chunk) > 4 else []
        # Ensure no overlap with next chunk
        if i + 1 < len(chunks):
            next_start = chunks[i + 1][0]
            if ce > next_start:
                ce = next_start - 0.02  # tiny gap to prevent visual overlap
        # Skip if too short
        if ce - cs < 0.1:
            continue
        clean_chunks.append((cs, ce, text, spk, wt))

    if not clean_chunks:
        return False

    # Step 5: Write ASS file
    def secs_to_ass(s):
        s = max(0, s)
        h = int(s // 3600)
        m = int((s % 3600) // 60)
        sec = int(s % 60)
        cs_val = int((s % 1) * 100)
        return f"{h}:{m:02d}:{sec:02d}.{cs_val:02d}"

    style_preset = SUBTITLE_STYLES.get(sub_style, SUBTITLE_STYLES["bold"])
    style_line = style_preset["style"]
    anim_type = style_preset.get("anim", "pop")
    if not style_line:
        return False

    # Apply custom color if provided (and speaker detect is off)
    if sub_color and not speaker_detect:
        ass_color = hex_to_ass_color(sub_color)
        parts_tmp = style_line.split(",")
        if len(parts_tmp) >= 23:
            parts_tmp[3] = ass_color  # PrimaryColour
            style_line = ",".join(parts_tmp)

    # Apply custom stroke/outline color
    if stroke_color and not speaker_detect:
        ass_stroke = hex_to_ass_color(stroke_color)
        parts_tmp = style_line.split(",")
        if len(parts_tmp) >= 23:
            parts_tmp[5] = ass_stroke  # OutlineColour
            style_line = ",".join(parts_tmp)

    # Adapt subtitle style to aspect ratio
    ar_cfg = ASPECT_CONFIGS.get(aspect_ratio, ASPECT_CONFIGS["9:16"])
    parts = style_line.split(",")
    if len(parts) >= 23:
        # Adjust font size (index 2) based on font_scale
        try:
            orig_size = int(parts[2])
            parts[2] = str(int(orig_size * ar_cfg["font_scale"]))
        except (ValueError, IndexError):
            pass
        # Adjust MarginV (index 21)
        parts[21] = str(ar_cfg["margin_v"])
        style_line = ",".join(parts)

    # Build speaker styles if speaker detection is enabled
    unique_speakers = sorted(set(chunk[3] for chunk in clean_chunks))
    has_multi_speakers = speaker_detect and len(unique_speakers) > 1

    if has_multi_speakers:
        # Generate a colored style variant for each speaker
        speaker_style_map = {}
        all_style_lines = []
        base_parts = style_line.split(",")
        for idx, speaker in enumerate(unique_speakers):
            s_parts = list(base_parts)
            # Change style name (index 0)
            style_name = f"Speaker{idx + 1}"
            s_parts[0] = f"Style: {style_name}"
            # Use custom color if provided, else fall back to default palette
            if speaker_color_map and speaker in speaker_color_map:
                s_parts[3] = hex_to_ass_color(speaker_color_map[speaker])
                s_parts[5] = "&H00000000"  # black outline
            else:
                color = SPEAKER_COLORS[idx % len(SPEAKER_COLORS)]
                s_parts[3] = color["primary"]
                s_parts[5] = color["outline"]
            all_style_lines.append(",".join(s_parts))
            speaker_style_map[speaker] = style_name

        styles_block = "\n".join(all_style_lines)
    else:
        styles_block = style_line
        speaker_style_map = {spk: "Default" for spk in unique_speakers}

    ass_content = f"""[Script Info]
Title: AI Clipper Subtitles
ScriptType: v4.00+
WrapStyle: 0
PlayResX: {ar_cfg['w']}
PlayResY: {ar_cfg['h']}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{styles_block}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for cs, ce, text, spk, wt in clean_chunks:
        style_name = speaker_style_map.get(spk, "Default")
        chunk_dur_ms = int((ce - cs) * 1000)

        # Apply animation
        if anim_type == "karaoke":
            # Karaoke returns the full tagged text, use real word timings
            animated_text = build_subtitle_animation("karaoke", text, chunk_dur_ms, word_timings=wt)
        else:
            anim_tag = build_subtitle_animation(anim_type, text, chunk_dur_ms, word_timings=wt)
            animated_text = f"{anim_tag}{text}"

        events.append(f"Dialogue: 0,{secs_to_ass(cs)},{secs_to_ass(ce)},{style_name},,0,0,0,,{animated_text}")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(ass_content)
        f.write("\n".join(events))
        f.write("\n")

    return True


def download_video(video_url: str, output_path: str, job: dict = None) -> dict:
    """Download a YouTube video at the best available quality using yt-dlp.
    Retries the entire download up to 3 times on network failures.
    If job dict is provided, updates it with real-time download progress."""
    _rate_limit_wait()

    def _progress_hook(d):
        """yt-dlp progress hook — updates job dict with download percentage."""
        if job is None:
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            speed = d.get("speed") or 0
            eta = d.get("eta") or 0
            if total > 0:
                pct = round(downloaded / total * 100, 1)
            else:
                pct = 0
            # Format speed
            if speed > 0:
                if speed >= 1_048_576:
                    speed_str = f"{speed / 1_048_576:.1f} MB/s"
                else:
                    speed_str = f"{speed / 1024:.0f} KB/s"
            else:
                speed_str = "..."
            # Format ETA
            if eta > 0:
                eta_m, eta_s = divmod(int(eta), 60)
                eta_str = f"{eta_m}:{eta_s:02d}" if eta_m else f"{eta_s}s"
            else:
                eta_str = ""
            # Format total size
            if total > 0:
                if total >= 1_073_741_824:
                    size_str = f"{total / 1_073_741_824:.1f} GB"
                elif total >= 1_048_576:
                    size_str = f"{total / 1_048_576:.0f} MB"
                else:
                    size_str = f"{total / 1024:.0f} KB"
            else:
                size_str = ""
            job["download_progress"] = {
                "percent": pct,
                "speed": speed_str,
                "eta": eta_str,
                "size": size_str,
            }
            job["step"] = f"Downloading video… {pct:.0f}%"
        elif d.get("status") == "finished":
            if job is not None:
                job["download_progress"] = {"percent": 100, "speed": "", "eta": "", "size": ""}
                job["step"] = "Download complete, processing…"

    ydl_opts = _apply_rate_limit_opts({
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        "outtmpl": output_path,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
        "socket_timeout": 120,
        "retries": 30,
        "fragment_retries": 30,
        "extractor_retries": 5,
        "retry_sleep_functions": {"http": lambda n: min(2 ** n, 60), "fragment": lambda n: min(2 ** n, 60)},
        "file_access_retries": 10,
        "continuedl": True,
        "noprogress": True,
        "progress_hooks": [_progress_hook],
    })

    max_attempts = 3
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            # Clean partial files before retry
            if attempt > 1:
                for ext in [".part", ".ytdl", ".temp"]:
                    partial = output_path + ext
                    if os.path.exists(partial):
                        os.remove(partial)
                print(f"🔄 Download retry {attempt}/{max_attempts}...")
                time.sleep(5 * attempt)  # 10s, 15s back-off

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=True)
                return {
                    "title": info.get("title", "Unknown"),
                    "duration": info.get("duration", 0),
                    "thumbnail": info.get("thumbnail", ""),
                }
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            is_network = any(k in err_str for k in [
                "bytes read", "more expected", "giving up", "timed out",
                "connection", "network", "getaddrinfo", "reset by peer",
                "broken pipe", "eof", "incomplete", "urlopen",
            ])
            if is_network and attempt < max_attempts:
                print(f"⚠️ Download failed (attempt {attempt}/{max_attempts}): {e}")
                continue
            raise

    raise last_error


def get_video_resolution(input_path: str) -> tuple[int, int]:
    """Get video width and height using ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "json",
        input_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    info = json.loads(result.stdout)
    streams = info.get("streams", [{}])
    w = streams[0].get("width", 1920) if streams else 1920
    h = streams[0].get("height", 1080) if streams else 1080
    return w, h


def cut_clip(input_path: str, output_path: str, start: float, end: float,
             subtitle_path: str = None, aspect_ratio: str = "9:16", watermark_path: str = None,
             face_position: dict = None, crop_style: str = "blur"):
    """Cut a clip with configurable aspect ratio, optional subtitles and watermark.
    crop_style: 'blur' (fit + blur bg), 'zoom_blur' (zoom in + blur bars), 'smart_crop' (AI face crop)."""
    duration = end - start
    src_w, src_h = get_video_resolution(input_path)

    # Target dimensions
    ar_cfg = ASPECT_CONFIGS.get(aspect_ratio, ASPECT_CONFIGS["9:16"])
    out_w, out_h = ar_cfg["w"], ar_cfg["h"]

    # Check if source aspect differs significantly from target
    src_ratio = src_w / max(src_h, 1)
    tgt_ratio = out_w / max(out_h, 1)
    needs_reframe = abs(src_ratio - tgt_ratio) > 0.3

    # Build inputs — single input-side seek for frame-accurate start.
    # Modern ffmpeg (2.1+) does precise frame-accurate seeking with -ss before -i,
    # and this keeps stream PTS starting at ~0, so ASS subtitle timestamps match
    # the output correctly (no offset from output-side seek).
    has_watermark = watermark_path and os.path.exists(watermark_path)
    inputs = ["-ss", str(round(start, 3)), "-i", input_path]
    if has_watermark:
        inputs += ["-i", watermark_path]

    # Step 1: Base video filter
    if crop_style == "smart_crop" and face_position and needs_reframe:
        # Smart face crop: scale to fill target, then crop centered on detected face
        face_x = face_position.get("x", 50) / 100
        face_y = face_position.get("y", 40) / 100

        scale_w = out_w / max(src_w, 1)
        scale_h = out_h / max(src_h, 1)
        scale = max(scale_w, scale_h)

        scaled_w = int(src_w * scale)
        scaled_h = int(src_h * scale)
        # Make dimensions even
        scaled_w += scaled_w % 2
        scaled_h += scaled_h % 2

        # Calculate crop position centered on face
        crop_x = int(face_x * scaled_w - out_w / 2)
        crop_y = int(face_y * scaled_h - out_h / 2)
        # Clamp within bounds
        crop_x = max(0, min(crop_x, scaled_w - out_w))
        crop_y = max(0, min(crop_y, scaled_h - out_h))

        vf = (
            f"[0:v]scale={scaled_w}:{scaled_h}:flags=lanczos,"
            f"crop={out_w}:{out_h}:{crop_x}:{crop_y}"
        )
    elif crop_style == "zoom_blur" and needs_reframe:
        # Zoom Crop: scale up source to completely fill the target frame, then center-crop.
        # No blur, no bars — just a zoomed-in direct crop of the video center.
        scale_w = out_w / max(src_w, 1)
        scale_h = out_h / max(src_h, 1)
        scale = max(scale_w, scale_h)

        scaled_w = int(src_w * scale)
        scaled_h = int(src_h * scale)
        scaled_w += scaled_w % 2
        scaled_h += scaled_h % 2

        vf = (
            f"[0:v]scale={scaled_w}:{scaled_h}:flags=lanczos,"
            f"crop={out_w}:{out_h}:(iw-{out_w})/2:(ih-{out_h})/2"
        )
    elif needs_reframe:
        # Fit foreground inside target while preserving aspect ratio
        if src_ratio > tgt_ratio:
            fg_w = out_w
            fg_h = int(src_h * out_w / max(src_w, 1))
        else:
            fg_h = out_h
            fg_w = int(src_w * out_h / max(src_h, 1))
        # Make dimensions even
        fg_w = fg_w + (fg_w % 2)
        fg_h = fg_h + (fg_h % 2)

        vf = (
            f"[0:v]split[bg][fg];"
            f"[bg]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},gblur=sigma=40,"
            f"eq=brightness=-0.5:saturation=0.5[bg_blur];"
            f"[fg]scale={fg_w}:{fg_h}:flags=lanczos[fg_scaled];"
            f"[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2"
        )
    else:
        vf = f"[0:v]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2"

    # Step 2: Add subtitles
    if subtitle_path and os.path.exists(subtitle_path):
        escaped = subtitle_path.replace("\\", "/").replace(":", "\\:")
        vf += f",ass={escaped}"

    # Step 3: Add watermark overlay
    if has_watermark:
        wm_size = max(int(out_w * 0.08), 40)
        vf += (f"[vid];[1:v]scale={wm_size}:-1:flags=lanczos,format=rgba,"
               f"colorchannelmixer=aa=0.6[wm];[vid][wm]overlay=W-w-20:H-h-20")

    # Step 4: Fade-out to black at the end of the clip (video + audio)
    fade_duration = 0.7  # seconds
    if duration > fade_duration + 0.5:
        fade_start = round(duration - fade_duration, 3)
        vf += f",fade=t=out:st={fade_start}:d={fade_duration}:color=black"
        af = f"afade=t=out:st={fade_start}:d={fade_duration}"
    else:
        af = None

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-t", str(duration),
        "-filter_complex", vf,
        *([ "-af", af ] if af else []),
        "-c:v", "libx264",
        "-c:a", "aac",
        "-preset", "fast",
        "-crf", "18",
        "-movflags", "+faststart",
        "-avoid_negative_ts", "make_zero",
        output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg error: {result.stderr[-500:] if result.stderr else 'unknown'}")


# ─── Funny Edit Effects ────────────────────────────────────────────────────
FUNNY_EDIT_PRESETS = {
    "subtle": {
        "zoom_range": (1.15, 1.25), "hold": (0.20, 0.45),
        "shake": 8, "ramp_in": 0.06, "ramp_out": 0.08,
        "flash_bright": 0.10, "flash_dur": 0.08, "flash_chance": 0.3,
        "max_zooms": 6, "max_flashes": 4,
    },
    "medium": {
        "zoom_range": (1.20, 1.45), "hold": (0.20, 0.50),
        "shake": 16, "ramp_in": 0.04, "ramp_out": 0.06,
        "flash_bright": 0.18, "flash_dur": 0.06, "flash_chance": 0.5,
        "max_zooms": 8, "max_flashes": 5,
    },
    "heavy": {
        "zoom_range": (1.25, 1.60), "hold": (0.15, 0.45),
        "shake": 25, "ramp_in": 0.03, "ramp_out": 0.04,
        "flash_bright": 0.25, "flash_dur": 0.05, "flash_chance": 0.7,
        "max_zooms": 10, "max_flashes": 7,
    },
}

# Keywords/patterns that trigger funny edit effects (zoom punch-in, shake, flash)
# Each category has a "strength" score: higher = stronger effect
FUNNY_TRIGGER_KEYWORDS = {
    # ─── Shouting / Surprise ──────────────────────────────────────
    "what": 0.7, "no": 0.6, "nooo": 0.9, "noooo": 1.0,
    "omg": 0.9, "oh": 0.5, "wow": 0.7, "whoa": 0.7,
    "damn": 0.7, "dude": 0.5, "bro": 0.5, "bruh": 0.7,
    "wait": 0.6, "stop": 0.7, "yoo": 0.7, "yo": 0.5,
    "huh": 0.6, "really": 0.5, "seriously": 0.5,
    "why": 0.5, "how": 0.4, "excuse": 0.5,
    "shut": 0.7, "oh my god": 1.0, "my god": 0.9,
    # ─── Laughter / Humor ────────────────────────────────────────
    "haha": 0.8, "hahaha": 1.0, "hahahaha": 1.0,
    "lol": 0.7, "lmao": 0.9, "lmfao": 1.0, "rofl": 0.9,
    "laugh": 0.6, "laughing": 0.7, "funny": 0.6, "hilarious": 0.8,
    "joke": 0.5, "kidding": 0.5, "dying": 0.8,
    # ─── Shock / Drama ───────────────────────────────────────────
    "insane": 0.8, "crazy": 0.7, "unbelievable": 0.8,
    "impossible": 0.7, "incredible": 0.7, "literally": 0.5,
    "god": 0.6, "jesus": 0.7, "holy": 0.8,
    "dead": 0.7, "kill": 0.6, "destroyed": 0.8, "rekt": 0.8,
    "clutch": 0.7, "epic": 0.6, "legendary": 0.7,
    # ─── Excitement / Hype ───────────────────────────────────────
    "yes": 0.5, "yesss": 0.8, "let's go": 0.9, "lets go": 0.9,
    "gooo": 0.8, "goooo": 0.9, "win": 0.6, "won": 0.6,
    "gg": 0.5, "pog": 0.7, "poggers": 0.7, "sheesh": 0.8,
    "fire": 0.6, "lit": 0.6, "goat": 0.7, "based": 0.5,
    "clutched": 0.7, "ace": 0.7,
    # ─── Negative reaction ───────────────────────────────────────
    "nah": 0.5, "hell": 0.6, "sus": 0.5, "cap": 0.5, "toxic": 0.5,
    "trash": 0.6, "bad": 0.4, "terrible": 0.6, "worst": 0.7,
    "fail": 0.7, "failed": 0.6, "rip": 0.7, "oof": 0.7,
    # ─── Indonesian ──────────────────────────────────────────────
    "anjir": 1.0, "anjay": 0.9, "anjing": 0.9, "astagfirullah": 0.9,
    "gila": 0.9, "gilak": 0.9, "gokil": 0.8, "parah": 0.8,
    "ngakak": 0.9, "wkwk": 0.8, "wkwkwk": 0.9, "wkwkwkwk": 1.0,
    "lucu": 0.6, "kocak": 0.7, "tolol": 0.7, "bego": 0.7,
    "kaget": 0.8, "serius": 0.5, "apaan": 0.7, "hah": 0.7,
    "apa": 0.4, "waduh": 0.7, "aduh": 0.6, "astaga": 0.8,
    "bangsat": 0.9, "kontol": 0.8, "buset": 0.8, "kampret": 0.8,
    "mantap": 0.6, "keren": 0.5, "gacor": 0.6, "gg": 0.5,
    "bacot": 0.7, "ngeri": 0.7, "sumpah": 0.6, "demi": 0.5,
    "tau": 0.3, "dong": 0.3, "sih": 0.3, "banget": 0.5,
    "woyyy": 0.8, "woy": 0.7, "cok": 0.7, "jancok": 0.9,
    "yaudah": 0.4, "hemm": 0.4, "kan": 0.3,
    # ─── Japanese / Anime ────────────────────────────────────────
    "nani": 0.8, "sugoi": 0.7, "yabai": 0.8, "kawaii": 0.5,
    "urusai": 0.7, "baka": 0.7, "ehh": 0.5, "ehhh": 0.7,
}

# Patterns that indicate shouting / high energy (regex-based)
FUNNY_SHOUT_PATTERNS = [
    (re.compile(r'^[A-Z]{3,}$'), 0.8),                    # ALL CAPS word (3+ chars)
    (re.compile(r'!{2,}'), 0.7),                           # Multiple exclamation marks
    (re.compile(r'(.)\1{3,}', re.IGNORECASE), 0.6),       # Repeated chars: "noooo", "ahhh"
    (re.compile(r'^(ha|he|hi|ho|hu){2,}$', re.IGNORECASE), 0.9),  # Laughter: hahaha
    (re.compile(r'^w{2,}k{1,}', re.IGNORECASE), 0.8),     # Indonesian laugh: wkwk
    (re.compile(r'^(a+h+|o+h+|e+h+)', re.IGNORECASE), 0.5),  # Exclamation sounds
]


def detect_funny_moments(word_timestamps: list[dict], segments: list[dict],
                         clip_start: float, clip_end: float,
                         intensity: str = "medium") -> list[dict]:
    """Analyze transcript to detect moments that deserve funny edit effects.
    Returns list of {t: float, strength: float, reason: str} sorted by time.
    Times are relative to clip start (0-based)."""
    moments = []
    min_gap = 1.5  # minimum seconds between funny moments to avoid spam

    # ── Strategy 1: Word-level analysis (precise timing from Whisper) ─────
    if word_timestamps:
        # Filter words within clip range
        clip_words = [
            w for w in word_timestamps
            if w["start"] >= clip_start - 0.1 and w["end"] <= clip_end + 0.1
        ]

        for w in clip_words:
            word_clean = w["word"].strip().lower().rstrip(",.!?;:'\"()[]{}")
            word_raw = w["word"].strip()
            t_rel = w["start"] - clip_start  # time relative to clip start

            if t_rel < 0.3 or t_rel > (clip_end - clip_start) - 0.3:
                continue  # skip very start/end

            strength = 0.0
            reason = ""

            # Check keyword match
            if word_clean in FUNNY_TRIGGER_KEYWORDS:
                kw_str = FUNNY_TRIGGER_KEYWORDS[word_clean]
                if kw_str > strength:
                    strength = kw_str
                    reason = f"keyword '{word_clean}'"

            # Check shouting patterns
            for pattern, pat_str in FUNNY_SHOUT_PATTERNS:
                if pattern.search(word_raw):
                    if pat_str > strength:
                        strength = pat_str
                        reason = f"shout pattern '{word_raw}'"

            # ALL CAPS detection (shouting)
            if len(word_raw) >= 3 and word_raw.isupper() and word_raw.isalpha():
                boost = 0.8
                if boost > strength:
                    strength = boost
                    reason = f"CAPS '{word_raw}'"

            if strength >= 0.4:
                moments.append({
                    "t": round(t_rel, 3),
                    "strength": round(strength, 2),
                    "reason": reason,
                })

    # ── Strategy 2: Segment-level analysis (fallback if no word timestamps) ──
    if not word_timestamps and segments:
        for seg in segments:
            seg_start = seg["start"]
            seg_end = seg_start + seg["duration"]
            # Check overlap with clip
            if seg_end < clip_start or seg_start > clip_end:
                continue

            text = seg["text"].strip()
            t_rel = max(0, seg_start - clip_start)

            if t_rel < 0.3 or t_rel > (clip_end - clip_start) - 0.3:
                continue

            strength = 0.0
            reason = ""

            # Check each word in segment
            for word in text.split():
                word_clean = word.lower().strip(",.!?;:'\"()[]{}")
                if word_clean in FUNNY_TRIGGER_KEYWORDS:
                    kw_str = FUNNY_TRIGGER_KEYWORDS[word_clean]
                    if kw_str > strength:
                        strength = kw_str
                        reason = f"keyword '{word_clean}'"

                # Shout patterns
                for pattern, pat_str in FUNNY_SHOUT_PATTERNS:
                    if pattern.search(word):
                        if pat_str > strength:
                            strength = pat_str
                            reason = f"shout '{word}'"

            # Multiple exclamation marks in full segment
            if text.count('!') >= 2:
                if 0.7 > strength:
                    strength = 0.7
                    reason = "multiple '!'"

            # ALL CAPS segment (someone yelling)
            alpha_chars = [c for c in text if c.isalpha()]
            if len(alpha_chars) > 5 and sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars) > 0.7:
                if 0.8 > strength:
                    strength = 0.8
                    reason = "CAPS segment (yelling)"

            if strength >= 0.4:
                moments.append({
                    "t": round(t_rel, 3),
                    "strength": round(strength, 2),
                    "reason": reason,
                })

    # ── Deduplicate & space out moments ───────────────────────────
    # Sort by strength (strongest first), then greedily select non-overlapping
    moments.sort(key=lambda m: -m["strength"])
    selected = []
    for m in moments:
        too_close = any(abs(m["t"] - s["t"]) < min_gap for s in selected)
        if not too_close:
            selected.append(m)

    # Apply intensity limits
    preset = FUNNY_EDIT_PRESETS.get(intensity, FUNNY_EDIT_PRESETS["medium"])
    max_effects = preset["max_zooms"]
    selected = selected[:max_effects]

    # Sort back by time
    selected.sort(key=lambda m: m["t"])

    return selected


def apply_funny_edits(input_path: str, output_path: str, duration: float,
                      out_w: int, out_h: int, intensity: str = "medium",
                      word_timestamps: list[dict] = None,
                      segments: list[dict] = None,
                      clip_start: float = 0, clip_end: float = 0):
    """Apply zoom punch-ins, camera shake, and brightness flashes at
    contextually appropriate moments (funny words, shouting, reactions).
    Uses OpenCV + numpy for frame-by-frame processing."""
    import cv2
    import numpy as np

    preset = FUNNY_EDIT_PRESETS.get(intensity)
    if not preset or duration < 2:
        shutil.copy2(input_path, output_path)
        return

    # ── Detect moments from transcript ────────────────────────────
    if clip_end <= 0:
        clip_end = clip_start + duration
    trigger_moments = detect_funny_moments(
        word_timestamps or [], segments or [],
        clip_start, clip_end, intensity
    )

    # ── Fallback: if no moments detected, add a few sparse random ones ──
    if not trigger_moments:
        # Only add 1-2 subtle effects so it doesn't feel spammy
        fallback_count = min(2, preset["max_zooms"] // 3)
        for _ in range(fallback_count):
            t = random.uniform(duration * 0.2, duration * 0.8)
            too_close = any(abs(t - m["t"]) < 2.0 for m in trigger_moments)
            if not too_close:
                trigger_moments.append({
                    "t": round(t, 3), "strength": 0.4, "reason": "fallback random",
                })
        trigger_moments.sort(key=lambda m: m["t"])
        print(f"  ℹ️ No transcript triggers found, using {len(trigger_moments)} sparse fallback(s)")

    # ── Helper functions ──────────────────────────────────────────
    def smooth_val(t, t_start, t_end, r_in, r_out):
        """Smooth envelope: linear ramp-in, hold, linear ramp-out."""
        rise = min(1.0, max(0.0, (t - t_start) / r_in)) if r_in > 0 else (1.0 if t >= t_start else 0.0)
        fall = min(1.0, max(0.0, (t_end - t) / r_out)) if r_out > 0 else (1.0 if t <= t_end else 0.0)
        return rise * fall

    def triangle_val(t, t_center, half_dur):
        """Triangle pulse centered at t_center."""
        return max(0.0, 1.0 - abs(t - t_center) / half_dur) if half_dur > 0 else 0.0

    # ── 1) Generate zoom events from detected moments ─────────────
    zoom_events = []
    for moment in trigger_moments:
        if len(zoom_events) >= preset["max_zooms"]:
            break
        t_pos = moment["t"]
        strength = moment["strength"]

        # Scale zoom factor by moment strength
        z_min, z_max = preset["zoom_range"]
        zoom_factor = z_min + (z_max - z_min) * strength
        hold_time = random.uniform(*preset["hold"])
        r_in, r_out = preset["ramp_in"], preset["ramp_out"]
        total = r_in + hold_time + r_out

        # Place zoom slightly before the trigger word (anticipation)
        t_start = max(0.1, t_pos - r_in * 0.5)

        if t_start + total < duration - 0.2:
            zoom_events.append({
                "t": round(t_start, 3), "zoom": round(zoom_factor, 3),
                "total": round(total, 3), "r_in": r_in, "r_out": r_out,
                "has_flash": strength >= 0.7 and random.random() < preset["flash_chance"],
                "reason": moment["reason"],
            })

    # ── 2) Generate flashes only for high-strength moments ────────
    flash_times = []
    for moment in trigger_moments:
        if len(flash_times) >= preset["max_flashes"]:
            break
        if moment["strength"] >= 0.6:
            ft = moment["t"]
            in_zoom = any(ev["t"] - 0.2 < ft < ev["t"] + ev["total"] + 0.2 for ev in zoom_events)
            if not in_zoom and 0.3 < ft < duration - 0.3:
                flash_times.append(round(ft, 3))

    # ── 3) Pattern interrupts only for very strong moments ────────
    pattern_interrupts = []
    strong_moments = [m for m in trigger_moments if m["strength"] >= 0.8]
    for m in strong_moments[:3]:
        pi_t = m["t"]
        in_event = any(ev["t"] - 0.3 < pi_t < ev["t"] + ev["total"] + 0.3 for ev in zoom_events)
        if not in_event and 0.5 < pi_t < duration - 0.5:
            pattern_interrupts.append(round(pi_t, 3))

    if not zoom_events and not flash_times:
        shutil.copy2(input_path, output_path)
        return

    print(f"🎬 Funny edits ({intensity}): {len(zoom_events)} zooms + {len(flash_times)} flashes")
    for ev in zoom_events:
        print(f"  🎯 Zoom @{ev['t']:.1f}s (x{ev['zoom']:.2f}) — {ev.get('reason', '')}")
    if pattern_interrupts:
        print(f"  🔔 Pattern interrupts: {len(pattern_interrupts)} micro-flicker pairs")

    # ── 4) Open input video ───────────────────────────────────────
    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        print(f"⚠️ Cannot open video for funny edits: {input_path}")
        shutil.copy2(input_path, output_path)
        return

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    in_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    in_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

    if in_w < 4 or in_h < 4:
        print(f"⚠️ Input video too small for funny edits: {in_w}x{in_h}")
        cap.release()
        shutil.copy2(input_path, output_path)
        return

    # ── 5) Start FFmpeg encoder (raw BGR24 pipe → libx264 + original audio) ──
    writer_cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{out_w}x{out_h}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-i", input_path,
        "-map", "0:v", "-map", "1:a?",
        "-c:v", "libx264", "-c:a", "copy",
        "-preset", "fast", "-crf", "18",
        "-shortest",
        "-movflags", "+faststart",
        output_path,
    ]

    # Use a thread to drain stderr and prevent pipe deadlock
    stderr_data = []
    def _drain_stderr(proc):
        try:
            data = proc.stderr.read()
            if data:
                stderr_data.append(data)
        except Exception:
            pass

    writer_proc = subprocess.Popen(
        writer_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    stderr_thread = threading.Thread(target=_drain_stderr, args=(writer_proc,), daemon=True)
    stderr_thread.start()

    # ── 6) Process frames ─────────────────────────────────────────
    amp = preset["shake"]
    frame_idx = 0
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            t = frame_idx / fps

            # a) Compute zoom level + shake envelope
            zoom = 1.0
            shake_env = 0.0
            for ev in zoom_events:
                env = smooth_val(t, ev["t"], ev["t"] + ev["total"], ev["r_in"], ev["r_out"])
                zoom += (ev["zoom"] - 1.0) * env
                shake_env = min(1.0, shake_env + env)

            # b) Crop for zoom + camera shake
            if zoom > 1.001:
                crop_w = max(2, int(in_w / zoom) & ~1)  # ensure even
                crop_h = max(2, int(in_h / zoom) & ~1)

                sx = int((random.random() - 0.5) * amp * 2 * shake_env) if shake_env > 0.01 else 0
                sy = int((random.random() - 0.5) * amp * 2 * shake_env) if shake_env > 0.01 else 0

                cx = max(0, min((in_w - crop_w) // 2 + sx, in_w - crop_w))
                cy = max(0, min((in_h - crop_h) // 2 + sy, in_h - crop_h))

                frame = frame[cy:cy + crop_h, cx:cx + crop_w]

            # c) Scale to output dimensions
            if frame.shape[1] != out_w or frame.shape[0] != out_h:
                frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_LANCZOS4)

            # d) Brightness flash
            flash = 0.0
            for ev in zoom_events:
                if ev.get("has_flash"):
                    fc = ev["t"] + ev["r_in"] * 0.4
                    flash += preset["flash_bright"] * triangle_val(t, fc, preset["flash_dur"])
            for ft_time in flash_times:
                flash += (preset["flash_bright"] * 0.7) * triangle_val(t, ft_time, preset["flash_dur"])
            for pi in pattern_interrupts:
                flash += 0.06 * triangle_val(t, pi, 0.04)
                flash += 0.06 * triangle_val(t, pi + 0.12, 0.04)

            if flash > 0.005:
                frame = np.clip(
                    frame.astype(np.int16) + int(flash * 255), 0, 255
                ).astype(np.uint8)

            # e) Write raw frame to FFmpeg pipe
            writer_proc.stdin.write(frame.tobytes())
            frame_idx += 1

            if frame_idx % 200 == 0:
                print(f"  🎬 Funny edit: {frame_idx}/{total_frames} frames...")

    except (BrokenPipeError, OSError) as e:
        print(f"⚠️ Funny edit pipe error at frame {frame_idx}: {e}")
    finally:
        cap.release()
        try:
            writer_proc.stdin.close()
        except Exception:
            pass

    writer_proc.wait()
    stderr_thread.join(timeout=5)

    # ── 7) Verify result ──────────────────────────────────────────
    if writer_proc.returncode != 0 or not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        err = stderr_data[0][-500:] if stderr_data else b""
        print(f"⚠️ Funny edit encoding failed (rc={writer_proc.returncode})")
        if err:
            print(f"  stderr: {err.decode(errors='replace')[-300:]}")
        # Fallback: copy original
        shutil.copy2(input_path, output_path)
    else:
        print(f"  ✅ Funny edits applied: {frame_idx} frames processed")


def process_job_analyze(
    job_id: str,
    video_url: str,
    num_clips: int,
    clip_duration: str,
    custom_prompt: str = "",
    source_type: str = "youtube",
    source_lang: str = "auto",
    speech_model: str = "whisperx",
):
    """Phase 1: Analyze source and show preview. Waits for user confirmation before clipping."""
    job = jobs[job_id]
    try:
        # Job metadata is filled progressively so frontend can show live progress details.
        job["status"] = "analyzing"
        segments = None
        video_title = "Unknown Video"
        video_duration = 0
        google_context = ""

        if source_type == "local":
            # Local mode skips YouTube metadata lookup and works from uploaded media directly.
            local_video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")
            if not os.path.exists(local_video_path):
                job["status"] = "error"
                job["error"] = "Uploaded video file not found on server."
                return

            raw_name = job.get("source_filename") or f"local_{job_id}.mp4"
            video_title = Path(raw_name).stem or f"Local Video {job_id}"
            video_duration = get_media_duration_seconds(local_video_path)
            forced_lang = source_lang if source_lang and source_lang != "auto" else None
            speech_model = speech_model if speech_model in ("whisperx", "faster_whisper") else "faster_whisper"

            # For local files, prioritize Whisper-based transcript generation for quality.
            job["step"] = "Transcribing uploaded video with Whisper..."
            word_timestamps = get_word_timestamps(local_video_path, language=forced_lang, speech_model=speech_model)
            if word_timestamps:
                segments = segments_from_word_timestamps(word_timestamps)
                job["_word_timestamps"] = word_timestamps
                print(f"✅ Local Whisper transcript: {len(segments)} segments from {len(word_timestamps)} words")

            if not segments:
                print("⚠️ Whisper transcript for local upload failed, trying Gemini transcription fallback")
                if not GEMINI_API_KEY:
                    job["status"] = "error"
                    job["error"] = "Failed to transcribe local video with Whisper and GEMINI_API_KEY is not configured for fallback."
                    return

                audio_path = str(DOWNLOADS_DIR / f"{job_id}_audio.m4a")
                try:
                    job["step"] = "Whisper fallback failed. Extracting audio for Gemini transcription..."
                    extract_audio_from_media(local_video_path, audio_path)
                    job["step"] = "Transcribing uploaded audio with Gemini AI..."
                    segments = transcribe_with_gemini(audio_path)
                finally:
                    try:
                        if os.path.exists(audio_path):
                            os.remove(audio_path)
                    except Exception:
                        pass

            if not segments:
                job["status"] = "error"
                job["error"] = "Could not transcribe local video from any source."
                return

            job["video_info"] = {
                "title": video_title,
                "duration": video_duration,
                "thumbnail": "",
                "video_id": None,
                "uploader": "Local Upload",
                "channel": "Local Upload",
            }
        else:
            # YouTube mode first tries transcript API, then falls back to AI transcription.
            video_id = extract_video_id(video_url)
            if not video_id:
                job["status"] = "error"
                job["error"] = "Invalid YouTube URL"
                return

            # Step 1: Get transcript
            job["step"] = "Fetching video transcript..."
            try:
                segments = get_transcript(video_id)
                print(f"✅ Got YouTube transcript: {len(segments)} segments")
            except Exception as e:
                print(f"⚠️ No YouTube transcript: {e}")
                if GEMINI_API_KEY:
                    job["step"] = "No transcript found. Downloading audio for AI transcription..."
                    try:
                        audio_path = download_audio_only(video_url, str(DOWNLOADS_DIR), f"{job_id}_audio")
                        job["step"] = "Transcribing audio with AI (this may take a minute)..."
                        segments = transcribe_with_gemini(audio_path)
                        try:
                            os.remove(audio_path)
                        except Exception:
                            pass
                    except Exception as e2:
                        job["status"] = "error"
                        job["error"] = f"Video has no subtitles and AI transcription failed: {str(e2)}"
                        return
                else:
                    job["status"] = "error"
                    job["error"] = "Video has no subtitles/transcript. Set GEMINI_API_KEY to enable AI transcription."
                    return

            if not segments:
                job["status"] = "error"
                job["error"] = "Could not get transcript from any source."
                return

            # Step 2: Get video info
            job["step"] = "Getting video information..."
            _rate_limit_wait()
            with yt_dlp.YoutubeDL(_apply_rate_limit_opts({"quiet": True})) as ydl:
                info = ydl.extract_info(video_url, download=False)
                video_title = info.get("title", "Unknown Video")
                video_duration = info.get("duration", 0)
                video_thumbnail = info.get("thumbnail", "")

            job["video_info"] = {
                "title": video_title,
                "duration": video_duration,
                "thumbnail": video_thumbnail,
                "video_id": video_id,
                "uploader": info.get("uploader", info.get("channel", "")),
                "channel": info.get("channel", info.get("uploader", "")),
            }

            # Step 3: Google Grounding — research the video & channel for extra context
            job["step"] = "Researching video & channel on Google..."
            channel_name = job["video_info"].get("channel", "") or job["video_info"].get("uploader", "")
            google_context = get_video_context_from_google(video_title, channel_name, video_id)
            if google_context:
                job["video_info"]["google_context"] = google_context

        if not segments:
            job["status"] = "error"
            job["error"] = "Transcript extraction produced no segments."
            return

        job["_segments"] = segments
        transcript_text = format_transcript_for_ai(segments)

        # Step 4: AI Analysis
        job["step"] = "AI is analyzing the best moments..."
        if not GEMINI_API_KEY:
            job["status"] = "error"
            job["error"] = "Gemini API key not configured."
            return

        clip_suggestions = analyze_with_ai(
            transcript_text,
            video_title,
            num_clips,
            clip_duration,
            custom_prompt,
            google_context=google_context,
        )

        # Add unique IDs to each suggestion for selection
        for i, clip in enumerate(clip_suggestions):
            clip["clip_id"] = i + 1
            clip["selected"] = True

        job["clip_suggestions"] = clip_suggestions
        job["status"] = "preview"
        job["step"] = f"Found {len(clip_suggestions)} moments! Review and confirm."

    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        import traceback
        traceback.print_exc()
    finally:
        if job.get("status") == "error":
            log_experiment_once(job, "failed_in_analyze")


def process_job_clip(job_id: str, selected_ids: list, sub_style: str = "bold",
                     aspect_ratio: str = "9:16", sub_language: str = "original", use_watermark: bool = False,
                     crop_style: str = "blur", speaker_detect: bool = False, funny_edit: str = "off",
                     sub_color: str = "", credits_enabled: bool = True, dead_air_skip: bool = False,
                     curiosity_loop: bool = False, jump_cut: bool = False, emoji_subs: bool = False,
                     source_lang: str = "auto", speech_model: str = "whisperx"):
    """Phase 2: Prepare source video and cut only the selected clips."""
    job = jobs[job_id]
    try:
        # This phase prepares all expensive assets (video, timestamps, subtitle draft),
        # but intentionally stops before final render so user can review subtitle preview.
        video_url = job["video_url"]
        source_type = job.get("source_type", "youtube")
        segments = job.get("_segments", [])
        video_duration = job["video_info"]["duration"] or 0
        all_suggestions = job["clip_suggestions"]
        video_title = job["video_info"].get("title", "Unknown")

        # Get watermark path
        watermark_path = get_active_watermark() if use_watermark else None

        # Filter to selected clips FIRST (before translation)
        if selected_ids:
            selected_clips = [c for c in all_suggestions if c["clip_id"] in selected_ids]
        else:
            selected_clips = [c for c in all_suggestions if c.get("selected", True)]

        if not selected_clips:
            job["status"] = "error"
            job["error"] = "No clips selected."
            return

        total_clips = len(selected_clips)

        # ── Smart translation: only translate segments within clip ranges ─────
        # For a 2-hour podcast with 2000+ segments but only 5 clips selected,
        # this reduces translated segments from 2000 → ~50-150 (massive saving)
        if sub_language != "original" and sub_style != "none":
            # Collect time ranges of all selected clips (with 5s padding)
            clip_ranges = []
            for c in selected_clips:
                clip_ranges.append((max(0, c["start"] - 5), c["end"] + 5))

            # Filter segments to only those overlapping with any clip range
            clip_segments = []
            clip_segment_indices = set()
            for idx, seg in enumerate(segments):
                seg_start = seg["start"]
                seg_end = seg_start + seg["duration"]
                for cr_start, cr_end in clip_ranges:
                    if seg_end > cr_start and seg_start < cr_end:
                        clip_segments.append(seg)
                        clip_segment_indices.add(idx)
                        break

            total_all = len(segments)
            total_clip = len(clip_segments)
            print(f"🎯 Smart translate: {total_clip}/{total_all} segments "
                  f"(skipping {total_all - total_clip} irrelevant segments)")

            job["step"] = f"Translating {total_clip} subtitle segments to {sub_language}..."
            try:
                translated_clip_segments = translate_segments_with_ai(clip_segments, sub_language)
                # Merge translated segments back into full list
                translated_segments = list(segments)  # copy original
                t_idx = 0
                for orig_idx in sorted(clip_segment_indices):
                    if t_idx < len(translated_clip_segments):
                        translated_segments[orig_idx] = translated_clip_segments[t_idx]
                        t_idx += 1
                segments = translated_segments
                job["_translated_segments"] = segments
            except Exception as e:
                print(f"⚠️ Translation failed, using original: {e}")

            job["step"] = f"Downloading video for {total_clips} clip(s)..."
        job["progress"] = {"current": 0, "total": total_clips, "percent": 0}

        # ── Speaker diarization (before download to save time) ────────────
        if speaker_detect and sub_style != "none":
            job["step"] = "Detecting different speakers..."
            try:
                segments = diarize_speakers_with_ai(segments, video_title)
                job["_segments"] = segments  # update stored segments with speaker info
                # Also update translated segments if translation happened
                if "_translated_segments" in job:
                    # Carry speaker labels to translated segments
                    for i, seg in enumerate(job["_translated_segments"]):
                        if i < len(segments):
                            seg["speaker"] = segments[i].get("speaker", "Speaker 1")
            except Exception as e:
                print(f"⚠️ Speaker detection failed: {e}")
        job["_speaker_detect"] = speaker_detect

        # Step 4: Prepare source video
        job["status"] = "downloading"
        job["progress"] = {"current": 0, "total": total_clips, "percent": 0}
        video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")

        if source_type == "local":
            if not os.path.exists(video_path):
                job["status"] = "error"
                job["error"] = "Uploaded source video is missing. Please upload again."
                return
            job["step"] = f"Using uploaded video for {total_clips} clip(s)..."
            job["download_progress"] = {"percent": 100, "speed": "", "eta": "", "size": ""}
        else:
            job["step"] = f"Downloading video for {total_clips} clip(s)..."
            job["download_progress"] = {"percent": 0, "speed": "", "eta": "", "size": ""}
            download_video(video_url, video_path, job=job)

        # Step 4.3: Fetch word-level timestamps for precise subtitle timing (Whisper)
        word_timestamps = job.get("_word_timestamps")
        if sub_style != "none":
            if word_timestamps:
                print(f"♻️ Reusing cached Whisper timestamps: {len(word_timestamps)} words")
            else:
                job["step"] = "Using Whisper AI for precise subtitle timing..."
                # Force Whisper language when user selected a specific language
                # This prevents misdetection (e.g. English detected as Japanese)
                # Priority: source_lang dropdown > sub_language (if not 'original') > env WHISPER_LANGUAGE > auto
                if source_lang and source_lang != "auto":
                    whisper_lang = source_lang
                elif sub_language != "original":
                    whisper_lang = sub_language
                else:
                    whisper_lang = None  # fall back to env or auto-detect
                word_timestamps = get_word_timestamps(video_path, language=whisper_lang, speech_model=speech_model)
                if word_timestamps:
                    print(f"🎯 Whisper: {len(word_timestamps)} words, "
                          f"first='{word_timestamps[0]['word']}' @ {word_timestamps[0]['start']:.2f}s, "
                          f"last='{word_timestamps[-1]['word']}' @ {word_timestamps[-1]['end']:.2f}s")
                else:
                    print("⚠️ Whisper returned no word timestamps, will use segment-level fallback")

                job["_word_timestamps"] = word_timestamps  # store for retrim

        # Step 4.5: Detect face position for smart crop
        face_position = None
        if crop_style == "smart_crop":
            job["step"] = "Detecting speaker position for smart crop..."
            face_position = detect_face_position(video_path)
            if face_position:
                print(f"🎯 Face detected at x={face_position['x']:.0f}%, y={face_position['y']:.0f}%")
            else:
                print("⚠️ Face detection failed, using default centering")
        job["_face_position"] = face_position

        # ── Step 5: Subtitle preview — stop and wait for user review ─────
        # Store selected clips for the render phase
        job["_selected_clips"] = selected_clips
        job["status"] = "subtitle_preview"
        job["step"] = "Subtitles ready — review and edit before rendering"
        job["progress"] = {"current": 0, "total": total_clips, "percent": 100}
        print(f"✅ Subtitle preview ready for {total_clips} clips — waiting for user to review & render")

        # Webhook: notify that subtitle preview is ready
        try:
            send_webhook_notification(job, event="subtitle_preview_ready")
        except Exception as e:
            print(f"⚠️ Webhook (subtitle_preview_ready) error: {e}")

        # Thread exits here. Rendering starts when user POSTs to /render.

    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        import traceback
        traceback.print_exc()
    finally:
        if job.get("status") == "error":
            log_experiment_once(job, "failed_in_prepare")


def _cut_and_finalize_clips(job_id: str):
    """Phase 2 (render): Cut clips with ffmpeg using user-finalized subtitles."""
    job = jobs[job_id]
    try:
        # Final rendering always reads user-edited chunks when available.
        selected_clips = job.get("_selected_clips", [])
        if not selected_clips:
            job["status"] = "error"
            job["error"] = "No clips to render"
            return

        video_url = job["video_url"]
        source_type = job.get("source_type", "youtube")
        video_duration = job["video_info"]["duration"] or 0
        video_title = job["video_info"].get("title", "Unknown")
        segments = job.get("_translated_segments", job.get("_segments", []))
        word_timestamps = job.get("_word_timestamps")

        sub_style = job.get("sub_style", "bold")
        aspect_ratio = job.get("aspect_ratio", "9:16")
        sub_color = job.get("sub_color", "")
        stroke_color = job.get("stroke_color", "")
        speaker_detect = job.get("_speaker_detect", False)
        speaker_color_map = job.get("_speaker_color_map", {})
        watermark_path = get_active_watermark() if job.get("watermark") else None
        face_position = job.get("_face_position")
        crop_style = job.get("crop_style", "blur")
        credits_enabled = job.get("credits", True)
        dead_air_skip = job.get("dead_air_skip", False)
        curiosity_loop = job.get("curiosity_loop", False)
        jump_cut = job.get("jump_cut", False)
        funny_edit = job.get("funny_edit", "off")
        emoji_subs = job.get("emoji_subtitles", False)

        # User-finalized subtitle chunks (from preview editing)
        finalized_chunks = job.get("_finalized_chunks", {})

        total_clips = len(selected_clips)
        job["status"] = "clipping"
        job_clips_dir = CLIPS_DIR / job_id
        job_clips_dir.mkdir(exist_ok=True)

        video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")
        if not os.path.exists(video_path):
            if source_type == "local":
                job["status"] = "error"
                job["error"] = "Local source video is missing before final render. Please start a new job."
                return
            job["step"] = "Re-downloading video..."
            job["download_progress"] = {"percent": 0, "speed": "", "eta": "", "size": ""}
            download_video(video_url, video_path, job=job)

        created_clips = []
        for i, clip in enumerate(selected_clips):
            pct = int((i / total_clips) * 100)
            clip_dur = round(clip["end"] - clip["start"], 1)
            job["step"] = f"Rendering clip {i + 1}/{total_clips}: {clip['title']}"
            job["progress"] = {"current": i + 1, "total": total_clips, "percent": pct}
            job["clip_progress"] = {"clip": i + 1, "total": total_clips, "title": clip.get("title", f"Clip {i+1}"), "duration": clip_dur}

            safe_title = re.sub(r'[^\w\s-]', '', clip['title'])[:50].strip()
            clip_filename = f"clip_{i + 1}_{safe_title}.mp4"
            clip_path = str(job_clips_dir / clip_filename)

            start = max(0, clip["start"])
            end = min(clip["end"], video_duration) if video_duration > 0 else clip["end"]

            # Generate subtitle — use user-edited chunks if available
            subtitle_path = str(job_clips_dir / f"clip_{i + 1}.ass")
            user_chunks = finalized_chunks.get(str(i + 1))

            if user_chunks and sub_style != "none":
                has_subs = _write_ass_from_chunks(
                    user_chunks, end - start, subtitle_path,
                    sub_style, aspect_ratio, speaker_detect,
                    sub_color, stroke_color, speaker_color_map
                )
            else:
                emoji_map = build_emoji_map(clip) if emoji_subs else None
                has_subs = generate_subtitle_file(
                    segments, start, end, subtitle_path, sub_style,
                    aspect_ratio, speaker_detect, sub_color, emoji_map,
                    word_timestamps, speaker_color_map=speaker_color_map,
                    stroke_color=stroke_color
                )

            if credits_enabled and has_subs:
                channel_name = job["video_info"].get("uploader", job["video_info"].get("channel", ""))
                ar_cfg = ASPECT_CONFIGS.get(aspect_ratio, ASPECT_CONFIGS["9:16"])
                add_credits_overlay(subtitle_path, channel_name, end - start, ar_cfg)

            clip_info = {
                **clip,
                "filename": clip_filename,
                "clip_index": i + 1,
                "duration": round(end - start, 1),
                "thumbnail": None,
            }

            try:
                cut_clip(video_path, clip_path, start, end,
                         subtitle_path if has_subs else None, aspect_ratio, watermark_path, face_position, crop_style)
            except Exception as e:
                print(f"Error cutting clip {i + 1}: {e}")
                try:
                    cut_clip(video_path, clip_path, start, end, None, aspect_ratio, None)
                except Exception as e2:
                    print(f"Error cutting clip {i + 1} (no subs/wm): {e2}")
                    continue
            finally:
                try:
                    if os.path.exists(subtitle_path):
                        os.remove(subtitle_path)
                except Exception:
                    pass

            if jump_cut:
                job["step"] = f"Applying jump cuts to clip {i + 1}/{total_clips}..."
                jc_path = str(job_clips_dir / f"clip_{i + 1}_jc.mp4")
                try:
                    if apply_jump_cuts(clip_path, jc_path):
                        if os.path.exists(jc_path) and os.path.getsize(jc_path) > 0:
                            os.replace(jc_path, clip_path)
                except Exception as e:
                    print(f"⚠️ Jump cut failed for clip {i + 1}: {e}")
                    try:
                        if os.path.exists(jc_path):
                            os.remove(jc_path)
                    except Exception:
                        pass
            elif dead_air_skip:
                job["step"] = f"Skipping dead air in clip {i + 1}/{total_clips}..."
                da_path = str(job_clips_dir / f"clip_{i + 1}_noda.mp4")
                try:
                    if skip_dead_air(clip_path, da_path):
                        if os.path.exists(da_path) and os.path.getsize(da_path) > 0:
                            os.replace(da_path, clip_path)
                except Exception as e:
                    print(f"⚠️ Dead air skip failed for clip {i + 1}: {e}")
                    try:
                        if os.path.exists(da_path):
                            os.remove(da_path)
                    except Exception:
                        pass

            if funny_edit and funny_edit != "off" and funny_edit in FUNNY_EDIT_PRESETS:
                job["step"] = f"Applying funny edits to clip {i + 1}/{total_clips}..."
                ar_cfg = ASPECT_CONFIGS.get(aspect_ratio, ASPECT_CONFIGS["9:16"])
                edited_path = str(job_clips_dir / f"clip_{i + 1}_edited.mp4")
                try:
                    apply_funny_edits(
                        clip_path, edited_path, end - start,
                        ar_cfg["w"], ar_cfg["h"], funny_edit,
                        word_timestamps=word_timestamps,
                        segments=segments,
                        clip_start=start, clip_end=end,
                    )
                    if os.path.exists(edited_path) and os.path.getsize(edited_path) > 0:
                        os.replace(edited_path, clip_path)
                except Exception as e:
                    print(f"⚠️ Funny edit failed for clip {i + 1}: {e}")
                    try:
                        if os.path.exists(edited_path):
                            os.remove(edited_path)
                    except Exception:
                        pass

            if curiosity_loop:
                job["step"] = f"Adding curiosity loop to clip {i + 1}/{total_clips}..."
                cl_path = str(job_clips_dir / f"clip_{i + 1}_loop.mp4")
                try:
                    if apply_curiosity_loop(clip_path, cl_path):
                        if os.path.exists(cl_path) and os.path.getsize(cl_path) > 0:
                            os.replace(cl_path, clip_path)
                except Exception as e:
                    print(f"⚠️ Curiosity loop failed for clip {i + 1}: {e}")
                    try:
                        if os.path.exists(cl_path):
                            os.remove(cl_path)
                    except Exception:
                        pass

            thumb_filename = f"clip_{i + 1}_thumb.jpg"
            thumb_path = str(job_clips_dir / thumb_filename)
            if generate_thumbnail(clip_path, thumb_path, end - start):
                clip_info["thumbnail"] = thumb_filename

            variants = generate_thumbnail_variants(clip_path, str(job_clips_dir), i + 1, end - start)
            clip_info["thumbnail_variants"] = variants

            created_clips.append(clip_info)

        # Generate SEO files
        channel_name = job["video_info"].get("uploader", job["video_info"].get("channel", "Unknown"))
        for ci in created_clips:
            seo_path = str(job_clips_dir / f"clip_{ci['clip_index']}_seo.txt")
            try:
                generate_seo_file(ci, seo_path, video_title, channel_name)
                ci["seo_file"] = f"clip_{ci['clip_index']}_seo.txt"
            except Exception as e:
                print(f"⚠️ SEO file failed for clip {ci['clip_index']}: {e}")

        # Cleanup video
        try:
            os.remove(video_path)
        except Exception:
            pass

        job["clips"] = created_clips
        job["status"] = "complete"
        job["step"] = f"Done! {len(created_clips)} clips created."
        job["progress"] = {"current": total_clips, "total": total_clips, "percent": 100}

        save_to_history(job)
        _save_job_to_disk(job)
        log_experiment_once(job, "completed")

        try:
            send_webhook_notification(job)
        except Exception as e:
            print(f"⚠️ Webhook notification error: {e}")

    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        import traceback
        traceback.print_exc()
    finally:
        if job.get("status") == "error":
            log_experiment_once(job, "failed_in_render")


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    """Serve SPA entrypoint from frontend static folder."""
    return send_from_directory(app.static_folder, "index.html")


def _build_job_record(job_id: str, video_url: str, source_type: str = "youtube", source_filename: str = "") -> dict:
    """Create normalized in-memory job state consumed by polling endpoint."""
    record = {
        "id": job_id,
        "status": "queued",
        "step": "Starting...",
        "video_url": video_url,
        "video_info": None,
        "clip_suggestions": [],
        "clips": [],
        "error": None,
        "progress": {"current": 0, "total": 0, "percent": 0},
        "created_at": time.time(),
        "source_type": source_type,
        "_experiment_logged": False,
    }
    if source_filename:
        record["source_filename"] = source_filename
    return record


# Job lifecycle API: create -> preview -> confirm -> subtitle_preview -> render.
@app.route("/api/clip", methods=["POST"])
def create_clip_job():
    """Create a YouTube-based job and start phase-1 analysis in a background thread.

    Request body: url, num_clips, clip_duration, optional AI/language settings.
    Response: {job_id} for frontend polling via /api/job/<job_id>.
    """
    data = request.json or {}
    video_url = data.get("url", "").strip()
    try:
        num_clips = int(data.get("num_clips", 5))
    except ValueError:
        return jsonify({"error": "Invalid num_clips value"}), 400
    num_clips = max(1, min(num_clips, 20))
    clip_duration = data.get("clip_duration", "30-90")
    custom_prompt = data.get("custom_prompt", "").strip()
    source_lang = data.get("source_lang", "auto")
    speech_model = data.get("speech_model", "whisperx")

    if not video_url:
        return jsonify({"error": "Please provide a YouTube URL"}), 400

    video_id = extract_video_id(video_url)
    if not video_id:
        return jsonify({"error": "Invalid YouTube URL"}), 400

    cleanup_old_jobs()

    job_id = str(uuid.uuid4())[:8]
    # Register queued job first so frontend can poll status immediately.
    with jobs_lock:
        jobs[job_id] = _build_job_record(job_id, video_url, source_type="youtube")
        jobs[job_id]["requested_num_clips"] = num_clips
        jobs[job_id]["requested_clip_duration"] = clip_duration
        jobs[job_id]["requested_source_lang"] = source_lang
        jobs[job_id]["requested_speech_model"] = speech_model
        jobs[job_id]["requested_custom_prompt"] = custom_prompt

    thread = threading.Thread(
        target=process_job_analyze,
        args=(job_id, video_url, num_clips, clip_duration, custom_prompt, "youtube", source_lang, speech_model),
    )
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/clip/upload", methods=["POST"])
def create_local_clip_job():
    """Create a local-file job from multipart upload and start phase-1 analysis.

    This endpoint validates extension/size, normalizes media into pipeline MP4,
    then returns a pollable job_id just like the YouTube flow.
    """
    if "file" not in request.files:
        return jsonify({"error": "No video file uploaded"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "No file selected"}), 400

    safe_name = secure_filename(file.filename)
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_LOCAL_VIDEO_EXTS:
        allowed = ", ".join(sorted(ALLOWED_LOCAL_VIDEO_EXTS))
        return jsonify({"error": f"Unsupported format. Allowed: {allowed}"}), 400

    # Manual size guard for environments where MAX_CONTENT_LENGTH may not trigger early.
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > MAX_LOCAL_VIDEO_BYTES:
        return jsonify({"error": "File too large. Maximum upload size is 2 GB."}), 400

    # Multipart form values arrive as strings.
    try:
        num_clips = int(request.form.get("num_clips", 5))
    except ValueError:
        return jsonify({"error": "Invalid num_clips value"}), 400
    num_clips = max(1, min(num_clips, 20))
    clip_duration = request.form.get("clip_duration", "30-90")
    custom_prompt = request.form.get("custom_prompt", "").strip()
    source_lang = request.form.get("source_lang", "auto")
    speech_model = request.form.get("speech_model", "faster_whisper")

    cleanup_old_jobs()
    job_id = str(uuid.uuid4())[:8]

    uploaded_tmp_path = str(DOWNLOADS_DIR / f"{job_id}_upload{ext}")
    pipeline_video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")

    try:
        file.save(uploaded_tmp_path)
        prepare_local_video_for_pipeline(uploaded_tmp_path, pipeline_video_path)
    except Exception as e:
        try:
            if os.path.exists(uploaded_tmp_path):
                os.remove(uploaded_tmp_path)
        except Exception:
            pass
        try:
            if os.path.exists(pipeline_video_path):
                os.remove(pipeline_video_path)
        except Exception:
            pass
        return jsonify({"error": f"Failed to prepare uploaded video: {str(e)}"}), 400
    finally:
        try:
            if os.path.exists(uploaded_tmp_path):
                os.remove(uploaded_tmp_path)
        except Exception:
            pass

    with jobs_lock:
        jobs[job_id] = _build_job_record(
            job_id,
            video_url=f"local://{safe_name}",
            source_type="local",
            source_filename=safe_name,
        )
        jobs[job_id]["requested_num_clips"] = num_clips
        jobs[job_id]["requested_clip_duration"] = clip_duration
        jobs[job_id]["requested_source_lang"] = source_lang
        jobs[job_id]["requested_speech_model"] = speech_model
        jobs[job_id]["requested_custom_prompt"] = custom_prompt

    thread = threading.Thread(
        target=process_job_analyze,
        args=(job_id, "", num_clips, clip_duration, custom_prompt, "local", source_lang, speech_model),
    )
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/job/<job_id>/confirm", methods=["POST"])
def confirm_clips(job_id):
    """Accept selected clip ids + render settings, then start phase-2 preparation.

    Valid only when job status is 'preview'. Status is moved to 'downloading'
    before worker thread starts so UI cannot race back into preview state.
    """
    job = _get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["status"] != "preview":
        return jsonify({"error": f"Job is not in preview state (current: {job['status']})"}), 400

    data = request.json or {}
    selected_ids = data.get("selected_ids", [])  # list of clip_id integers
    sub_style = data.get("sub_style", "bold")
    aspect_ratio = data.get("aspect_ratio", "9:16")
    sub_language = data.get("sub_language", "original")
    source_lang = data.get("source_lang", "auto")
    speech_model = data.get("speech_model", "whisperx")
    use_watermark = data.get("watermark", False)
    crop_style = data.get("crop_style", "blur")
    speaker_detect = data.get("speaker_detect", False)
    speaker_colors = data.get("speaker_colors", {})  # {"Speaker 1": "#00ffff", ...}
    funny_edit = data.get("funny_edit", "off")
    sub_color = data.get("sub_color", "")
    # Validate hex color format
    if sub_color and not re.match(r'^#[0-9a-fA-F]{6}$', sub_color):
        sub_color = ""
    credits_enabled = data.get("credits", True)
    dead_air_skip = data.get("dead_air_skip", False)
    curiosity_loop = data.get("curiosity_loop", False)
    jump_cut = data.get("jump_cut", False)
    emoji_subs = data.get("emoji_subtitles", False)

    print(f"📋 Confirm settings: funny_edit={funny_edit}, crop_style={crop_style}, speaker_detect={speaker_detect}, sub_color={sub_color}, credits={credits_enabled}, dead_air={dead_air_skip}, curiosity={curiosity_loop}, jump_cut={jump_cut}, emoji={emoji_subs}, speech_model={speech_model}")

    # Validate
    if aspect_ratio not in ASPECT_CONFIGS:
        aspect_ratio = "9:16"
    if crop_style not in ("blur", "zoom_blur", "smart_crop"):
        crop_style = "blur"
    if funny_edit not in ("off", "subtle", "medium", "heavy"):
        funny_edit = "off"
    if speech_model not in ("whisperx", "faster_whisper"):
        speech_model = "whisperx"

    # Store settings for re-trim
    job["sub_style"] = sub_style
    job["aspect_ratio"] = aspect_ratio
    job["sub_language"] = sub_language
    job["source_lang"] = source_lang
    job["speech_model"] = speech_model
    job["selected_ids_count"] = len(selected_ids) if selected_ids else 0
    job["watermark"] = use_watermark
    job["crop_style"] = crop_style
    job["speaker_detect"] = speaker_detect
    job["_speaker_color_map"] = speaker_colors
    job["funny_edit"] = funny_edit
    job["sub_color"] = sub_color
    job["credits"] = credits_enabled
    job["dead_air_skip"] = dead_air_skip
    job["curiosity_loop"] = curiosity_loop
    job["jump_cut"] = jump_cut
    job["emoji_subtitles"] = emoji_subs

    # IMPORTANT: Change status BEFORE starting thread so polling doesn't see "preview" again
    job["status"] = "downloading"
    job["step"] = "Preparing to process clips..."

    # Webhook: notify that clips have been selected
    all_suggestions = job.get("clip_suggestions", [])
    job["_webhook_num_selected"] = len(selected_ids) if selected_ids else len(all_suggestions)
    job["_webhook_total_suggested"] = len(all_suggestions)
    try:
        send_webhook_notification(job, event="clips_selected")
    except Exception as e:
        print(f"⚠️ Webhook (clips_selected) error: {e}")

    thread = threading.Thread(
        target=process_job_clip,
        args=(job_id, selected_ids, sub_style, aspect_ratio, sub_language, use_watermark, crop_style, speaker_detect, funny_edit, sub_color, credits_enabled, dead_air_skip, curiosity_loop, jump_cut, emoji_subs, source_lang, speech_model)
    )
    thread.daemon = True
    thread.start()

    return jsonify({"status": "processing"})


@app.route("/api/job/<job_id>/subtitle_preview")
def get_subtitle_preview(job_id):
    """Build editable subtitle chunks for all selected clips before final render.

    Output includes per-clip chunks, speaker list, and color map so frontend can
    show full subtitle-review UI in one request.
    """
    job = _get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["status"] != "subtitle_preview":
        return jsonify({"error": f"Job not in subtitle_preview state (current: {job['status']})"}), 400

    selected_clips = job.get("_selected_clips", [])
    segments = job.get("_translated_segments", job.get("_segments", []))
    word_timestamps = job.get("_word_timestamps")
    video_duration = job["video_info"]["duration"] or 0

    _model_name = os.getenv("WHISPER_MODEL", "medium")
    SUB_DELAY = 0.0 if _model_name.startswith("large") else 0.08

    BREAK_BEFORE = {
        "and", "but", "or", "so", "because", "when", "while", "if", "then",
        "that", "which", "where", "who", "how", "what", "why", "since",
        "although", "however", "therefore", "also", "just", "like",
        "actually", "basically", "literally", "honestly", "definitely",
        "dan", "tapi", "atau", "karena", "kalau", "jadi", "yang", "untuk",
        "dengan", "dari", "ke", "di", "ini", "itu", "ada", "akan",
        "sudah", "bisa", "harus", "mau", "lalu", "terus", "makanya",
    }
    MIN_WORDS, MAX_WORDS, IDEAL_WORDS = 2, 5, 4

    all_clips = []
    all_speakers = set()

    for ci, clip in enumerate(selected_clips):
        c_start = max(0, clip["start"])
        c_end = min(clip["end"], video_duration) if video_duration > 0 else clip["end"]
        clip_dur = c_end - c_start

        # Collect segments in range
        clip_segments = []
        for seg in segments:
            seg_start = seg["start"]
            seg_end = seg_start + seg["duration"]
            if seg_end > c_start and seg_start < c_end:
                clean_text = re.sub(r'\[.*?\]', '', re.sub(r'^[>\-–—]+\s*', '', seg["text"].strip())).strip()
                if clean_text:
                    clip_segments.append({
                        "start": seg_start, "end": seg_end,
                        "text": clean_text,
                        "speaker": seg.get("speaker", "Speaker 1"),
                    })
        clip_segments.sort(key=lambda x: x["start"])
        for j in range(len(clip_segments) - 1):
            if clip_segments[j]["end"] > clip_segments[j + 1]["start"]:
                clip_segments[j]["end"] = clip_segments[j + 1]["start"]
            if clip_segments[j]["end"] - clip_segments[j]["start"] > 8.0:
                clip_segments[j]["end"] = clip_segments[j]["start"] + 8.0
        if clip_segments:
            last = clip_segments[-1]
            if last["end"] - last["start"] > 8.0:
                last["end"] = last["start"] + 8.0

        chunks = []
        if word_timestamps:
            clip_words = [{
                "word": re.sub(r'\[.*?\]', '', re.sub(r'^[>\-–—]+\s*', '', w["word"])).strip(),
                "start": w["start"], "end": w["end"],
            } for w in word_timestamps if w["end"] > c_start and w["start"] < c_end]
            clip_words = [cw for cw in clip_words if cw["word"]]

            if clip_words:
                idx = 0
                while idx < len(clip_words):
                    remaining = len(clip_words) - idx
                    best_break = min(IDEAL_WORDS, remaining)
                    if remaining > MAX_WORDS:
                        for j in range(min(MAX_WORDS, remaining) - 1, MIN_WORDS - 1, -1):
                            wj = clip_words[idx + j]["word"].lower().strip(",.!?;:")
                            if wj in BREAK_BEFORE:
                                best_break = j
                                break
                            prev_w = clip_words[idx + j - 1]["word"] if j > 0 else ""
                            if prev_w.rstrip().endswith((",", ".", "!", "?", ":", ";")):
                                best_break = j
                                break
                        else:
                            best_break = min(IDEAL_WORDS, remaining)
                        leftover = remaining - best_break
                        if 0 < leftover < MIN_WORDS:
                            best_break = remaining
                    chunk_size = max(MIN_WORDS, min(best_break, remaining))
                    chunk_ws = clip_words[idx:idx + chunk_size]
                    group_text = " ".join(cw["word"] for cw in chunk_ws)
                    cs = max(0.0, chunk_ws[0]["start"] - c_start + SUB_DELAY)
                    ce = min(clip_dur, chunk_ws[-1]["end"] - c_start + SUB_DELAY)
                    if ce - cs < 0.3:
                        ce = min(cs + 0.3, clip_dur)
                    if cs < ce:
                        mid_abs = (chunk_ws[0]["start"] + chunk_ws[-1]["end"]) / 2
                        spk = "Speaker 1"
                        for cseg in clip_segments:
                            if cseg["start"] <= mid_abs <= cseg["end"]:
                                spk = cseg.get("speaker", "Speaker 1")
                                break
                        chunks.append({
                            "start": round(cs, 2), "end": round(ce, 2),
                            "text": group_text, "speaker": spk,
                        })
                        all_speakers.add(spk)
                    idx += chunk_size

        if not chunks:
            for seg in clip_segments:
                words = seg["text"].split()
                if not words:
                    continue
                seg_start_rel = max(0.0, seg["start"] - c_start + SUB_DELAY)
                seg_end_rel = min(clip_dur, seg["end"] - c_start + SUB_DELAY)
                if seg_start_rel >= seg_end_rel:
                    continue
                seg_dur_local = seg_end_rel - seg_start_rel
                total_chars = max(sum(len(w) for w in words), 1)
                current_time = seg_start_rel
                group_size = min(IDEAL_WORDS, len(words))
                for gi in range(0, len(words), group_size):
                    group = words[gi:gi + group_size]
                    group_text = " ".join(group)
                    proportion = len(group_text) / total_chars
                    group_dur = max(seg_dur_local * proportion, 0.5)
                    chunk_end = min(current_time + group_dur, seg_end_rel)
                    if current_time < chunk_end:
                        chunks.append({
                            "start": round(current_time, 2), "end": round(chunk_end, 2),
                            "text": group_text, "speaker": seg.get("speaker", "Speaker 1"),
                        })
                        all_speakers.add(seg.get("speaker", "Speaker 1"))
                    current_time = chunk_end

        all_clips.append({
            "clip_id": clip.get("clip_id", ci + 1),
            "clip_index": ci + 1,
            "title": clip.get("title", f"Clip {ci + 1}"),
            "start": c_start,
            "end": c_end,
            "duration": round(clip_dur, 2),
            "chunks": chunks,
        })

    # Speaker colors
    unique_speakers = sorted(all_speakers)
    DEFAULT_SPK_HEX = ["#00ffff", "#ffff00", "#ff88ff", "#00ff88", "#ff8800", "#0088ff", "#ff0000", "#ff0088"]
    speaker_color_map = {}
    for si, spk in enumerate(unique_speakers):
        speaker_color_map[spk] = DEFAULT_SPK_HEX[si % len(DEFAULT_SPK_HEX)]
    saved_colors = job.get("_speaker_color_map", {})
    for spk, clr in saved_colors.items():
        if spk in speaker_color_map:
            speaker_color_map[spk] = clr

    return jsonify({
        "status": "ok",
        "clips": all_clips,
        "speakers": unique_speakers,
        "speaker_colors": speaker_color_map,
        "speaker_detect": job.get("_speaker_detect", False),
        "sub_style": job.get("sub_style", "bold"),
        "sub_color": job.get("sub_color", ""),
        "stroke_color": job.get("stroke_color", ""),
    })


@app.route("/api/job/<job_id>/render", methods=["POST"])
def render_clips(job_id):
    """Start final render using subtitle chunks edited in subtitle preview.

    Accepts style overrides + edited chunks, stores them in job state, and
    launches clip rendering in background.
    """
    job = _get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["status"] != "subtitle_preview":
        return jsonify({"error": f"Job not in subtitle_preview state (current: {job['status']})"}), 400

    data = request.json or {}

    # Style overrides from the preview editor
    if data.get("sub_style"):
        job["sub_style"] = data["sub_style"]
    if "sub_color" in data:
        sub_color = data["sub_color"]
        if sub_color and not re.match(r'^#[0-9a-fA-F]{6}$', sub_color):
            sub_color = ""
        job["sub_color"] = sub_color
    if "stroke_color" in data:
        stroke_color = data["stroke_color"]
        if stroke_color and not re.match(r'^#[0-9a-fA-F]{6}$', stroke_color):
            stroke_color = ""
        job["stroke_color"] = stroke_color
    if data.get("speaker_colors"):
        job["_speaker_color_map"] = data["speaker_colors"]

    # Store user-edited subtitle chunks per clip (keyed by clip_index string)
    finalized_chunks = {}
    for clip_data in data.get("clips", []):
        clip_idx = str(clip_data.get("clip_index", ""))
        chunks = clip_data.get("chunks", [])
        if clip_idx and chunks:
            finalized_chunks[clip_idx] = chunks
    job["_finalized_chunks"] = finalized_chunks

    job["status"] = "clipping"
    job["step"] = "Starting render..."

    thread = threading.Thread(target=_cut_and_finalize_clips, args=(job_id,))
    thread.daemon = True
    thread.start()

    return jsonify({"status": "rendering"})


@app.route("/api/job/<job_id>/trim", methods=["POST"])
def trim_clip(job_id):
    """Re-render one completed clip with adjusted start/end boundaries.

    Used by result-page quick trim controls; preserves current job style/crop
    settings and refreshes thumbnail after re-cut.
    """
    job = _get_job(job_id)
    if not job or job["status"] != "complete":
        return jsonify({"error": "Job not ready"}), 404

    data = request.json
    clip_index = data.get("clip_index")  # 1-based
    new_start = float(data.get("start", 0))
    new_end = float(data.get("end", 0))

    if not clip_index or new_start >= new_end:
        return jsonify({"error": "Invalid trim parameters"}), 400

    # Find the clip
    clip_data = None
    for c in job["clips"]:
        if c["clip_index"] == clip_index:
            clip_data = c
            break

    if not clip_data:
        return jsonify({"error": "Clip not found"}), 404

    # We need the video — re-download if not present
    video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")
    if not os.path.exists(video_path):
        try:
            download_video(job["video_url"], video_path)
        except Exception as e:
            return jsonify({"error": f"Could not download video for re-trim: {e}"}), 500

    job_clips_dir = CLIPS_DIR / job_id
    segments = job.get("_translated_segments", job.get("_segments", []))
    sub_style = job.get("sub_style", "bold")
    aspect_ratio = job.get("aspect_ratio", "9:16")
    watermark_path = get_active_watermark() if job.get("watermark") else None
    face_position = job.get("_face_position") if job.get("crop_style") == "smart_crop" else None
    crop_style = job.get("crop_style", "blur")
    speaker_detect = job.get("_speaker_detect", False)
    sub_color = job.get("sub_color", "")

    safe_title = re.sub(r'[^\w\s-]', '', clip_data['title'])[:50].strip()
    clip_filename = f"clip_{clip_index}_{safe_title}.mp4"
    clip_path = str(job_clips_dir / clip_filename)

    # Generate subtitle for new range
    subtitle_path = str(job_clips_dir / f"trim_{clip_index}.ass")
    word_timestamps = job.get("_word_timestamps")
    has_subs = generate_subtitle_file(segments, new_start, new_end, subtitle_path, sub_style, aspect_ratio, speaker_detect, sub_color, word_timestamps=word_timestamps, speaker_color_map=job.get("_speaker_color_map"))

    try:
        cut_clip(video_path, clip_path, new_start, new_end,
                 subtitle_path if has_subs else None, aspect_ratio, watermark_path, face_position, crop_style)
    except Exception as e:
        try:
            cut_clip(video_path, clip_path, new_start, new_end, None, aspect_ratio, None)
        except Exception as e2:
            return jsonify({"error": f"Trim failed: {e2}"}), 500
    finally:
        try:
            if os.path.exists(subtitle_path):
                os.remove(subtitle_path)
            if os.path.exists(video_path):
                os.remove(video_path)
        except Exception:
            pass

    # Regenerate thumbnail
    thumb_filename = f"clip_{clip_index}_thumb.jpg"
    thumb_path = str(job_clips_dir / thumb_filename)
    generate_thumbnail(clip_path, thumb_path, new_end - new_start)
    clip_data["thumbnail"] = thumb_filename

    # Update clip data
    clip_data["start"] = new_start
    clip_data["end"] = new_end
    clip_data["duration"] = round(new_end - new_start, 1)
    clip_data["filename"] = clip_filename

    return jsonify({"status": "ok", "clip": clip_data})


# ─── Subtitle Editor API ─────────────────────────────────────────────────────

@app.route("/api/job/<job_id>/clip/<int:clip_index>/subtitles")
def get_clip_subtitles(job_id, clip_index):
    """Return editable subtitle chunks for one completed clip.

    Chunks are regenerated from saved transcript + word timings so editor always
    opens from canonical data (not stale UI cache).
    """
    job = _get_job(job_id)
    if not job or job["status"] != "complete":
        return jsonify({"error": "Job not ready"}), 404

    clip_data = None
    for c in job.get("clips", []):
        if c["clip_index"] == clip_index:
            clip_data = c
            break
    if not clip_data:
        return jsonify({"error": "Clip not found"}), 404

    start = clip_data["start"]
    end = clip_data["end"]
    segments = job.get("_translated_segments", job.get("_segments", []))
    word_timestamps = job.get("_word_timestamps")
    sub_style = job.get("sub_style", "bold")

    if sub_style == "none" or not segments:
        return jsonify({"error": "No subtitles available for this clip"}), 400

    # Build subtitle chunks using the same chunking logic as ASS generation,
    # but return JSON payload so frontend can edit timings/text interactively.
    clip_dur = end - start
    _model_name = os.getenv("WHISPER_MODEL", "medium")
    SUB_DELAY = 0.0 if _model_name.startswith("large") else 0.08

    # Collect clip segments
    clip_segments = []
    for seg in segments:
        seg_start = seg["start"]
        seg_end = seg_start + seg["duration"]
        if seg_end > start and seg_start < end:
            clean_text = seg["text"].strip()
            clean_text = re.sub(r'^[>\-–—]+\s*', '', clean_text)
            clean_text = re.sub(r'\[.*?\]', '', clean_text).strip()
            if clean_text:
                clip_segments.append({
                    "start": seg_start, "end": seg_end,
                    "text": clean_text,
                    "speaker": seg.get("speaker", "Speaker 1"),
                })
    if not clip_segments:
        return jsonify({"error": "No subtitle segments found for this clip range"}), 400

    clip_segments.sort(key=lambda x: x["start"])
    for i in range(len(clip_segments) - 1):
        next_start = clip_segments[i + 1]["start"]
        if clip_segments[i]["end"] > next_start:
            clip_segments[i]["end"] = next_start
        if clip_segments[i]["end"] - clip_segments[i]["start"] > 8.0:
            clip_segments[i]["end"] = clip_segments[i]["start"] + 8.0
    last = clip_segments[-1]
    if last["end"] - last["start"] > 8.0:
        last["end"] = last["start"] + 8.0

    # Natural break config
    BREAK_BEFORE = {
        "and", "but", "or", "so", "because", "when", "while", "if", "then",
        "that", "which", "where", "who", "how", "what", "why", "since",
        "although", "however", "therefore", "also", "just", "like",
        "actually", "basically", "literally", "honestly", "definitely",
        "dan", "tapi", "atau", "karena", "kalau", "jadi", "yang", "untuk",
        "dengan", "dari", "ke", "di", "ini", "itu", "ada", "akan",
        "sudah", "bisa", "harus", "mau", "lalu", "terus", "makanya",
    }
    MIN_WORDS, MAX_WORDS, IDEAL_WORDS = 2, 5, 4

    chunks = []

    if word_timestamps:
        clip_words = [
            w for w in word_timestamps
            if w["end"] > start and w["start"] < end
        ]
        clip_words = [{
            "word": re.sub(r'^[>\-–—]+\s*', '', re.sub(r'\[.*?\]', '', w["word"])).strip(),
            "start": w["start"], "end": w["end"],
        } for w in clip_words if re.sub(r'\[.*?\]', '', w["word"]).strip()]

        if clip_words:
            i = 0
            while i < len(clip_words):
                remaining = len(clip_words) - i
                best_break = min(IDEAL_WORDS, remaining)
                if remaining > MAX_WORDS:
                    for j in range(min(MAX_WORDS, remaining) - 1, MIN_WORDS - 1, -1):
                        wj = clip_words[i + j]["word"].lower().strip(",.!?;:")
                        if wj in BREAK_BEFORE:
                            best_break = j
                            break
                        prev_w = clip_words[i + j - 1]["word"] if j > 0 else ""
                        if prev_w.rstrip().endswith((",", ".", "!", "?", ":", ";")):
                            best_break = j
                            break
                    else:
                        best_break = min(IDEAL_WORDS, remaining)
                    leftover = remaining - best_break
                    if 0 < leftover < MIN_WORDS:
                        best_break = remaining
                chunk_size = max(MIN_WORDS, min(best_break, remaining))
                chunk_words = clip_words[i : i + chunk_size]
                group_text = " ".join(cw["word"] for cw in chunk_words)
                chunk_start = max(0.0, chunk_words[0]["start"] - start + SUB_DELAY)
                chunk_end = min(clip_dur, chunk_words[-1]["end"] - start + SUB_DELAY)
                if chunk_end - chunk_start < 0.3:
                    chunk_end = min(chunk_start + 0.3, clip_dur)
                if chunk_start < chunk_end:
                    # Find speaker from segments
                    mid_abs = (chunk_words[0]["start"] + chunk_words[-1]["end"]) / 2
                    spk = "Speaker 1"
                    for cseg in clip_segments:
                        if cseg["start"] <= mid_abs <= cseg["end"]:
                            spk = cseg.get("speaker", "Speaker 1")
                            break
                    chunks.append({
                        "start": round(chunk_start, 2),
                        "end": round(chunk_end, 2),
                        "text": group_text,
                        "speaker": spk,
                    })
                i += chunk_size

    # Segment-level fallback when word timings are unavailable.
    if not chunks:
        for seg in clip_segments:
            words = seg["text"].split()
            if not words:
                continue
            seg_start_rel = max(0.0, seg["start"] - start + SUB_DELAY)
            seg_end_rel = min(clip_dur, seg["end"] - start + SUB_DELAY)
            if seg_start_rel >= seg_end_rel:
                continue
            seg_dur = seg_end_rel - seg_start_rel

            # Simple chunking
            group_size = min(IDEAL_WORDS, len(words))
            total_chars = sum(len(w) for w in words)
            if total_chars == 0:
                continue
            current_time = seg_start_rel
            for gi in range(0, len(words), group_size):
                group = words[gi:gi + group_size]
                group_text = " ".join(group)
                proportion = len(group_text) / total_chars
                group_dur = max(seg_dur * proportion, 0.5)
                chunk_end = min(current_time + group_dur, seg_end_rel)
                if current_time < chunk_end:
                    chunks.append({
                        "start": round(current_time, 2),
                        "end": round(chunk_end, 2),
                        "text": group_text,
                        "speaker": seg.get("speaker", "Speaker 1"),
                    })
                current_time = chunk_end

    # Collect unique speakers and their default colors
    unique_speakers = sorted(set(c.get("speaker", "Speaker 1") for c in chunks))
    speaker_detect = job.get("_speaker_detect", job.get("speaker_detect", False))
    # Build default speaker color map (hex)
    DEFAULT_SPK_HEX = ["#00ffff", "#ffff00", "#ff88ff", "#00ff88", "#ff8800", "#0088ff", "#ff0000", "#ff0088"]
    speaker_color_map = {}
    for si, spk in enumerate(unique_speakers):
        speaker_color_map[spk] = DEFAULT_SPK_HEX[si % len(DEFAULT_SPK_HEX)]
    # Override with saved custom colors if available
    saved_colors = job.get("_speaker_color_map", {})
    for spk, clr in saved_colors.items():
        if spk in speaker_color_map:
            speaker_color_map[spk] = clr

    return jsonify({
        "status": "ok",
        "clip_index": clip_index,
        "clip_start": start,
        "clip_end": end,
        "duration": round(clip_dur, 2),
        "chunks": chunks,
        "speaker_detect": speaker_detect,
        "speakers": unique_speakers,
        "speaker_colors": speaker_color_map,
    })


@app.route("/api/job/<job_id>/clip/<int:clip_index>/subtitles", methods=["POST"])
def save_clip_subtitles(job_id, clip_index):
    """Persist user-edited subtitle chunks and re-render the selected clip.

    Request body: chunks + optional speaker_colors map.
    Response: updated clip metadata for frontend preview refresh.
    """
    job = _get_job(job_id)
    if not job or job["status"] != "complete":
        return jsonify({"error": "Job not ready"}), 404

    clip_data = None
    for c in job.get("clips", []):
        if c["clip_index"] == clip_index:
            clip_data = c
            break
    if not clip_data:
        return jsonify({"error": "Clip not found"}), 404

    data = request.json
    edited_chunks = data.get("chunks", [])
    if not edited_chunks:
        return jsonify({"error": "No subtitle chunks provided"}), 400

    # Custom speaker colors from the editor (hex format)
    custom_speaker_colors = data.get("speaker_colors", {})
    # Save custom colors to job for future edits
    if custom_speaker_colors:
        job["_speaker_color_map"] = custom_speaker_colors

    clip_start = clip_data["start"]
    clip_end = clip_data["end"]
    clip_dur = clip_end - clip_start

    sub_style = job.get("sub_style", "bold")
    aspect_ratio = job.get("aspect_ratio", "9:16")
    speaker_detect = job.get("_speaker_detect", False)
    sub_color = job.get("sub_color", "")
    stroke_color = job.get("stroke_color", "")

    if sub_style == "none":
        return jsonify({"error": "Subtitles are disabled for this job"}), 400

    # Build ASS subtitle script from editor chunks for this clip range only.
    ar_cfg = ASPECT_CONFIGS.get(aspect_ratio, ASPECT_CONFIGS["9:16"])

    def secs_to_ass(s):
        s = max(0, s)
        h = int(s // 3600)
        m = int((s % 3600) // 60)
        sec = int(s % 60)
        cs_val = int((s % 1) * 100)
        return f"{h}:{m:02d}:{sec:02d}.{cs_val:02d}"

    style_preset = SUBTITLE_STYLES.get(sub_style, SUBTITLE_STYLES["bold"])
    style_line = style_preset["style"]
    anim_type = style_preset.get("anim", "pop")
    if not style_line:
        return jsonify({"error": "Invalid subtitle style"}), 400

    if sub_color and not speaker_detect and not custom_speaker_colors:
        ass_color = hex_to_ass_color(sub_color)
        parts_tmp = style_line.split(",")
        if len(parts_tmp) >= 23:
            parts_tmp[3] = ass_color
            style_line = ",".join(parts_tmp)

    if stroke_color and not speaker_detect and not custom_speaker_colors:
        ass_stroke = hex_to_ass_color(stroke_color)
        parts_tmp = style_line.split(",")
        if len(parts_tmp) >= 23:
            parts_tmp[5] = ass_stroke
            style_line = ",".join(parts_tmp)

    parts = style_line.split(",")
    if len(parts) >= 23:
        try:
            orig_size = int(parts[2])
            parts[2] = str(int(orig_size * ar_cfg["font_scale"]))
        except (ValueError, IndexError):
            pass
        parts[21] = str(ar_cfg["margin_v"])
        style_line = ",".join(parts)

    # Build per-speaker styles when diarization/custom colors are active.
    unique_speakers = sorted(set(chunk.get("speaker", "Speaker 1") for chunk in edited_chunks if chunk.get("text", "").strip()))
    has_multi_speakers = len(unique_speakers) > 1 or custom_speaker_colors

    if has_multi_speakers and (speaker_detect or custom_speaker_colors):
        speaker_style_map = {}
        all_style_lines = []
        base_parts = style_line.split(",")
        DEFAULT_SPK_HEX = ["#00ffff", "#ffff00", "#ff88ff", "#00ff88", "#ff8800", "#0088ff", "#ff0000", "#ff0088"]
        for idx, speaker in enumerate(unique_speakers):
            s_parts = list(base_parts)
            style_name = f"Speaker{idx + 1}"
            s_parts[0] = f"Style: {style_name}"
            # Use custom color if provided, else default
            hex_color = custom_speaker_colors.get(speaker, DEFAULT_SPK_HEX[idx % len(DEFAULT_SPK_HEX)])
            s_parts[3] = hex_to_ass_color(hex_color)
            s_parts[5] = "&H00000000"  # black outline
            all_style_lines.append(",".join(s_parts))
            speaker_style_map[speaker] = style_name
        styles_block = "\n".join(all_style_lines)
    else:
        styles_block = style_line
        speaker_style_map = {spk: "Default" for spk in unique_speakers}

    ass_content = f"""[Script Info]
Title: AI Clipper Subtitles (Edited)
ScriptType: v4.00+
WrapStyle: 0
PlayResX: {ar_cfg['w']}
PlayResY: {ar_cfg['h']}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{styles_block}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for chunk in edited_chunks:
        cs = float(chunk.get("start", 0))
        ce = float(chunk.get("end", 0))
        text = chunk.get("text", "").strip()
        speaker = chunk.get("speaker", "Speaker 1")
        if not text or cs >= ce:
            continue
        # Clamp to clip duration
        cs = max(0, min(cs, clip_dur))
        ce = max(0, min(ce, clip_dur))
        if cs >= ce:
            continue

        display_text = text.upper()
        chunk_dur_ms = int((ce - cs) * 1000)
        style_name = speaker_style_map.get(speaker, "Default")
        if anim_type == "karaoke":
            animated_text = build_subtitle_animation("karaoke", display_text, chunk_dur_ms)
        else:
            anim_tag = build_subtitle_animation(anim_type, display_text, chunk_dur_ms)
            animated_text = f"{anim_tag}{display_text}"

        events.append(f"Dialogue: 0,{secs_to_ass(cs)},{secs_to_ass(ce)},{style_name},,0,0,0,,{animated_text}")

    if not events:
        return jsonify({"error": "No valid subtitle events could be created"}), 400

    # Write ASS file
    job_clips_dir = CLIPS_DIR / job_id
    subtitle_path = str(job_clips_dir / f"edit_{clip_index}.ass")
    with open(subtitle_path, "w", encoding="utf-8") as f:
        f.write(ass_content)
        f.write("\n".join(events))
        f.write("\n")

    # Re-render clip with new subtitles
    video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")
    if not os.path.exists(video_path):
        try:
            download_video(job["video_url"], video_path)
        except Exception as e:
            return jsonify({"error": f"Could not download video for re-render: {e}"}), 500

    safe_title = re.sub(r'[^\w\s-]', '', clip_data['title'])[:50].strip()
    clip_filename = f"clip_{clip_index}_{safe_title}.mp4"
    clip_path = str(job_clips_dir / clip_filename)

    watermark_path = get_active_watermark() if job.get("watermark") else None
    face_position = job.get("_face_position") if job.get("crop_style") == "smart_crop" else None
    crop_style = job.get("crop_style", "blur")

    try:
        cut_clip(video_path, clip_path, clip_start, clip_end,
                 subtitle_path, aspect_ratio, watermark_path, face_position, crop_style)
    except Exception as e:
        return jsonify({"error": f"Re-render failed: {e}"}), 500
    finally:
        try:
            if os.path.exists(subtitle_path):
                os.remove(subtitle_path)
            if os.path.exists(video_path):
                os.remove(video_path)
        except Exception:
            pass

    # Apply funny edits if enabled
    funny_edit = job.get("funny_edit", "off")
    if funny_edit and funny_edit != "off" and funny_edit in FUNNY_EDIT_PRESETS:
        edited_path = str(job_clips_dir / f"clip_{clip_index}_edited.mp4")
        try:
            segments = job.get("_translated_segments", job.get("_segments", []))
            word_timestamps = job.get("_word_timestamps")
            apply_funny_edits(
                clip_path, edited_path, clip_end - clip_start,
                ar_cfg["w"], ar_cfg["h"], funny_edit,
                word_timestamps=word_timestamps,
                segments=segments,
                clip_start=clip_start, clip_end=clip_end,
            )
            if os.path.exists(edited_path) and os.path.getsize(edited_path) > 0:
                os.replace(edited_path, clip_path)
        except Exception as e:
            print(f"⚠️ Funny edit after subtitle edit failed: {e}")
            try:
                if os.path.exists(edited_path):
                    os.remove(edited_path)
            except Exception:
                pass

    # Regenerate thumbnail
    thumb_filename = f"clip_{clip_index}_thumb.jpg"
    thumb_path = str(job_clips_dir / thumb_filename)
    generate_thumbnail(clip_path, thumb_path, clip_end - clip_start)

    clip_data["filename"] = clip_filename
    return jsonify({"status": "ok", "clip": clip_data})


@app.route("/api/job/<job_id>")
def get_job_status(job_id):
    """Return sanitized job state for frontend polling.

    Internal/private keys (prefixed with '_') are filtered out before response.
    """
    job = _get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found", "status": "error"}), 404
    # Don't expose internal fields
    safe_job = {k: v for k, v in job.items() if not k.startswith("_")}
    return jsonify(safe_job)


@app.route("/api/job/<job_id>/source_video")
def serve_source_video(job_id):
    """Stream the temporary source video used by subtitle preview UI."""
    video_file = DOWNLOADS_DIR / f"{job_id}.mp4"
    if not video_file.exists():
        return jsonify({"error": "Source video not found"}), 404
    return send_from_directory(str(DOWNLOADS_DIR), f"{job_id}.mp4")


@app.route("/api/clip/<job_id>/<filename>")
def download_clip(job_id, filename):
    """Download one rendered clip as an attachment file."""
    clip_dir = CLIPS_DIR / job_id
    return send_from_directory(str(clip_dir), filename, as_attachment=True)


@app.route("/api/clip/<job_id>/<filename>/preview")
def preview_clip(job_id, filename):
    """Stream one rendered clip for inline browser playback."""
    clip_dir = CLIPS_DIR / job_id
    return send_from_directory(str(clip_dir), filename)


@app.route("/api/download-all/<job_id>")
def download_all_clips(job_id):
    """Bundle all rendered clips into an in-memory ZIP download."""
    import zipfile
    import io

    job = _get_job(job_id)
    if not job or job["status"] != "complete":
        return jsonify({"error": "Job not ready"}), 404

    clip_dir = CLIPS_DIR / job_id
    memory_file = io.BytesIO()

    with zipfile.ZipFile(memory_file, "w", zipfile.ZIP_DEFLATED) as zf:
        for clip in job["clips"]:
            file_path = clip_dir / clip["filename"]
            if file_path.exists():
                zf.write(file_path, clip["filename"])

    memory_file.seek(0)
    safe_title = re.sub(r'[^\w\s-]', '', job["video_info"]["title"])[:40].strip()
    return send_file(
        memory_file,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{safe_title}_clips.zip",
    )


@app.route("/api/history")
def get_history():
    """Return persisted list of completed jobs for history sidebar."""
    return jsonify(load_job_history())


@app.route("/api/history", methods=["DELETE"])
def clear_history():
    """Delete history file and return success status."""
    try:
        if HISTORY_FILE.exists():
            HISTORY_FILE.unlink()
    except Exception:
        pass
    return jsonify({"status": "ok"})


@app.route("/api/experiments")
def get_experiments():
    """Return recent experiment rows (newest first) for analysis dashboards."""
    try:
        limit = int(request.args.get("limit", 200))
    except ValueError:
        limit = 200
    limit = max(1, min(limit, 2000))
    return jsonify(load_experiment_logs(limit=limit))


@app.route("/api/experiments/export.csv")
def export_experiments_csv():
    """Export experiment rows to CSV for thesis tables and appendix artifacts."""
    rows = load_experiment_logs(limit=10000)
    fieldnames = [
        "job_id", "outcome", "status", "source_type", "video_url", "video_title",
        "requested_num_clips", "requested_clip_duration", "selected_clip_count", "rendered_clip_count",
        "sub_style", "aspect_ratio", "sub_language", "source_lang", "speech_model",
        "watermark", "speaker_detect", "crop_style", "funny_edit", "dead_air_skip",
        "curiosity_loop", "jump_cut", "emoji_subtitles", "custom_prompt_used",
        "created_at", "finished_at", "elapsed_seconds", "error",
    ]

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in fieldnames})

    csv_text = "\ufeff" + buf.getvalue()
    return Response(
        csv_text,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=experiment_runs.csv"},
    )


@app.route("/api/subtitle-styles")
def get_subtitle_styles():
    """Return subtitle style presets (id + display name)."""
    styles = []
    for key, val in SUBTITLE_STYLES.items():
        styles.append({"id": key, "name": val["name"]})
    return jsonify(styles)


@app.route("/api/subtitle-languages")
def get_subtitle_languages():
    """Return supported subtitle translation target languages."""
    return jsonify(SUBTITLE_LANGUAGES)


@app.route("/api/watermark", methods=["POST"])
def upload_watermark():
    """Upload and activate one watermark image used during clip rendering."""
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "No file selected"}), 400
    # Check file size (max 5MB)
    file.seek(0, 2)  # seek to end
    size = file.tell()
    file.seek(0)  # seek back to start
    if size > 5 * 1024 * 1024:
        return jsonify({"error": "File too large. Maximum size is 5MB."}), 400
    ext = Path(file.filename).suffix.lower()
    if ext not in ('.png', '.jpg', '.jpeg', '.webp'):
        return jsonify({"error": "Use PNG, JPG, or WebP format."}), 400
    # Remove old watermarks
    for old in WATERMARK_DIR.glob("watermark.*"):
        old.unlink()
    save_path = WATERMARK_DIR / f"watermark{ext}"
    file.save(str(save_path))
    return jsonify({"status": "ok", "filename": save_path.name})


@app.route("/api/watermark", methods=["DELETE"])
def remove_watermark():
    """Remove current watermark asset from disk."""
    for old in WATERMARK_DIR.glob("watermark.*"):
        old.unlink()
    return jsonify({"status": "ok"})


@app.route("/api/watermark")
def check_watermark():
    """Return whether watermark exists and provide active filename if present."""
    wm = get_active_watermark()
    if wm:
        return jsonify({"has_watermark": True, "filename": Path(wm).name})
    return jsonify({"has_watermark": False})


@app.route("/api/watermark/preview")
def preview_watermark():
    """Serve active watermark file so frontend can preview it."""
    wm = get_active_watermark()
    if not wm:
        return jsonify({"error": "No watermark"}), 404
    return send_from_directory(str(WATERMARK_DIR), Path(wm).name)


@app.route("/api/clip/<job_id>/<filename>/thumbnail")
def get_thumbnail(job_id, filename):
    """Serve thumbnail for a clip using layered fallback lookup strategy."""
    clip_dir = CLIPS_DIR / job_id

    # First, try to find the thumbnail via the job's clip data (clip_N_thumb.jpg)
    job = _get_job(job_id)
    if job and job.get("clips"):
        for clip in job["clips"]:
            if clip.get("filename") == filename and clip.get("thumbnail"):
                thumb_name = clip["thumbnail"]
                thumb_path = clip_dir / thumb_name
                if thumb_path.exists():
                    return send_from_directory(str(clip_dir), thumb_name)

    # Fallback: try matching by filename stem
    thumb_name = Path(filename).stem + "_thumb.jpg"
    thumb_path = clip_dir / thumb_name
    if thumb_path.exists():
        return send_from_directory(str(clip_dir), thumb_name)

    # Fallback: scan directory for any matching thumb by clip index
    stem = Path(filename).stem
    m = re.match(r'clip_(\d+)', stem)
    if m:
        idx_thumb = f"clip_{m.group(1)}_thumb.jpg"
        idx_path = clip_dir / idx_thumb
        if idx_path.exists():
            return send_from_directory(str(clip_dir), idx_thumb)

    return jsonify({"error": "Thumbnail not found"}), 404


@app.route("/api/job/<job_id>/clip/<int:clip_index>/thumbnails")
def get_thumbnail_variants(job_id, clip_index):
    """Return selected thumbnail + generated variants for one clip."""
    job = _get_job(job_id)
    if not job or job["status"] != "complete":
        return jsonify({"error": "Job not ready"}), 404

    clip = None
    for c in job.get("clips", []):
        if c["clip_index"] == clip_index:
            clip = c
            break

    if not clip:
        return jsonify({"error": "Clip not found"}), 404

    return jsonify({
        "current": clip.get("thumbnail"),
        "variants": clip.get("thumbnail_variants", []),
    })


@app.route("/api/job/<job_id>/clip/<int:clip_index>/select-thumbnail", methods=["POST"])
def select_thumbnail_route(job_id, clip_index):
    """Persist chosen thumbnail filename into clip metadata."""
    job = _get_job(job_id)
    if not job or job["status"] != "complete":
        return jsonify({"error": "Job not ready"}), 404

    data = request.json
    thumb_filename = data.get("thumbnail")

    if not thumb_filename:
        return jsonify({"error": "No thumbnail specified"}), 400

    for c in job.get("clips", []):
        if c["clip_index"] == clip_index:
            thumb_path = CLIPS_DIR / job_id / thumb_filename
            if not thumb_path.exists():
                return jsonify({"error": "Thumbnail file not found"}), 404
            c["thumbnail"] = thumb_filename
            return jsonify({"status": "ok", "thumbnail": thumb_filename})

    return jsonify({"error": "Clip not found"}), 404


@app.route("/api/clip/<job_id>/thumb/<filename>")
def serve_thumbnail_variant(job_id, filename):
    """Serve specific thumbnail variant image file from clip directory."""
    clip_dir = CLIPS_DIR / job_id
    if not (clip_dir / filename).exists():
        return jsonify({"error": "Not found"}), 404
    return send_from_directory(str(clip_dir), filename)


@app.route("/api/trending")
def get_trending():
    """Return trending YouTube videos by region for inspiration panel."""
    region = request.args.get("region", "ID")
    count = int(request.args.get("count", 15))
    try:
        videos = scan_trending_videos(region=region, count=min(count, 30))
        return jsonify({"videos": videos})
    except Exception as e:
        return jsonify({"error": str(e), "videos": []}), 500


@app.route("/api/clip/<job_id>/<filename>/seo")
def serve_seo_file(job_id, filename):
    """Serve generated SEO helper text file for one clip."""
    clip_dir = CLIPS_DIR / job_id
    seo_file = clip_dir / filename
    if not seo_file.exists():
        return jsonify({"error": "SEO file not found"}), 404
    return send_from_directory(str(clip_dir), filename, mimetype="text/plain")


@app.route("/api/branding", methods=["GET"])
def get_branding():
    """Load saved branding defaults used by frontend settings panel."""
    return jsonify(load_branding())


@app.route("/api/branding", methods=["POST"])
def update_branding():
    """Persist branding config with allowlisted keys only."""
    data = request.json or {}
    current = load_branding()
    # Only update allowed keys
    for key in DEFAULT_BRANDING:
        if key in data:
            current[key] = data[key]
    save_branding(current)
    return jsonify({"status": "saved", "branding": current})


# ─── #105 Webhook API ─────────────────────────────────────────────────────────
@app.route("/api/webhooks", methods=["GET"])
def get_webhooks():
    """Load webhook delivery configuration for frontend editor."""
    return jsonify(load_webhook_config())


@app.route("/api/webhooks", methods=["POST"])
def update_webhooks():
    """Persist webhook configuration with allowlisted keys only."""
    data = request.json or {}
    current = load_webhook_config()
    for key in DEFAULT_WEBHOOK_CONFIG:
        if key in data:
            current[key] = data[key]
    save_webhook_config(current)
    return jsonify({"status": "saved", "config": current})


@app.route("/api/webhooks/test", methods=["POST"])
def test_webhook():
    """Send synthetic completion payload to configured webhooks."""
    fake_job = {
        "id": "test-webhook",
        "video_info": {"title": "Test Video — Webhook Check"},
        "clips": [{"clip_index": 1}],
        "status": "complete",
    }
    try:
        send_webhook_notification(fake_job)
        return jsonify({"status": "sent"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── #92 Smart Recap API ─────────────────────────────────────────────────────
@app.route("/api/job/<job_id>/recap", methods=["POST"])
def generate_recap(job_id):
    """Generate AI recap object from saved transcript of a job."""
    job = _get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    segments = job.get("_segments", [])
    if not segments:
        return jsonify({"error": "No transcript available for this job"}), 400

    video_title = job.get("video_info", {}).get("title", "Unknown")
    transcript_text = format_transcript_for_ai(segments)

    try:
        recap = generate_smart_recap(transcript_text, video_title)
        # Save recap to job
        job["recap"] = recap
        # Also save as text file in clips dir
        recap_path = CLIPS_DIR / job_id / "recap.txt"
        recap_path.parent.mkdir(parents=True, exist_ok=True)
        with open(recap_path, "w", encoding="utf-8") as f:
            f.write(f"📝 SMART RECAP — {video_title}\n")
            f.write(f"{'=' * 50}\n\n")
            f.write(f"🎙️ Narration Script:\n{recap.get('recap_script', '')}\n\n")
            f.write(f"📊 Details:\n")
            f.write(f"  Words: {recap.get('word_count', 'N/A')}\n")
            f.write(f"  Duration: ~{recap.get('estimated_duration_seconds', 'N/A')}s\n")
            f.write(f"  Hook: {recap.get('hook_line', '')}\n\n")
            f.write(f"📌 Key Moments:\n")
            for km in recap.get("key_moments", []):
                f.write(f"  [{km.get('timestamp', 0):.0f}s] {km.get('label', '')}\n")
            f.write(f"\n📋 Summary Bullets:\n")
            for b in recap.get("summary_bullets", []):
                f.write(f"  • {b}\n")
        return jsonify({"status": "ok", "recap": recap})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── #102 Niche Gap API ──────────────────────────────────────────────────────
@app.route("/api/niche-gaps", methods=["POST"])
def get_niche_gaps():
    """Run niche gap analysis prompt and return structured opportunities."""
    data = request.json or {}
    niche = data.get("niche", "").strip()
    if not niche:
        return jsonify({"error": "Niche is required"}), 400

    competitors = data.get("competitors", [])
    if isinstance(competitors, str):
        competitors = [c.strip() for c in competitors.split(",") if c.strip()]

    try:
        result = find_niche_gaps(niche, competitors)
        return jsonify({"status": "ok", "analysis": result})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── #103 Viral Pattern API ──────────────────────────────────────────────────
@app.route("/api/viral-patterns", methods=["POST"])
def get_viral_patterns():
    """Fetch trending seed set and return AI-derived viral pattern analysis."""
    data = request.json or {}
    region = data.get("region", "ID")
    count = int(data.get("count", 15))

    try:
        # Fetch trending videos first
        videos = scan_trending_videos(region=region, count=min(count, 30))
        if not videos:
            return jsonify({"error": "Could not fetch trending videos"}), 500

        # Analyze patterns
        analysis = analyze_viral_patterns(videos)
        analysis["source_videos"] = len(videos)
        return jsonify({"status": "ok", "analysis": analysis})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    # Restore completed jobs from disk so history/polling survives server restart.
    _backfill_existing_jobs()
    print("🎬 AI Clipper running at http://localhost:5000")
    app.run(debug=True, port=5000)
