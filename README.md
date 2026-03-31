# AI Clipper

AI Clipper adalah aplikasi web lokal untuk mengubah video panjang menjadi beberapa short clip menggunakan pipeline AI. Aplikasi ini mendukung input YouTube maupun upload file lokal, proses seleksi momen otomatis, editor subtitle, serta rendering akhir dengan watermark, crop style, dan opsi kreatif tambahan.

## Ringkasan Stack

- Backend API: Flask
- Frontend: Vanilla JavaScript (disajikan langsung oleh Flask)
- AI model: Google Gemini (analisis clip, recap, niche gap, viral pattern)
- Video retrieval: yt-dlp
- Transkripsi: WhisperX atau Faster-Whisper
- Media processing: ffmpeg/ffprobe

## Fitur Utama

- Generate clip dari URL YouTube (`/api/clip`) atau upload lokal (`/api/clip/upload`).
- Preview saran clip dari AI sebelum proses lanjut.
- Subtitle preview per clip sebelum render final.
- Edit subtitle final per clip setelah render.
- Pilihan rasio output: `9:16`, `3:4`, `16:9`, `1:1`.
- Pilihan style subtitle, warna subtitle, dan speaker color mapping.
- Watermark upload/remove/preview.
- Re-trim clip hasil tanpa mengulang seluruh job.
- Thumbnail variants dan pemilihan thumbnail aktif.
- Download clip satuan atau ZIP semua clip.
- Job history dan experiment log untuk kebutuhan skripsi.

## Prasyarat Sistem

- Python 3.10+ (direkomendasikan 3.11/3.12).
- `ffmpeg` dan `ffprobe` tersedia di PATH.
- API key Gemini valid pada `.env`.
- Untuk akselerasi GPU: NVIDIA driver + CUDA-compatible PyTorch.

Cek cepat di Windows PowerShell:

```powershell
python --version
ffmpeg -version
ffprobe -version
```

## Struktur Folder

```text
ai-clipper/
|-- backend/
|   |-- app.py
|   |-- branding.json
|   |-- webhook_config.json
|   |-- clips/
|   |-- downloads/
|   `-- watermarks/
|-- frontend/
|   |-- app.js
|   |-- index.html
|   `-- style.css
|-- docs/
|   `-- skripsi-technical-reference.md
|-- requirements.txt
|-- setup-gpu.bat
|-- thesis-quickstart.ps1
`-- README.md
```

## Konfigurasi Environment

Gunakan template:

```powershell
copy .env.example .env
```

Isi minimal pada `.env`:

```env
GEMINI_API_KEY=your-gemini-key-here
WHISPER_MODEL=medium
FASTER_WHISPER_MODEL=large-v3
WHISPER_LANGUAGE=auto
```

Catatan:

- `GEMINI_API_KEY` mendukung multi-key dipisah koma. Backend melakukan rotasi key secara round-robin.
- `WHISPER_LANGUAGE=auto` berarti deteksi bahasa otomatis.

## Instalasi Cepat (Windows)

### Opsi 1 - Quickstart Skripsi

```powershell
cd C:\Coder\ai-clipper
.\thesis-quickstart.ps1
```

Opsi tambahan:

```powershell
.\thesis-quickstart.ps1 -Gpu
.\thesis-quickstart.ps1 -SkipInstall
```

### Opsi 2 - Setup GPU Otomatis

```powershell
cd C:\Coder\ai-clipper
.\setup-gpu.bat
```

Script ini membuat `venv`, install PyTorch CUDA, install `requirements.txt`, lalu verifikasi CUDA.

### Opsi 3 - Manual

```powershell
cd C:\Coder\ai-clipper
python -m venv venv
venv\Scripts\activate
python -m pip install --upgrade pip

# Install PyTorch CUDA dulu (contoh cu121)
pip install torch==2.5.1 torchvision==0.20.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cu121

# Lanjut dependency aplikasi
pip install -r requirements.txt

copy .env.example .env
```

## Menjalankan Aplikasi

```powershell
cd C:\Coder\ai-clipper\backend
..\venv\Scripts\python.exe app.py
```

Server jalan di:

- `http://localhost:5000`

Frontend tidak perlu `npm install`; file statis disajikan langsung oleh Flask.

## Alur Proses Job

1. Buat job via `POST /api/clip` (YouTube) atau `POST /api/clip/upload` (file lokal).
2. Poll status via `GET /api/job/<job_id>` sampai status `preview`.
3. Kirim pilihan clip ke `POST /api/job/<job_id>/confirm`.
4. Ambil subtitle editor payload via `GET /api/job/<job_id>/subtitle_preview`.
5. Kirim hasil edit subtitle ke `POST /api/job/<job_id>/render`.
6. Poll `GET /api/job/<job_id>` sampai status `complete`.
7. Download hasil via endpoint clip individual atau ZIP.

## State Job yang Dipakai Backend

| Status | Arti |
|---|---|
| `queued` | Job sudah dibuat, menunggu proses thread. |
| `analyzing` | Analisis awal/transkrip/saran clip sedang berjalan. |
| `preview` | Saran clip siap dipilih user. |
| `downloading` | Fase persiapan clip setelah konfirmasi. |
| `subtitle_preview` | Data subtitle siap ditinjau/edit sebelum render final. |
| `clipping` | Rendering final clip sedang berjalan. |
| `complete` | Semua clip selesai dan siap diunduh/edit lanjutan. |
| `error` | Proses gagal, cek log backend. |

