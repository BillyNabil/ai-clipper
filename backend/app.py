import os
import re
import json
import uuid
import glob
import shutil
import subprocess
import socket
from pathlib import Path
from flask import Flask, request, jsonify, send_from_directory, send_file
from flask_cors import CORS
from dotenv import load_dotenv
from google import genai
from youtube_transcript_api import YouTubeTranscriptApi
import yt_dlp
import threading
import time

load_dotenv()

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

# Configuration
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
CLIPS_DIR = Path("clips")
DOWNLOADS_DIR = Path("downloads")
CLIPS_DIR.mkdir(exist_ok=True)
DOWNLOADS_DIR.mkdir(exist_ok=True)
HISTORY_FILE = Path("jobs_history.json")
WATERMARK_DIR = Path("watermarks")
WATERMARK_DIR.mkdir(exist_ok=True)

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
    "16:9": {"w": 1920, "h": 1080, "margin_v": 60, "font_scale": 0.7},
    "1:1":  {"w": 1080, "h": 1080, "margin_v": 100, "font_scale": 0.85},
}

# ─── Gemini API: model fallback list + retry helper ──────────────────────────
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]

def call_gemini(client, *, contents, config, models=None):
    """Call Gemini generate_content with retry + automatic model fallback.

    On 429 RESOURCE_EXHAUSTED for one model the next model in the list is
    tried (each model has its own free-tier quota).  Within each model we
    retry up to 3 times with exponential back-off.
    """
    from google.genai.errors import ClientError

    models = models or GEMINI_MODELS
    last_err = None

    for model in models:
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                print(f"🤖 Calling {model} (attempt {attempt}/{max_retries})")
                return client.models.generate_content(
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

    # All models exhausted
    raise last_err  # type: ignore[misc]

# ─── Subtitle Style Presets ───────────────────────────────────────────────────
SUBTITLE_STYLES = {
    "bold": {
        "name": "Bold Pop",
        "style": "Style: Default,Arial Black,52,&H00FFFFFF,&H000000FF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,4,0,2,40,40,180,1",
    },
    "minimal": {
        "name": "Minimal",
        "style": "Style: Default,Arial,42,&H00FFFFFF,&H000000FF,&H50000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,40,40,200,1",
    },
    "neon": {
        "name": "Neon Glow",
        "style": "Style: Default,Impact,56,&H0000FFFF,&H000000FF,&H00FF00FF,&H96000000,-1,0,0,0,100,100,0,0,1,3,2,2,40,40,170,1",
    },
    "karaoke": {
        "name": "Karaoke",
        "style": "Style: Default,Arial Black,50,&H0000FFFF,&H000000FF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,4,0,2,40,40,180,1",
    },
    "none": {
        "name": "No Subtitles",
        "style": None,
    },
}

# In-memory job store
jobs = {}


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


def cleanup_old_jobs(max_age_seconds=3600):
    """Remove jobs older than max_age_seconds and delete their clip files."""
    now = time.time()
    expired = [jid for jid, j in jobs.items() if now - j.get("created_at", now) > max_age_seconds]
    for jid in expired:
        # Delete clip files
        clip_dir = CLIPS_DIR / jid
        if clip_dir.exists():
            shutil.rmtree(clip_dir, ignore_errors=True)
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
        client = genai.Client(api_key=GEMINI_API_KEY)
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
    client = genai.Client(api_key=GEMINI_API_KEY)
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


def format_transcript_for_ai(segments: list[dict]) -> str:
    """Format transcript segments with precise second-level timestamps."""
    lines = []
    for seg in segments:
        start = seg["start"]
        end_time = start + seg["duration"]
        lines.append(f"[{start:.1f}s-{end_time:.1f}s] {seg['text']}")
    return "\n".join(lines)


def download_audio_only(video_url: str, output_dir: str, filename_base: str) -> str:
    """Download only the audio track from a YouTube video (fast, small file).
    Returns the path to the downloaded audio file."""
    output_template = os.path.join(output_dir, filename_base + ".%(ext)s")
    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
        "outtmpl": output_template,
        "quiet": True,
        "no_warnings": True,
    }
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
    client = genai.Client(api_key=GEMINI_API_KEY)

    print(f"📤 Uploading audio to Gemini for transcription...")
    uploaded_file = client.files.upload(file=audio_path)

    # Wait for file to be processed
    import time as _time
    while uploaded_file.state and str(uploaded_file.state) == "PROCESSING":
        print("⏳ Waiting for audio processing...")
        _time.sleep(3)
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


