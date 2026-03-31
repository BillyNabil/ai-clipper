# Skripsi Technical Reference (AI Clipper)

This page is a compact reference for thesis writing and demo preparation.

## 1) System Architecture

- Frontend: `frontend/index.html`, `frontend/app.js`, `frontend/style.css`
- Backend: `backend/app.py` (Flask API + pipeline orchestration)
- Runtime model: asynchronous background threads with frontend polling

Flow:

1. User submits source (`/api/clip` or `/api/clip/upload`)
2. Backend analyzes transcript and returns candidate moments (`preview`)
3. User confirms selected moments + settings (`/api/job/<id>/confirm`)
4. Backend prepares subtitle preview (`subtitle_preview`)
5. User edits subtitles, then triggers final render (`/api/job/<id>/render`)
6. Backend outputs clips, thumbnails, SEO file, and history (`complete`)

## 2) Core Job States

- `queued`
- `analyzing`
- `preview`
- `downloading`
- `subtitle_preview`
- `clipping`
- `complete`
- `error`

## 3) Endpoint Mapping for Thesis Narrative

### Main pipeline

- `POST /api/clip` : Create YouTube-based job
- `POST /api/clip/upload` : Create local-file job
- `GET /api/job/<job_id>` : Poll current job state
- `POST /api/job/<job_id>/confirm` : Submit selected clips + settings
- `GET /api/job/<job_id>/subtitle_preview` : Load editable subtitle chunks
- `POST /api/job/<job_id>/render` : Start final rendering

### Result operations

- `POST /api/job/<job_id>/trim` : Re-trim completed clip
- `GET /api/download-all/<job_id>` : Download all clips as ZIP
- `GET /api/history` : Read completed jobs history

### Thesis analytics support

- `GET /api/experiments?limit=200` : Read structured experiment logs
- `GET /api/experiments/export.csv` : Export logs to CSV

## 4) Persistent Artifacts

- `backend/jobs_history.json` : History sidebar data
- `backend/experiment_runs.jsonl` : One row per experiment run
- `backend/clips/<job_id>/job_data.json` : Full persisted job metadata
- `backend/clips/<job_id>/clip_*` : Rendered output assets

## 5) Experiment Log Schema (Practical)

Every run includes:

- identity: `job_id`, `source_type`, `video_title`
- input: `requested_num_clips`, `requested_clip_duration`, style settings
- process summary: `selected_clip_count`, `rendered_clip_count`, `elapsed_seconds`
- outcome: `completed` or stage-specific failure label
- debugging context: `error`

## 6) Reproducibility Protocol (Recommended in Methodology)

1. Prepare env with one command:
   - `./thesis-quickstart.ps1`
2. Fix input set (same URLs/files for all runs)
3. Keep settings consistent per scenario (clip count, duration, style, model)
4. Execute N runs per scenario
5. Export CSV from `/api/experiments/export.csv`
6. Build Bab 4 tables from CSV (runtime, success rate, clip count)

## 7) Suggested Metrics for Bab 4

- Success rate = completed runs / total runs
- Average runtime (`elapsed_seconds`)
- Average produced clips (`rendered_clip_count`)
- Failure distribution by outcome (`failed_in_analyze`, `failed_in_prepare`, `failed_in_render`)
