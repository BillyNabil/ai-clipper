# 🎬 AI Clipper

Turn long YouTube videos into viral short clips using AI.

![AI Clipper](https://img.shields.io/badge/AI-Clipper-7c3aed?style=for-the-badge)
![Python](https://img.shields.io/badge/Python-3.10+-blue?style=for-the-badge)
![Flask](https://img.shields.io/badge/Flask-3.0-green?style=for-the-badge)

## ✨ Features

- **AI-Powered Analysis** — GPT-4o analyzes the video transcript to find the most engaging, viral-worthy moments
- **Automatic Clipping** — ffmpeg cuts perfectly timed clips with proper encoding
- **Virality Scoring** — Each clip gets a 1-10 score for how shareable it is
- **Batch Download** — Download all clips as a ZIP file
- **Video Preview** — Preview clips directly in the browser before downloading
- **Customizable** — Choose number of clips and target duration

## 🚀 Quick Start

### Prerequisites

- **Python 3.10+**
- **ffmpeg** installed and in your PATH ([download](https://ffmpeg.org/download.html))
- **Google Gemini API key** ([get one free](https://aistudio.google.com/apikey))

### Installation

```bash
# 1. Clone / navigate to the project
cd ai-clipper

# 2. Create a virtual environment
python -m venv venv
venv\Scripts\activate   # Windows
# source venv/bin/activate  # macOS/Linux

# 3. Install dependencies
pip install -r requirements.txt

# 4. Set up your API key
#    Edit the .env file and add your Google Gemini API key:
#    GEMINI_API_KEY=your-actual-gemini-key-here

# 5. Run the app
cd backend
python app.py
```

Then open **http://localhost:5000** in your browser.

### How It Works

1. **Paste** a YouTube URL
2. **AI reads** the video's transcript (captions/subtitles)
3. **Gemini 2.5 Flash identifies** the most engaging moments (humor, insights, drama, key quotes)
4. **yt-dlp downloads** the video
5. **ffmpeg cuts** each identified moment into a clip
6. **Download** your clips!

## 📁 Project Structure

```
ai-clipper/
├── backend/
│   └── app.py            # Flask API server
├── frontend/
│   ├── index.html         # Main page
│   ├── style.css          # Styles
│   └── app.js             # Client-side logic
├── clips/                 # Generated clips (auto-created)
├── downloads/             # Temp video downloads (auto-created)
├── .env                   # Your API key (not committed)
├── .env.example           # Template for .env
├── requirements.txt       # Python dependencies
└── README.md
```

## ⚙️ Configuration

| Env Variable     | Description               | Required |
| ---------------- | ------------------------- | -------- |
| `GEMINI_API_KEY` | Your Google Gemini API key | ✅        |

## 📝 Notes

- The video **must have captions/subtitles** (auto-generated or manual) for AI analysis
- Longer videos will take more time to download and process
- Clips are stored locally in the `clips/` directory
- Temporary downloads are cleaned up automatically

## 🛠 Tech Stack

- **Backend**: Python, Flask, Google Gemini API, yt-dlp, ffmpeg
- **Frontend**: Vanilla HTML/CSS/JS (no build step needed)
- **AI**: Gemini 2.5 Flash for transcript analysis and moment detection

## License

MIT