def analyze_with_ai(transcript_text: str, video_title: str, num_clips: int = 5, clip_duration: str = "30-90", custom_prompt: str = "") -> list[dict]:
    """Use Gemini 2.5 Flash to analyze transcript and find the best clip moments."""
    client = genai.Client(api_key=GEMINI_API_KEY)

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

    prompt = f"""You are a world-class short-form video editor who creates viral TikTok, YouTube Shorts, and Instagram Reels content. Your job is to find the {num_clips} absolute BEST moments from this video that will hook viewers instantly.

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

TIMESTAMP RULES (VERY IMPORTANT):
- Use the EXACT second values from the transcript timestamps
- "start" = the timestamp of the FIRST transcript line of the clip
- "end" = the END timestamp of the LAST transcript line of the clip
- START the clip 3-5 seconds BEFORE the hook moment for a smooth intro
- END the clip at a natural pause, NOT mid-sentence
- Each clip MUST be between {clip_duration} seconds long
- MINIMUM {min_dur} seconds per clip — NO EXCEPTIONS

CLIP QUALITY RULES:
- Each clip must make sense WITHOUT any other context — a stranger should understand it
- The clip should have a clear POINT or PUNCHLINE
- Avoid starting mid-conversation without context
- Avoid ending abruptly — find a natural stopping point
- If the best moment is short, include surrounding buildup and reaction
- Space clips across the video — don't cluster them together
- Prioritize QUALITY over quantity — every clip must be genuinely interesting
{custom_section}
Respond ONLY with a valid JSON array (no markdown, no code fences):
[
  {{
    "title": "Short Catchy Title",
    "start": 120.0,
    "end": 180.0,
    "description": "Brief reason this is clip-worthy",
    "score": 8,
    "social_title": "Attention-grabbing title for TikTok/Reels/Shorts (with emojis, max 80 chars)",
    "caption": "Engaging social media caption with a hook, 2-3 sentences, call-to-action, and 5-8 relevant hashtags"
  }}
]"""

    response = call_gemini(
        client,
        contents=prompt,
        config={
            "temperature": 0.4,
            "max_output_tokens": 8192,
            "system_instruction": "You are a professional viral content editor. Respond with valid, complete JSON only. Keep titles under 8 words and descriptions under 15 words. Use precise timestamps from the provided transcript.",
        },
    )

    content = response.text.strip()
    # Strip markdown code fences if present
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\n?", "", content)
        content = re.sub(r"\n?```$", "", content)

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

    # Post-process: enforce minimum clip duration
    for clip in clips:
        duration = clip.get("end", 0) - clip.get("start", 0)
        if duration < min_dur:
            # Expand the clip to meet minimum duration
            needed = min_dur - duration
            # Add more context before and after
            clip["start"] = max(0, clip["start"] - needed / 2)
            clip["end"] = clip["end"] + needed / 2

    # Sort by score descending
    clips.sort(key=lambda x: x.get("score", 0), reverse=True)
    return clips