## Request Payload Penting

### `POST /api/clip` (YouTube)

```json
{
	"url": "https://www.youtube.com/watch?v=...",
	"num_clips": 5,
	"clip_duration": "30-90",
	"custom_prompt": "",
	"source_lang": "auto",
	"speech_model": "whisperx"
}
```

### `POST /api/clip/upload` (multipart)

Field yang dipakai backend:

- `file` (video upload)
- `num_clips`
- `clip_duration`
- `custom_prompt`
- `source_lang`
- `speech_model` (default local upload: `faster_whisper`)

Batas upload video lokal: 2 GB.
Ekstensi yang diizinkan: `.mp4`, `.mov`, `.mkv`, `.webm`, `.avi`, `.m4v`, `.mpg`, `.mpeg`, `.wmv`.

### `POST /api/job/<job_id>/confirm`

Contoh field utama:

```json
{
	"selected_ids": [1, 2, 3],
	"sub_style": "bold",
	"aspect_ratio": "9:16",
	"sub_language": "original",
	"source_lang": "auto",
	"speech_model": "whisperx",
	"watermark": false,
	"crop_style": "blur",
	"speaker_detect": false,
	"funny_edit": "off",
	"sub_color": "#FFFFFF",
	"credits": true,
	"dead_air_skip": false,
	"curiosity_loop": false,
	"jump_cut": false,
	"emoji_subtitles": false
}
```

### `POST /api/job/<job_id>/render`

Backend menerima style override + subtitle chunks final per clip:

```json
{
	"sub_style": "bold",
	"sub_color": "#FFFFFF",
	"stroke_color": "#000000",
	"speaker_colors": {
		"Speaker 1": "#00ffff"
	},
	"clips": [
		{
			"clip_index": 1,
			"chunks": [
				{"start": 0.2, "end": 1.7, "text": "Contoh subtitle", "speaker": "Speaker 1"}
			]
		}
	]
}
```

## Endpoint API Ringkas

| Method | Endpoint | Fungsi |
|---|---|---|
| `GET` | `/` | Serve frontend single-page app. |
| `POST` | `/api/clip` | Buat job dari URL YouTube. |
| `POST` | `/api/clip/upload` | Buat job dari upload video lokal. |
| `GET` | `/api/job/<job_id>` | Poll status job. |
| `POST` | `/api/job/<job_id>/confirm` | Konfirmasi clip terpilih + setting render. |
| `GET` | `/api/job/<job_id>/subtitle_preview` | Ambil subtitle chunks pra-render. |
| `POST` | `/api/job/<job_id>/render` | Mulai render final berdasarkan subtitle editor. |
| `POST` | `/api/job/<job_id>/trim` | Re-trim clip hasil. |
| `GET` | `/api/job/<job_id>/clip/<clip_index>/subtitles` | Ambil subtitle edit per clip hasil. |
| `POST` | `/api/job/<job_id>/clip/<clip_index>/subtitles` | Simpan subtitle edit per clip hasil. |
| `GET` | `/api/download-all/<job_id>` | Download ZIP semua clip. |
| `GET` | `/api/history` | Ambil histori job persisted. |
| `DELETE` | `/api/history` | Hapus histori job. |
| `GET` | `/api/experiments` | Ambil log eksperimen. |
| `GET` | `/api/experiments/export.csv` | Export log eksperimen ke CSV. |
| `POST` | `/api/watermark` | Upload watermark aktif. |
| `DELETE` | `/api/watermark` | Hapus watermark aktif. |
| `GET` | `/api/watermark` | Cek status watermark. |
| `GET` | `/api/watermark/preview` | Preview watermark aktif. |
| `GET` | `/api/trending` | Ambil daftar video trending per region. |
| `POST` | `/api/job/<job_id>/recap` | Generate smart recap dari transcript job. |
| `POST` | `/api/niche-gaps` | Analisis niche gap berbasis AI. |
| `POST` | `/api/viral-patterns` | Analisis pola viral dari trending feed. |

## Lokasi Data Hasil

- Video sementara: `backend/downloads/`.
- Hasil clip per job: `backend/clips/<job_id>/`.
- History job: `backend/jobs_history.json`.
- Log eksperimen: `backend/experiment_runs.jsonl`.
- Konfigurasi branding: `backend/branding.json`.
- Konfigurasi webhook: `backend/webhook_config.json`.

## Troubleshooting

- Error `No GEMINI_API_KEY set in .env`:
	pastikan `.env` ada dan key valid.
- `ffmpeg`/`ffprobe` tidak dikenali:
	tambahkan folder binary ffmpeg ke PATH.
- CUDA tidak terdeteksi:
	cek driver NVIDIA, lalu ulang install PyTorch dengan index CUDA yang benar.
- Gagal ambil YouTube data:
	update `yt-dlp`, cek koneksi, dan coba ulang beberapa menit lagi.
- Upload gagal:
	pastikan format video didukung dan ukuran file <= 2 GB.

## Referensi Teknis Tambahan

Dokumen pendukung ada di:

- `docs/skripsi-technical-reference.md`

## Catatan Keamanan

- Jangan commit `.env` dengan key asli.
- Jangan expose endpoint backend ini langsung ke internet tanpa hardening tambahan.
