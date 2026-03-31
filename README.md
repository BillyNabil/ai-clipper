# AI Clipper

AI Clipper is a local Flask + vanilla JS app that turns long YouTube videos into short, social-ready clips.

It uses:
- Gemini for moment selection and growth analysis
- yt-dlp for metadata + downloads
- WhisperX / Faster-Whisper for precise subtitle timing
- ffmpeg for clipping, subtitles, aspect conversion, thumbnails, and post-processing

## What You Can Do

- Analyze a YouTube URL and get AI-suggested clip moments with viral scoring.
- Review suggestions before processing.
- Preview and edit subtitle chunks (text, timing, speaker) before final render.
- Render clips in multiple aspect ratios: `9:16`, `3:4`, `16:9`, `1:1`.
- Choose subtitle style (`bold`, `minimal`, `neon`, `karaoke`, `none`) and colors.
- Translate subtitles to supported languages (or keep original).
- Use speaker color mapping for multi-speaker subtitles.
- Upload watermark logo and optional source credits overlay.
- Apply post-processing modes: jump cuts, dead-air skipping, curiosity loop, funny edits.
- Generate thumbnails + A/B thumbnail variants.
- Generate SEO text files for each clip (titles, captions, tags, posting notes).
- Re-trim completed clips in UI and re-render single-clip subtitle edits.
- Download clips individually or as ZIP.
- Persist job history and restore completed jobs.
- Configure webhooks (Discord, Telegram, custom endpoint) for pipeline notifications.
- Use AI growth helpers: smart recap, niche gap analysis, viral pattern analysis.

## Architecture

- Backend: `backend/app.py`
	- Serves API and static frontend
	- Handles async job lifecycle via background threads
	- Stores jobs in memory and persists completed jobs to disk
- Frontend: `frontend/index.html`, `frontend/app.js`, `frontend/style.css`
	- Single-page workflow UI
	- Polls job status and drives preview/edit/render stages

### Processing Stages

1. `POST /api/clip` creates a job and starts transcript + AI analysis.
2. Job enters `preview` with clip suggestions.
3. `POST /api/job/<job_id>/confirm` stores settings and starts download/transcription.
4. Job enters `subtitle_preview` with editable chunks.
5. `POST /api/job/<job_id>/render` finalizes subtitles and renders clips.
6. Job enters `complete`, thumbnails/SEO are generated, and history is updated.

## Requirements

- Python `3.10+`
- ffmpeg + ffprobe available in `PATH`
- Gemini API key
- Windows users with NVIDIA GPU: CUDA-compatible PyTorch strongly recommended

Quick checks:

```powershell
python --version
ffmpeg -version
ffprobe -version
```

## Setup

### Skripsi Quick Start (One Command)

For a reproducible Windows run, use:

```powershell
cd C:\Coder\ai-clipper
.\thesis-quickstart.ps1
```

Optional flags:

```powershell
.\thesis-quickstart.ps1 -Gpu
.\thesis-quickstart.ps1 -SkipInstall
```

This command path standardizes environment creation, dependency install, `.env` bootstrap, and backend startup.

### Option A: Standard setup

```powershell
cd C:\Coder\ai-clipper
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Then edit `.env` and set:

```env
GEMINI_API_KEY=your_key_here
```

### Option B: GPU-oriented setup (Windows)

Run:

```powershell
setup-gpu.bat
```

This script:
- creates/activates `venv`
- installs CUDA PyTorch first
- installs requirements
- verifies CUDA

## Run

```powershell
cd C:\Coder\ai-clipper\backend
python app.py
```

Open: `http://localhost:5000`

## Configuration

Environment values are loaded from `.env`.

| Variable | Description | Default |
| --- | --- | --- |
| `GEMINI_API_KEY` | One or multiple Gemini keys (comma-separated) | required |
| `WHISPER_MODEL` | WhisperX model size | `medium` |
| `FASTER_WHISPER_MODEL` | Faster-Whisper model size | `large-v3` |
| `WHISPER_LANGUAGE` | Force language code for transcription | auto |

Notes:
- Multiple Gemini keys are rotated round-robin to spread quota.
- Subtitle source language and output subtitle language are separate UI controls.

## Data and Persistence

When running from `backend/`, generated data lives under:

- `backend/clips/<job_id>/`
- `backend/downloads/`
- `backend/watermarks/`
- `backend/jobs_history.json`
- `backend/experiment_runs.jsonl`