def generate_subtitle_file(segments: list[dict], start: float, end: float, output_path: str, sub_style: str = "bold", aspect_ratio: str = "9:16"):
    """Generate an ASS subtitle file for any aspect ratio.
    Shows 1 line at a time with accurate timing based on segment boundaries.
    sub_style: bold, minimal, neon, karaoke, none"""
    if sub_style == "none":
        return False

    # Step 1: Collect segments that overlap with clip range and sort by start time
    clip_segments = []
    for seg in segments:
        seg_start = seg["start"]
        seg_end = seg_start + seg["duration"]
        if seg_end > start and seg_start < end:
            clip_segments.append({
                "start": seg_start,
                "end": seg_end,
                "text": seg["text"].strip(),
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

    # Step 3: Split each segment into word chunks (~4 words per line)
    MAX_WORDS = 4
    chunks = []

    for seg in clip_segments:
        words = seg["text"].split()
        if not words:
            continue

        seg_start_rel = seg["start"] - start  # relative to clip start
        seg_end_rel = seg["end"] - start

        # Clamp to clip boundaries (0 to clip_duration)
        clip_dur = end - start
        seg_start_rel = max(0.0, seg_start_rel)
        seg_end_rel = min(clip_dur, seg_end_rel)
        if seg_start_rel >= seg_end_rel:
            continue

        seg_dur = seg_end_rel - seg_start_rel

        # Create word groups
        word_groups = []
        for i in range(0, len(words), MAX_WORDS):
            word_groups.append(" ".join(words[i:i + MAX_WORDS]))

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
            # Minimum display time: 0.4s per chunk
            group_dur = max(group_dur, 0.4)

            chunk_end = min(current_time + group_dur, seg_end_rel)

            if current_time < chunk_end:
                chunks.append((
                    round(current_time, 2),
                    round(chunk_end, 2),
                    group_text.upper()
                ))

            current_time = chunk_end

    if not chunks:
        return False

    # Step 4: Final cleanup — remove overlaps and tiny gaps
    chunks.sort(key=lambda x: x[0])
    clean_chunks = []
    for i, (cs, ce, text) in enumerate(chunks):
        # Ensure no overlap with next chunk
        if i + 1 < len(chunks):
            next_start = chunks[i + 1][0]
            if ce > next_start:
                ce = next_start - 0.02  # tiny gap to prevent visual overlap
        # Skip if too short
        if ce - cs < 0.1:
            continue
        clean_chunks.append((cs, ce, text))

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

    style_line = SUBTITLE_STYLES.get(sub_style, SUBTITLE_STYLES["bold"])["style"]
    if not style_line:
        return False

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

    ass_content = f"""[Script Info]
Title: AI Clipper Subtitles
ScriptType: v4.00+
WrapStyle: 0
PlayResX: {ar_cfg['w']}
PlayResY: {ar_cfg['h']}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for cs, ce, text in clean_chunks:
        events.append(f"Dialogue: 0,{secs_to_ass(cs)},{secs_to_ass(ce)},Default,,0,0,0,,{text}")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(ass_content)
        f.write("\n".join(events))
        f.write("\n")

    return True


def download_video(video_url: str, output_path: str) -> dict:
    """Download a YouTube video at the best available quality using yt-dlp."""
    ydl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        "outtmpl": output_path,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(video_url, download=True)
        return {
            "title": info.get("title", "Unknown"),
            "duration": info.get("duration", 0),
            "thumbnail": info.get("thumbnail", ""),
        }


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

    # Build inputs
    has_watermark = watermark_path and os.path.exists(watermark_path)
    inputs = ["-ss", str(start), "-i", input_path]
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
            f"[bg]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},gblur=sigma=40[bg_blur];"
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

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-t", str(duration),
        "-filter_complex", vf,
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


def process_job_analyze(job_id: str, video_url: str, num_clips: int, clip_duration: str, custom_prompt: str = ""):
    """Phase 1: Analyze video and show preview. Waits for user confirmation before clipping."""
    job = jobs[job_id]
    try:
        video_id = extract_video_id(video_url)
        if not video_id:
            job["status"] = "error"
            job["error"] = "Invalid YouTube URL"
            return

        # Step 1: Get transcript
        job["status"] = "analyzing"
        job["step"] = "Fetching video transcript..."
        segments = None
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

        job["_segments"] = segments  # store for phase 2
        transcript_text = format_transcript_for_ai(segments)

        # Step 2: Get video info
        job["step"] = "Getting video information..."
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            info = ydl.extract_info(video_url, download=False)
            video_title = info.get("title", "Unknown Video")
            video_duration = info.get("duration", 0)
            video_thumbnail = info.get("thumbnail", "")

        job["video_info"] = {
            "title": video_title,
            "duration": video_duration,
            "thumbnail": video_thumbnail,
            "video_id": video_id,
        }

        # Step 3: AI Analysis
        job["step"] = "AI is analyzing the best moments..."
        if not GEMINI_API_KEY:
            job["status"] = "error"
            job["error"] = "Gemini API key not configured."
            return

        clip_suggestions = analyze_with_ai(transcript_text, video_title, num_clips, clip_duration, custom_prompt)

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


def process_job_clip(job_id: str, selected_ids: list, sub_style: str = "bold",
                     aspect_ratio: str = "9:16", sub_language: str = "original", use_watermark: bool = False,
                     crop_style: str = "blur"):
    """Phase 2: Download video and cut only the selected clips."""
    job = jobs[job_id]
    try:
        video_url = job["video_url"]
        segments = job.get("_segments", [])
        video_duration = job["video_info"]["duration"] or 0
        all_suggestions = job["clip_suggestions"]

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

        # Step 4: Download video
        job["status"] = "downloading"
        job["step"] = f"Downloading video for {total_clips} clip(s)..."
        job["progress"] = {"current": 0, "total": total_clips, "percent": 0}
        video_path = str(DOWNLOADS_DIR / f"{job_id}.mp4")
        download_video(video_url, video_path)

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

        # Step 5: Cut clips
        job["status"] = "clipping"
        job_clips_dir = CLIPS_DIR / job_id
        job_clips_dir.mkdir(exist_ok=True)

        created_clips = []
        for i, clip in enumerate(selected_clips):
            pct = int((i / total_clips) * 100)
            job["step"] = f"Cutting clip {i + 1}/{total_clips}: {clip['title']}"
            job["progress"] = {"current": i + 1, "total": total_clips, "percent": pct}

            safe_title = re.sub(r'[^\w\s-]', '', clip['title'])[:50].strip()
            clip_filename = f"clip_{i + 1}_{safe_title}.mp4"
            clip_path = str(job_clips_dir / clip_filename)

            start = max(0, clip["start"])
            end = min(clip["end"], video_duration) if video_duration > 0 else clip["end"]

            # Generate subtitle
            subtitle_path = str(job_clips_dir / f"clip_{i + 1}.ass")
            has_subs = generate_subtitle_file(segments, start, end, subtitle_path, sub_style, aspect_ratio)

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

            # Generate thumbnail
            thumb_filename = f"clip_{i + 1}_thumb.jpg"
            thumb_path = str(job_clips_dir / thumb_filename)
            if generate_thumbnail(clip_path, thumb_path, end - start):
                clip_info["thumbnail"] = thumb_filename

            # Generate A/B thumbnail variants
            variants = generate_thumbnail_variants(clip_path, str(job_clips_dir), i + 1, end - start)
            clip_info["thumbnail_variants"] = variants

            created_clips.append(clip_info)

        # Cleanup
        try:
            os.remove(video_path)
        except Exception:
            pass

        job["clips"] = created_clips
        job["status"] = "complete"
        job["step"] = f"Done! {len(created_clips)} clips created."
        job["progress"] = {"current": total_clips, "total": total_clips, "percent": 100}

        # Save to history
        save_to_history(job)

    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        import traceback
        traceback.print_exc()


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/clip", methods=["POST"])
def create_clip_job():
    """Phase 1: Start analysis. Returns job_id. Status goes to 'preview' when done."""
    data = request.json
    video_url = data.get("url", "").strip()
    num_clips = int(data.get("num_clips", 5))
    clip_duration = data.get("clip_duration", "30-90")
    custom_prompt = data.get("custom_prompt", "").strip()

    if not video_url:
        return jsonify({"error": "Please provide a YouTube URL"}), 400

    video_id = extract_video_id(video_url)
    if not video_id:
        return jsonify({"error": "Invalid YouTube URL"}), 400

    cleanup_old_jobs()

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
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
    }

    thread = threading.Thread(target=process_job_analyze, args=(job_id, video_url, num_clips, clip_duration, custom_prompt))
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/job/<job_id>/confirm", methods=["POST"])
def confirm_clips(job_id):
    """Phase 2: User confirms which clips to process."""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["status"] != "preview":
        return jsonify({"error": "Job is not in preview state"}), 400

    data = request.json or {}
    selected_ids = data.get("selected_ids", [])  # list of clip_id integers
    sub_style = data.get("sub_style", "bold")
    aspect_ratio = data.get("aspect_ratio", "9:16")
    sub_language = data.get("sub_language", "original")
    use_watermark = data.get("watermark", False)
    crop_style = data.get("crop_style", "blur")

    # Validate
    if aspect_ratio not in ASPECT_CONFIGS:
        aspect_ratio = "9:16"
    if crop_style not in ("blur", "zoom_blur", "smart_crop"):
        crop_style = "blur"

    # Store settings for re-trim
    job["sub_style"] = sub_style
    job["aspect_ratio"] = aspect_ratio
    job["sub_language"] = sub_language
    job["watermark"] = use_watermark
    job["crop_style"] = crop_style

    # IMPORTANT: Change status BEFORE starting thread so polling doesn't see "preview" again
    job["status"] = "downloading"
    job["step"] = "Preparing to process clips..."

    thread = threading.Thread(
        target=process_job_clip,
        args=(job_id, selected_ids, sub_style, aspect_ratio, sub_language, use_watermark, crop_style)
    )
    thread.daemon = True
    thread.start()

    return jsonify({"status": "processing"})


@app.route("/api/job/<job_id>/trim", methods=["POST"])
def trim_clip(job_id):
    """Re-cut a single clip with adjusted start/end (±5s trimming)."""
    job = jobs.get(job_id)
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

    safe_title = re.sub(r'[^\w\s-]', '', clip_data['title'])[:50].strip()
    clip_filename = f"clip_{clip_index}_{safe_title}.mp4"
    clip_path = str(job_clips_dir / clip_filename)

    # Generate subtitle for new range
    subtitle_path = str(job_clips_dir / f"trim_{clip_index}.ass")
    has_subs = generate_subtitle_file(segments, new_start, new_end, subtitle_path, sub_style, aspect_ratio)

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


@app.route("/api/job/<job_id>")
def get_job_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    # Don't expose internal fields
    safe_job = {k: v for k, v in job.items() if not k.startswith("_")}
    return jsonify(safe_job)


@app.route("/api/clip/<job_id>/<filename>")
def download_clip(job_id, filename):
    clip_dir = CLIPS_DIR / job_id
    return send_from_directory(str(clip_dir), filename, as_attachment=True)


@app.route("/api/clip/<job_id>/<filename>/preview")
def preview_clip(job_id, filename):
    clip_dir = CLIPS_DIR / job_id
    return send_from_directory(str(clip_dir), filename)


@app.route("/api/download-all/<job_id>")
def download_all_clips(job_id):
    """Download all clips as a zip file."""
    import zipfile
    import io

    job = jobs.get(job_id)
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
    """Return job history."""
    return jsonify(load_job_history())


@app.route("/api/history", methods=["DELETE"])
def clear_history():
    """Clear all history."""
    try:
        if HISTORY_FILE.exists():
            HISTORY_FILE.unlink()
    except Exception:
        pass
    return jsonify({"status": "ok"})


@app.route("/api/subtitle-styles")
def get_subtitle_styles():
    """Return available subtitle styles."""
    styles = []
    for key, val in SUBTITLE_STYLES.items():
        styles.append({"id": key, "name": val["name"]})
    return jsonify(styles)


@app.route("/api/subtitle-languages")
def get_subtitle_languages():
    """Return available subtitle languages."""
    return jsonify(SUBTITLE_LANGUAGES)


@app.route("/api/watermark", methods=["POST"])
def upload_watermark():
    """Upload a watermark/logo image."""
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "No file selected"}), 400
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
    """Remove the uploaded watermark."""
    for old in WATERMARK_DIR.glob("watermark.*"):
        old.unlink()
    return jsonify({"status": "ok"})


@app.route("/api/watermark")
def check_watermark():
    """Check if a watermark is uploaded."""
    wm = get_active_watermark()
    if wm:
        return jsonify({"has_watermark": True, "filename": Path(wm).name})
    return jsonify({"has_watermark": False})


@app.route("/api/watermark/preview")
def preview_watermark():
    """Preview the uploaded watermark image."""
    wm = get_active_watermark()
    if not wm:
        return jsonify({"error": "No watermark"}), 404
    return send_from_directory(str(WATERMARK_DIR), Path(wm).name)


@app.route("/api/clip/<job_id>/<filename>/thumbnail")
def get_thumbnail(job_id, filename):
    """Serve the auto-generated thumbnail for a clip."""
    clip_dir = CLIPS_DIR / job_id

    # First, try to find the thumbnail via the job's clip data (clip_N_thumb.jpg)
    job = jobs.get(job_id)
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
    import re as _re
    stem = Path(filename).stem
    m = _re.match(r'clip_(\d+)', stem)
    if m:
        idx_thumb = f"clip_{m.group(1)}_thumb.jpg"
        idx_path = clip_dir / idx_thumb
        if idx_path.exists():
            return send_from_directory(str(clip_dir), idx_thumb)

    return jsonify({"error": "Thumbnail not found"}), 404


@app.route("/api/job/<job_id>/clip/<int:clip_index>/thumbnails")
def get_thumbnail_variants(job_id, clip_index):
    """Get thumbnail variants for a clip."""
    job = jobs.get(job_id)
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
    """Select a thumbnail variant for a clip."""
    job = jobs.get(job_id)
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
    """Serve a thumbnail variant file."""
    clip_dir = CLIPS_DIR / job_id
    if not (clip_dir / filename).exists():
        return jsonify({"error": "Not found"}), 404
    return send_from_directory(str(clip_dir), filename)


if __name__ == "__main__":
    print("🎬 AI Clipper running at http://localhost:5000")
    app.run(debug=True, port=5000)
