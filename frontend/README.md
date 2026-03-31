# Frontend (Vanilla JS SPA)

The frontend is a no-build, static UI served by Flask from this folder.

## Files

- `index.html` - app shell and sections
- `app.js` - workflow logic, API calls, polling, editors
- `style.css` - UI styling and responsive behavior

## Key UX Flows

- Start clipping job from YouTube URL
- Poll backend job state
- Select suggested clips before processing
- Subtitle preview/editor before final render
- View results with playback, trim actions, thumbnail selection, SEO copy helpers
- Watermark upload/remove and webhook configuration
- Restore last job on page refresh

## Frontend State

Main state values in `app.js`:

- `currentJobId`
- `pollTimer`
- `hasWatermark`
- subtitle preview/editor local state objects

Settings templates are saved in browser `localStorage`.

## API Usage Pattern

- Start with `POST /api/clip`
- Poll `GET /api/job/<job_id>`
- Confirm selected clips via `POST /api/job/<job_id>/confirm`
- Preview subtitles with `GET /api/job/<job_id>/subtitle_preview`
- Render via `POST /api/job/<job_id>/render`

Additional endpoints cover trimming, subtitle edits, history, branding, webhooks, and analytics helpers.

## Development

No bundler or build step required.

Backend serves this folder directly, so update files and refresh browser.

## Notes

Some legacy functions remain in `app.js` for optional/older panels. Keep route compatibility in mind when refactoring.
