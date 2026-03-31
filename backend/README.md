# Backend (Flask API)

This backend powers AI Clipper's job pipeline, media processing, and API surface.

## Runtime

- Framework: Flask + Flask-CORS
- Main file: `app.py`
- Default URL: `http://localhost:5000`
- Static frontend served from `../frontend`

Run:

```powershell
cd C:\Coder\ai-clipper\backend
python app.py
```

## Core Responsibilities

- Job orchestration (`queued` -> `analyzing` -> `preview` -> `downloading` -> `subtitle_preview` -> `clipping` -> `complete`)
- Transcript acquisition (YouTube transcript API, Gemini audio fallback)
- AI clip suggestion and metadata generation
- Video download with yt-dlp
- Word-level timestamps with WhisperX / Faster-Whisper
- Subtitle rendering (`.ass`) with styles, animations, speaker colors
- ffmpeg clipping, aspect conversion, watermark, and post effects
- Thumbnail and SEO text generation
- Job history and disk persistence

## Local Storage

Generated assets and state are written inside this folder:

- `clips/<job_id>/` - rendered clips, thumbnails, SEO files, job metadata
- `downloads/` - temporary source downloads
- `watermarks/` - active watermark image
- `jobs_history.json` - recent completed jobs
- `experiment_runs.jsonl` - structured run logs for analysis/export
- `branding.json` - persisted branding defaults
- `webhook_config.json` - persisted webhook settings

## Environment Variables

- `GEMINI_API_KEY` (required)
- `WHISPER_MODEL` (optional, default `medium`)
- `FASTER_WHISPER_MODEL` (optional, default `large-v3`)
- `WHISPER_LANGUAGE` (optional)

## Main API Groups

- Job flow: `/api/clip`, `/api/job/<job_id>`, `/confirm`, `/subtitle_preview`, `/render`
- Clip operations: `/trim`, subtitle get/save, clip file download/preview, zip download
- Assets: watermark routes, thumbnails, SEO file serving
- Utility: history, subtitle styles/languages, trending
- Experiment logs: `/api/experiments`, `/api/experiments/export.csv`
- Integrations: branding + webhooks
- AI tools: recap, niche-gaps, viral-patterns

## Notes for Development

- Jobs are in-memory during runtime; completed jobs are also persisted to disk.
- A background cleanup thread removes old terminal-state jobs.
- yt-dlp requests include anti-ban settings and optional cookie support.
- Gemini calls include retry, model fallback, and API key rotation.

## Security

- Never commit real API keys, webhook tokens, or cookies.
- Treat `webhook_config.json` as sensitive if populated.