Completed job metadata is persisted to `backend/clips/<job_id>/job_data.json`.
The app can restore these jobs after restart.

### Experiment Logging (for thesis results)

Each completed/failed pipeline run is automatically logged to `backend/experiment_runs.jsonl` with:

- input setup (`num_clips`, duration preset, source type, style settings)
- execution summary (elapsed seconds, selected clip count, rendered clip count)
- final outcome (`completed`, `failed_in_analyze`, `failed_in_prepare`, `failed_in_render`)
- captured error text (if any)

Useful endpoints:

- `GET /api/experiments?limit=200` - JSON run logs (newest first)
- `GET /api/experiments/export.csv` - CSV export for thesis tables/appendix

## API Summary

### Job lifecycle

- `POST /api/clip` - create analysis job
- `GET /api/job/<job_id>` - poll job status
- `POST /api/job/<job_id>/confirm` - confirm selected suggestions + settings
- `GET /api/job/<job_id>/subtitle_preview` - fetch editable subtitle chunks
- `POST /api/job/<job_id>/render` - render final clips

### Clip operations

- `POST /api/job/<job_id>/trim` - re-trim completed clip
- `GET /api/job/<job_id>/clip/<clip_index>/subtitles`
- `POST /api/job/<job_id>/clip/<clip_index>/subtitles`
- `GET /api/clip/<job_id>/<filename>`
- `GET /api/clip/<job_id>/<filename>/preview`
- `GET /api/download-all/<job_id>`

### Assets

- `POST /api/watermark`
- `DELETE /api/watermark`
- `GET /api/watermark`
- `GET /api/watermark/preview`
- `GET /api/clip/<job_id>/<filename>/thumbnail`
- `GET /api/job/<job_id>/clip/<clip_index>/thumbnails`
- `POST /api/job/<job_id>/clip/<clip_index>/select-thumbnail`
- `GET /api/clip/<job_id>/thumb/<filename>`
- `GET /api/clip/<job_id>/<filename>/seo`

### Metadata and tools

- `GET /api/history`
- `DELETE /api/history`
- `GET /api/experiments`
- `GET /api/experiments/export.csv`
- `GET /api/subtitle-styles`
- `GET /api/subtitle-languages`
- `GET /api/trending`
- `GET /api/branding`
- `POST /api/branding`
- `GET /api/webhooks`
- `POST /api/webhooks`
- `POST /api/webhooks/test`
- `POST /api/job/<job_id>/recap`
- `POST /api/niche-gaps`
- `POST /api/viral-patterns`

## Frontend Workflow

1. Paste YouTube URL.
2. Choose clip count/duration and style settings.
3. Start analysis.
4. Select suggested clips.
5. Review/edit subtitle chunks in subtitle preview.
6. Render clips.
7. Copy SEO text, choose thumbnail variants, download/share.

## Thesis Technical Reference

One-page architecture and endpoint mapping is provided in:

- `docs/skripsi-technical-reference.md`

Use it for writing Bab 3/Bab 4 (flow explanation, API mapping, and evaluation protocol).

## Security Notes

- Do not commit real API keys, webhook URLs, or bot tokens.
- Rotate any key/token that was ever committed or shared.
- Keep `.env` and webhook credentials private.

## Troubleshooting

- `No GEMINI_API_KEY set`:
	- Add `GEMINI_API_KEY` in `.env`.
- YouTube download issues / bot detection:
	- Retry with a different video/link and ensure connection is stable.
- Slow or missing word timestamps:
	- Switch speech model (`WhisperX` vs `Faster-Whisper`) in UI.
	- Reduce model size if GPU memory is limited.
- ffmpeg errors:
	- Verify `ffmpeg` and `ffprobe` commands are available in terminal.
- CUDA OOM on RTX 3050 4GB:
	- Prefer medium-size model settings and close other GPU-heavy apps.

## Project Structure

```text
ai-clipper/
├── backend/
│   ├── app.py
│   ├── branding.json
│   ├── webhook_config.json
│   ├── clips/
│   ├── downloads/
│   └── watermarks/
├── frontend/
│   ├── index.html
│   ├── app.js
│   └── style.css
├── requirements.txt
├── setup-gpu.bat
├── script.ps1
├── thesis-quickstart.ps1
├── docs/
│   └── skripsi-technical-reference.md
└── README.md
```

## License

MIT
