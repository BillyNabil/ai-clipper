/*
 * Frontend workflow overview:
 * 1) User submits source via startClipping() (URL or local file).
 * 2) pollJob() watches backend status changes and switches UI sections.
 * 3) User confirms clip candidates in preview, then reviews subtitle preview.
 * 4) startRender() triggers final render and showResults() displays downloadable clips.
 * 5) Optional subtitle editor can re-render individual clips after completion.
 */

// ââ State ââââââââââââââââââââââââââââââââââââââââââ
const API = "";
let currentJobId = null;
let pollTimer = null;
let historyVisible = false;
let hasWatermark = false;
let pollErrorCount = 0;
const MAX_POLL_ERRORS = 5;

// ââ Fetch with timeout ââââââââââââââââââââââââââââ
// Abort slow network calls so UI does not hang forever when backend is unreachable.
function fetchWithTimeout(url, options = {}, timeoutMs = 30000) {
    const controller = new AbortController();
    const id = setTimeout(() => controller.abort(), timeoutMs);
    return fetch(url, { ...options, signal: controller.signal })
        .finally(() => clearTimeout(id));
}

// ââ DOM Helpers âââââââââââââââââââââââââââââââââââ
const $ = (sel) => document.querySelector(sel);
const show = (el) => {
    if (!el) return;
    el.classList.remove("hidden");
    el.style.display = "";
};
const hide = (el) => {
    if (!el) return;
    el.classList.add("hidden");
    el.style.display = "none";
};

// Single place to switch sidebar views and keep nav/header state in sync.
function switchView(sectionId, toggleId, title, subtitle) {
    const sections = document.querySelectorAll(".view-section");
    sections.forEach((section) => {
        hide(section);
        section.style.display = "none";
    });

    const activeSection = document.getElementById(sectionId);
    if (activeSection) {
        activeSection.classList.remove("hidden");
        activeSection.style.display = "block";
    }

    // Keep "How it works" visible only in workspace view.
    const howItWorks = document.getElementById("how-it-works");
    if (howItWorks) {
        if (sectionId === "workspaceView") show(howItWorks);
        else hide(howItWorks);
    }

    document.querySelectorAll(".sidebar .nav-btn").forEach((btn) => btn.classList.remove("active"));
    document.getElementById(toggleId)?.classList.add("active");

    const titleEl = document.querySelector(".page-header h1");
    const subtitleEl = document.querySelector(".page-sub");
    if (titleEl) titleEl.textContent = title || "New Project";
    if (subtitleEl) subtitleEl.textContent = subtitle || "";

    if (sectionId === "historySection") {
        loadHistory();
    }
}

// Ensure inline HTML handlers always resolve to this implementation.
window.switchView = switchView;

// ââ Format helpers ââââââââââââââââââââââââââââââââ
function fmtTime(sec) {
    sec = Math.max(0, Math.round(sec));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${m}:${s.toString().padStart(2, "0")}`;
}

function fmtDuration(sec) {
    sec = Math.round(sec);
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return s > 0 ? `${m}m ${s}s` : `${m}m`;
}

function timeSince(ts) {
    const diff = Math.floor((Date.now() / 1000) - ts);
    if (diff < 60) return "just now";
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
}

// ââ Toast âââââââââââââââââââââââââââââââââââââââââ
let toastEl = null;
function showToast(msg) {
    if (!toastEl) {
        toastEl = document.createElement("div");
        toastEl.className = "copy-toast";
        document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    setTimeout(() => toastEl.classList.remove("show"), 1800);
}

// ââ Notification Sound & Browser Notification âââââ
function playNotifSound() {
    try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const notes = [
            { freq: 523.25, start: 0,    dur: 0.15 },  // C5
            { freq: 659.25, start: 0.15, dur: 0.15 },  // E5
            { freq: 783.99, start: 0.30, dur: 0.25 },  // G5
            { freq: 1046.5, start: 0.50, dur: 0.35 },  // C6 (high)
        ];
        notes.forEach(n => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = "sine";
            osc.frequency.value = n.freq;
            gain.gain.setValueAtTime(0.18, ctx.currentTime + n.start);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + n.start + n.dur);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(ctx.currentTime + n.start);
            osc.stop(ctx.currentTime + n.start + n.dur + 0.05);
        });
        setTimeout(() => ctx.close(), 2000);
    } catch (e) {
        console.warn("Sound notification failed:", e);
    }
}

function sendBrowserNotification(title, body) {
    if (!("Notification" in window)) return;
    if (Notification.permission === "granted") {
        const n = new Notification(title, {
            body,
            icon: "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>ðŸŽ¬</text></svg>",
            tag: "clipper-job-done",
        });
        n.onclick = () => { window.focus(); n.close(); };
    } else if (Notification.permission !== "denied") {
        Notification.requestPermission();
    }
}

function notifyJobComplete(videoTitle, clipCount) {
    playNotifSound();
    sendBrowserNotification(
        "âœ Clips Ready!",
        `${videoTitle} â ${clipCount} clip${clipCount !== 1 ? "s" : ""} created`
    );
}

// Request notification permission on first user interaction
document.addEventListener("click", function _reqNotif() {
    if ("Notification" in window && Notification.permission === "default") {
        Notification.requestPermission();
    }
    document.removeEventListener("click", _reqNotif);
}, { once: true });

function copyText(text, label = "Copied!", btnEl = null) {
    navigator.clipboard.writeText(text).then(() => {
        showToast(label);
        if (btnEl) {
            const originalHTML = btnEl.innerHTML;
            btnEl.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"/></svg> Copied`;
            btnEl.style.color = "var(--success)";
            btnEl.style.borderColor = "var(--success)";
            setTimeout(() => {
                btnEl.innerHTML = originalHTML;
                btnEl.style.color = "";
                btnEl.style.borderColor = "";
            }, 2000);
        }
    });
}

function _fmtFileSize(bytes) {
    const n = Number(bytes || 0);
    if (n <= 0) return "";
    if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${Math.round(n / 1024)} KB`;
}

function onLocalVideoSelected(input) {
    const file = input?.files?.[0];
    const btn = $("#videoFileBtn");
    const clearBtn = $("#clearVideoFileBtn");
    const hint = $("#sourceModeHint");

    if (!btn) return;

    if (!file) {
        btn.textContent = "Upload video";
        btn.classList.remove("has-file");
        if (clearBtn) hide(clearBtn);
        if (hint) hint.textContent = "Input source: YouTube URL or local video upload";
        return;
    }

    const shortName = file.name.length > 24 ? `${file.name.slice(0, 21)}...` : file.name;
    btn.textContent = shortName;
    btn.classList.add("has-file");
    if (clearBtn) show(clearBtn);
    if (hint) hint.textContent = `Local file selected: ${shortName} (${_fmtFileSize(file.size)})`;
}

function clearLocalVideo() {
    const input = $("#videoFile");
    if (!input) return;
    input.value = "";
    onLocalVideoSelected(input);
}

// ââ Phase 1: Start clipping ââââââââââââââââââââââ
/**
 * Create a new clipping job.
 * Chooses the proper API endpoint based on source type (YouTube vs local upload)
 * and then starts polling until backend reaches a terminal/interaction state.
 */
async function startClipping() {
    const url = $("#videoUrl").value.trim();
    const localFile = $("#videoFile")?.files?.[0] || null;

    if (!url && !localFile) {
        $("#videoUrl").focus();
        showToast("Paste a YouTube URL or upload a local video file");
        return;
    }

    // URL validation only applies when local file is not selected.
    if (!localFile && !/(?:youtube\.com|youtu\.be)/.test(url) && !/^[a-zA-Z0-9_-]{11}$/.test(url)) {
        showToast("Please paste a valid YouTube URL");
        $("#videoUrl").focus();
        return;
    }

    const numClips = parseInt($("#numClips").value);
    const clipDuration = $("#clipDuration").value;

    // Close settings panel to save space
    const settingsWrap = document.querySelector(".settings-wrap");
    if (settingsWrap && settingsWrap.open) {
        settingsWrap.open = false;
    }

    resetUI();
    show($("#progressSection"));
    
    // Smooth scroll to progress section
    setTimeout(() => {
        const progressEl = $("#progressSection");
        if (progressEl) {
            const y = progressEl.getBoundingClientRect().top + window.scrollY - 100;
            window.scrollTo({ top: y, behavior: "smooth" });
        }
    }, 50);

    updateStage("analyzing");
    $("#clipBtn").disabled = true;
    $("#clipBtn").classList.add("loading");
    startAnalyzingPhrases();

    try {
        const customPrompt = $("#customPrompt").value.trim();
        const sourceLang = $("#sourceLang")?.value || "auto";
        const speechModel = $("#speechModel")?.value || "whisperx";

        let res;
        if (localFile) {
            const formData = new FormData();
            formData.append("file", localFile);
            formData.append("num_clips", String(numClips));
            formData.append("clip_duration", clipDuration);
            formData.append("custom_prompt", customPrompt);
            formData.append("source_lang", sourceLang);
            formData.append("speech_model", speechModel);

            res = await fetchWithTimeout(`${API}/api/clip/upload`, {
                method: "POST",
                body: formData,
            }, 1800000);
        } else {
            res = await fetchWithTimeout(`${API}/api/clip`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    url,
                    num_clips: numClips,
                    clip_duration: clipDuration,
                    custom_prompt: customPrompt,
                    source_lang: sourceLang,
                    speech_model: speechModel,
                }),
            }, 60000);
        }

        const data = await res.json();
        if (data.error) throw new Error(data.error);

        currentJobId = data.job_id;
        localStorage.setItem("clipper_currentJobId", currentJobId);
        startPolling();
    } catch (err) {
        stopAnalyzingPhrases();
        showError(err.message);
    }
}

// ââ Polling âââââââââââââââââââââââââââââââââââââââ
// Poll backend job status on a fixed interval and keep only one active timer.
function startPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollErrorCount = 0;
    pollTimer = setInterval(pollJob, 1200);
    pollJob();
}

// Central state machine: maps backend status to the correct UI section and actions.
async function pollJob() {
    if (!currentJobId) return;

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${currentJobId}`);
        const job = await res.json();

        // Reset error count on successful poll
        pollErrorCount = 0;

        if (job.error && job.status === "error") {
            clearInterval(pollTimer);
            stopAnalyzingPhrases();
            showError(job.error);
            return;
        }

        // Update progress UI
        updateProgress(job);

        // Handle status transitions
        switch (job.status) {
            case "queued":
            case "analyzing":
                show($("#progressSection"));
                updateStage("analyzing");
                break;

            case "preview":
                clearInterval(pollTimer);
                hide($("#progressSection"));
                showPreview(job);
                break;

            case "downloading":
                show($("#progressSection"));
                updateStage("downloading");
                break;

            case "subtitle_preview":
                clearInterval(pollTimer);
                hide($("#progressSection"));
                showSubtitlePreview(job);
                break;

            case "clipping":
                show($("#progressSection"));
                updateStage("clipping");
                break;

            case "complete":
                clearInterval(pollTimer);
                hide($("#progressSection"));
                updateStage("complete");
                showResults(job);
                loadHistory();
                // Sound + browser notification for AFK users
                notifyJobComplete(
                    job.video_info?.title || "Video",
                    job.clips?.length || 0
                );
                break;
        }
    } catch (err) {
        pollErrorCount++;
        console.error(`Polling error (${pollErrorCount}/${MAX_POLL_ERRORS}):`, err);
        if (pollErrorCount >= MAX_POLL_ERRORS) {
            clearInterval(pollTimer);
            stopAnalyzingPhrases();
            showError("Lost connection to server. Please check your connection and try again.");
        }
    }
}

// ââ Progress ââââââââââââââââââââââââââââââââââââââ
const analyzingPhrases = [
    "Analyzing your video...",
    "Finding the best moments...",
    "Extracting audio...",
    "Transcribing speech...",
    "Identifying viral hooks...",
    "Almost there..."
];
let analyzingPhraseIndex = 0;
let analyzingPhraseTimer = null;

function startAnalyzingPhrases() {
    if (analyzingPhraseTimer) clearInterval(analyzingPhraseTimer);
    analyzingPhraseIndex = 0;
    $("#progressTitle").textContent = analyzingPhrases[0];
    analyzingPhraseTimer = setInterval(() => {
        analyzingPhraseIndex = (analyzingPhraseIndex + 1) % analyzingPhrases.length;
        $("#progressTitle").textContent = analyzingPhrases[analyzingPhraseIndex];
    }, 4000);
}

function stopAnalyzingPhrases() {
    if (analyzingPhraseTimer) clearInterval(analyzingPhraseTimer);
}

function updateProgress(job) {
    const step = job.step || "";
    const prog = job.progress || {};
    const dlProg = job.download_progress || {};
    const clipProg = job.clip_progress || {};

    $("#progressStep").textContent = step;

    if (job.status === "analyzing") {
        // Indeterminate animation for analysis
        const bar = $("#progressBar");
        bar.style.width = "100%";
        bar.style.opacity = "0.3";
        bar.style.animation = "pulse 1.5s ease-in-out infinite";
    } else if (job.status === "downloading" && dlProg.percent !== undefined) {
        // ââ Download progress from yt-dlp ââ
        stopAnalyzingPhrases();
        const bar = $("#progressBar");
        bar.style.animation = "none";
        bar.style.opacity = "1";
        const pct = Math.max(dlProg.percent, 2);
        bar.style.width = `${pct}%`;

        // Build detailed progress text
        let titleText = `Downloading videoâ¦ ${Math.round(dlProg.percent)}%`;
        let detailParts = [];
        if (dlProg.speed) detailParts.push(dlProg.speed);
        if (dlProg.size) detailParts.push(dlProg.size);
        if (dlProg.eta) detailParts.push(`ETA ${dlProg.eta}`);
        
        $("#progressTitle").textContent = titleText;
        if (detailParts.length > 0) {
            $("#progressStep").textContent = detailParts.join("  â¢  ");
        }
    } else if (job.status === "clipping" && clipProg.clip) {
        // ââ Clipping progress ââ
        stopAnalyzingPhrases();
        const bar = $("#progressBar");
        bar.style.animation = "none";
        bar.style.opacity = "1";
        const pct = Math.max(prog.percent || 0, 5);
        bar.style.width = `${pct}%`;

        const clipTitle = clipProg.title || `Clip ${clipProg.clip}`;
        const clipDur = clipProg.duration ? ` (${fmtDuration(clipProg.duration)})` : "";
        $("#progressTitle").textContent = `Rendering clip ${clipProg.clip}/${clipProg.total}`;
        $("#progressStep").textContent = `${clipTitle}${clipDur}`;
    } else if (prog.total > 0) {
        stopAnalyzingPhrases();
        const bar = $("#progressBar");
        bar.style.animation = "none";
        bar.style.opacity = "1";
        bar.style.width = `${Math.max(prog.percent, 5)}%`;
        $("#progressTitle").textContent = `Processing clip ${prog.current}/${prog.total}`;
    }
}

const STAGE_ORDER = ["analyzing", "preview", "downloading", "subtitle_preview", "clipping", "complete"];

function updateStage(current) {
    const idx = STAGE_ORDER.indexOf(current);
    STAGE_ORDER.forEach((s, i) => {
        const el = $(`#stage-${s}`);
        if (!el) return;
        el.classList.remove("active", "done");
        if (i < idx) el.classList.add("done");
        else if (i === idx) el.classList.add("active");
    });
}

// ââ Preview (Phase 1 â Phase 2) ââââââââââââââââââ
// Render clip suggestions so user can choose which moments should be processed.
function showPreview(job) {
    const section = $("#previewSection");
    const grid = $("#previewGrid");

    // Clear loading state on clip button
    $("#clipBtn").disabled = false;
    $("#clipBtn").classList.remove("loading");

    if (job.video_info) {
        $("#previewVideoTitle").textContent = job.video_info.title || "";
    }

    grid.innerHTML = "";
    const clips = job.clip_suggestions || [];

    clips.forEach((clip) => {
        const item = document.createElement("div");
        item.className = "preview-item selected";
        item.dataset.clipId = clip.clip_id;

        const scorePercent = clip.viral_score ? `${clip.viral_score}` : (clip.score ? `${clip.score}` : "");
        const duration = fmtDuration(clip.end - clip.start);
        const sentiment = clip.sentiment || "";

        item.innerHTML = `
            <div class="preview-check">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>
            </div>
            <div class="preview-info">
                <h4>${escHtml(clip.title || `Clip ${clip.clip_id}`)}</h4>
                <p>${escHtml(clip.description || "")}</p>
                <div class="preview-meta">
                    <span class="preview-tag time">${fmtTime(clip.start)} â ${fmtTime(clip.end)} (${duration})</span>
                    ${scorePercent ? `<span class="preview-tag score">ðŸ¥ ${scorePercent}/100</span>` : ""}
                    ${sentiment ? `<span class="preview-tag">${escHtml(sentiment)}</span>` : ""}
                </div>
            </div>
        `;

        item.addEventListener("click", () => {
            item.classList.toggle("selected");
            updateConfirmBtn();
        });

        grid.appendChild(item);
    });

    updateConfirmBtn();
    show(section);
    section.scrollIntoView({ behavior: "smooth", block: "start" });
}

function updateConfirmBtn() {
    const selected = document.querySelectorAll(".preview-item.selected");
    const btn = $("#confirmBtn");
    btn.textContent = `Process ${selected.length} Clip${selected.length !== 1 ? "s" : ""}`;
    btn.disabled = selected.length === 0;
}

function selectAllPreviews(selectAll) {
    document.querySelectorAll(".preview-item").forEach((item) => {
        if (selectAll) item.classList.add("selected");
        else item.classList.remove("selected");
    });
    updateConfirmBtn();
}

// ââ Phase 2: Confirm & Process âââââââââââââââââââ
async function confirmClips() {
    const items = document.querySelectorAll(".preview-item.selected");
    const selectedIds = Array.from(items).map((el) => parseInt(el.dataset.clipId));
    const subStyle = $("#subStyle").value;
    const aspectRatio = $("#aspectRatio").value;
    const subLanguage = $("#subLanguage").value;
    const sourceLang = $("#sourceLang")?.value || "auto";
    const speechModel = $("#speechModel")?.value || "whisperx";
    const cropStyle = $("#cropStyle")?.value || "blur";
    const speakerDetect = $("#speakerDetect")?.value === "on";
    const speakerColors = speakerDetect ? getSpeakerColorsFromSettings() : {};
    const subColorEl = $("#subColor");
    const subColor = subColorEl && subColorEl.value !== "#ffffff" ? subColorEl.value : "";
    const credits = $("#creditsToggle")?.value !== "off";

    if (selectedIds.length === 0) {
        showToast("Select at least one clip!");
        return;
    }

    hide($("#previewSection"));
    show($("#progressSection"));
    updateStage("downloading");
    $("#progressBar").style.animation = "none";
    $("#progressBar").style.opacity = "1";
    $("#progressBar").style.width = "5%";

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${currentJobId}/confirm`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                selected_ids: selectedIds,
                sub_style: subStyle,
                aspect_ratio: aspectRatio,
                sub_language: subLanguage,
                source_lang: sourceLang,
                speech_model: speechModel,
                watermark: hasWatermark,
                crop_style: cropStyle,
                speaker_detect: speakerDetect,
                speaker_colors: speakerColors,
                sub_color: subColor,
                credits: credits,
            }),
        });

        const data = await res.json();
        if (data.error) throw new Error(data.error);

        startPolling();
    } catch (err) {
        showError(err.message);
    }
}

// ââ Subtitle Preview (before rendering) ââââââââââââââââââââââââââââââââââââââ

let _prevClips = [];
let _prevActiveClip = 0;
let _prevSpeakers = [];
let _prevSpeakerColors = {};
let _prevVideoReady = false;
let _prevPlayheadRAF = null;
let _prevDraggingBlock = null; // for future drag-resize

/**
 * Load editable subtitle chunks before final render.
 * This phase lets users verify timing/text/speaker colors against the source video.
 */
async function showSubtitlePreview(job) {
    show($("#subtitlePreviewSection"));

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${currentJobId}/subtitle_preview`);
        const data = await res.json();
        if (data.error) { showError(data.error); return; }

        _prevClips = data.clips || [];
        _prevSpeakers = data.speakers || [];
        _prevSpeakerColors = data.speaker_colors || {};

        // Style controls
        if (data.sub_style) $("#prevSubStyle").value = data.sub_style;
        if (data.sub_color) { $("#prevFontColor").value = data.sub_color; $("#prevFontColorHex").textContent = data.sub_color; }
        if (data.stroke_color) { $("#prevStrokeColor").value = data.stroke_color; $("#prevStrokeColorHex").textContent = data.stroke_color; }

        // Live colour & style â overlay
        $("#prevFontColor").oninput   = function() { $("#prevFontColorHex").textContent = this.value; _updatePrevOverlay(); };
        $("#prevStrokeColor").oninput = function() { $("#prevStrokeColorHex").textContent = this.value; _updatePrevOverlay(); };
        $("#prevSubStyle").onchange   = function() { _updatePrevOverlay(); };

        // Speaker panel
        if (_prevSpeakers.length > 1 || data.speaker_detect) renderPrevSpeakerPanel();

        _setupPrevVideo();
        renderPrevClipTabs();

        _prevActiveClip = 0;
        renderPrevSubtitles();
        _syncPrevVideoToClip();

        $("#prevStatus").textContent = `${_prevClips.length} clip(s) ready for review`;
    } catch (err) {
        showError("Failed to load subtitle preview: " + err.message);
    }
}

/* ââ Video ââ */
function _setupPrevVideo() {
    const video = $("#prevVideo");
    if (!video) return;
    video.src = `${API}/api/job/${currentJobId}/source_video`;
    _prevVideoReady = false;

    video.onloadedmetadata = () => { _prevVideoReady = true; _syncPrevVideoToClip(); };
    video.ontimeupdate = () => { _clampPrevVideo(); _updatePrevUI(); };
    video.onplay  = () => { _startPrevPlayheadLoop(); _updatePlayBtnIcon(true); };
    video.onpause = () => { _stopPrevPlayheadLoop();  _updatePlayBtnIcon(false); };
    video.onended = () => { _stopPrevPlayheadLoop();  _updatePlayBtnIcon(false); };
}

function _syncPrevVideoToClip() {
    const video = $("#prevVideo");
    if (!video || !_prevVideoReady || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    video.currentTime = clip.start;
    video.pause();
    _updatePlayBtnIcon(false);
    const range = $("#prevVideoClipRange");
    if (range) range.textContent = `Source ${_fmtPrevT(clip.start)} â ${_fmtPrevT(clip.end)}`;
    // Time labels
    const lStart = $("#prevTLabelStart"), lEnd = $("#prevTLabelEnd");
    if (lStart) lStart.textContent = "0:00.0";
    if (lEnd) lEnd.textContent = _fmtPrevTms(clip.duration || (clip.end - clip.start));
    _updatePrevUI();
}

/* Clamp video playback to clip boundaries */
function _clampPrevVideo() {
    const video = $("#prevVideo");
    if (!video || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    if (video.currentTime < clip.start) video.currentTime = clip.start;
    if (video.currentTime >= clip.end - 0.05) {
        video.pause();
        video.currentTime = clip.end - 0.05;
        _updatePlayBtnIcon(false);
    }
}

/* Play / Pause toggle */
function _togglePrevPlay() {
    const video = $("#prevVideo");
    if (!video || !_prevVideoReady) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    if (video.paused) {
        // If at end, reset to start
        if (video.currentTime >= clip.end - 0.1) video.currentTime = clip.start;
        video.play().catch(() => {});
    } else {
        video.pause();
    }
}

function _updatePlayBtnIcon(playing) {
    const btn = $("#prevPlayBtn");
    if (btn) btn.textContent = playing ? "â¸" : "â¶";
}

/* ââ Master UI update (called on every timeupdate) ââ */
function _updatePrevUI() {
    _updatePrevTimeDisplay();
    _updatePrevPlayhead();
    _highlightPrevActiveChunk();
    _updatePrevOverlay();
}

/* Time display â relative to clip start */
function _updatePrevTimeDisplay() {
    const video = $("#prevVideo");
    if (!video || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    const rel = Math.max(0, video.currentTime - clip.start);
    const dur = clip.duration || (clip.end - clip.start);
    const elCur = $("#prevVideoTime"), elDur = $("#prevClipDuration");
    if (elCur) elCur.textContent = _fmtPrevTms(rel);
    if (elDur) elDur.textContent = _fmtPrevTms(dur);
}

/* Playhead position on timeline */
function _updatePrevPlayhead() {
    const video = $("#prevVideo");
    const ph = $("#prevPlayhead");
    if (!video || !ph || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    const dur = clip.duration || (clip.end - clip.start);
    if (dur <= 0) return;
    const rel = Math.max(0, video.currentTime - clip.start);
    const pct = Math.min(100, (rel / dur) * 100);
    ph.style.left = pct + "%";
}

/* Smooth playhead animation via RAF */
function _startPrevPlayheadLoop() {
    _stopPrevPlayheadLoop();
    function tick() {
        _updatePrevPlayhead();
        _prevPlayheadRAF = requestAnimationFrame(tick);
    }
    _prevPlayheadRAF = requestAnimationFrame(tick);
}
function _stopPrevPlayheadLoop() {
    if (_prevPlayheadRAF) { cancelAnimationFrame(_prevPlayheadRAF); _prevPlayheadRAF = null; }
}

/* Highlight active subtitle row & auto-scroll */
function _highlightPrevActiveChunk() {
    const video = $("#prevVideo");
    if (!video || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    const rel = video.currentTime - clip.start;
    const rows = document.querySelectorAll("#prevSubList .sub-editor-row:not(.sub-editor-row-header)");
    rows.forEach((row, i) => {
        const c = clip.chunks[i];
        if (c && rel >= c.start && rel <= c.end) {
            if (!row.classList.contains("sub-row-active")) {
                row.classList.add("sub-row-active");
                row.scrollIntoView({ block: "nearest", behavior: "smooth" });
            }
        } else {
            row.classList.remove("sub-row-active");
        }
    });
}

/* Live subtitle overlay ON the video */
function _updatePrevOverlay() {
    const video = $("#prevVideo");
    const el = $("#prevSubOverlay");
    if (!video || !el || !_prevClips.length) { if (el) el.innerHTML = ""; return; }
    const clip = _prevClips[_prevActiveClip];
    if (!clip) { el.innerHTML = ""; return; }
    const rel = video.currentTime - clip.start;
    let activeText = "";
    for (const c of clip.chunks) {
        if (rel >= c.start && rel <= c.end) { activeText = c.text; break; }
    }
    if (!activeText) { el.innerHTML = ""; return; }
    const fc = $("#prevFontColor")?.value || "#ffffff";
    const sc = $("#prevStrokeColor")?.value || "#000000";
    const st = $("#prevSubStyle")?.value || "bold";
    let css = `color:${fc};-webkit-text-stroke:1.5px ${sc};text-stroke:1.5px ${sc};`;
    if (st === "neon") css += `text-shadow:0 0 8px ${fc},0 0 20px ${fc};`;
    if (st === "minimal") css = `color:${fc};text-shadow:1px 1px 3px rgba(0,0,0,.8);font-weight:500;`;
    if (st === "karaoke") css += `text-shadow:0 0 6px ${fc};letter-spacing:.05em;`;
    el.innerHTML = `<span style="${css}">${escHtml(activeText)}</span>`;
}

/* Seek to a specific chunk */
function _seekPrevToChunk(chunkIdx) {
    const video = $("#prevVideo");
    if (!video || !_prevVideoReady || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip || !clip.chunks[chunkIdx]) return;
    video.currentTime = clip.start + clip.chunks[chunkIdx].start;
    video.play().catch(() => {});
}

/* ââ Timeline ââ */
function _renderPrevTimeline() {
    const container = $("#prevTimelineBlocks");
    const ticksEl = $("#prevTimelineTicks");
    if (!container || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    const dur = clip.duration || (clip.end - clip.start);
    if (dur <= 0) { container.innerHTML = ""; return; }

    // Render subtitle blocks
    container.innerHTML = clip.chunks.map((c, i) => {
        const left = (c.start / dur) * 100;
        const width = ((c.end - c.start) / dur) * 100;
        const spkColor = _prevSpeakerColors[c.speaker] || "var(--accent)";
        const label = c.text || "";
        const shortT = `${_fmtPrevTms(c.start)} â ${_fmtPrevTms(c.end)}`;
        return `<div class="sprev-tl-block" data-idx="${i}"
            style="left:${left}%;width:${Math.max(width, 0.5)}%;background:${spkColor}30;border-color:${spkColor}"
            onclick="event.stopPropagation();_seekPrevToChunk(${i})"
            title="#${i+1} ${shortT}\n${label}">
            <span class="sprev-tl-block-text">${escHtml(label)}</span>
        </div>`;
    }).join("");

    // Render time ticks (every ~5 seconds, or based on duration)
    if (ticksEl) {
        let interval = 1;
        if (dur > 10) interval = 2;
        if (dur > 30) interval = 5;
        if (dur > 60) interval = 10;
        if (dur > 120) interval = 15;
        if (dur > 300) interval = 30;
        let tickHtml = "";
        for (let t = interval; t < dur; t += interval) {
            const pct = (t / dur) * 100;
            tickHtml += `<div class="sprev-tl-tick" style="left:${pct}%">
                <span class="sprev-tl-tick-label">${_fmtPrevT(t)}</span>
            </div>`;
        }
        ticksEl.innerHTML = tickHtml;
    }

    // Timeline labels
    const lStart = $("#prevTLabelStart"), lEnd = $("#prevTLabelEnd");
    if (lStart) lStart.textContent = "0:00.0";
    if (lEnd) lEnd.textContent = _fmtPrevTms(dur);

    // Attach timeline click handler
    const tl = $("#prevTimeline");
    if (tl && !tl._prevClickAttached) {
        tl.addEventListener("click", _onPrevTimelineClick);
        tl._prevClickAttached = true;
    }
}

function _onPrevTimelineClick(e) {
    const tl = $("#prevTimeline");
    const video = $("#prevVideo");
    if (!tl || !video || !_prevVideoReady || !_prevClips.length) return;
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    const rect = tl.getBoundingClientRect();
    const pct = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const dur = clip.duration || (clip.end - clip.start);
    video.currentTime = clip.start + pct * dur;
    _updatePrevUI();
}

/* ââ Time formatting helpers ââ */
function _fmtPrevT(s) {
    if (!s || isNaN(s)) return "0:00";
    const m = Math.floor(s / 60);
    const sec = Math.floor(s % 60);
    return `${m}:${sec.toString().padStart(2, "0")}`;
}
function _fmtPrevTms(s) {
    if (!s || isNaN(s)) return "0:00.0";
    const m = Math.floor(s / 60);
    const sec = Math.floor(s % 60);
    const ds = Math.floor((s % 1) * 10);
    return `${m}:${sec.toString().padStart(2, "0")}.${ds}`;
}

/* ââ Clip Tabs ââ */
function renderPrevClipTabs() {
    const tabs = $("#prevClipTabs");
    if (!tabs) return;
    tabs.innerHTML = _prevClips.map((clip, i) =>
        `<div class="sub-preview-tab${i === _prevActiveClip ? ' active' : ''}" onclick="selectPrevClip(${i})">
            ${escHtml(clip.title || `Clip ${i + 1}`)}
            <span class="dim" style="margin-left:.3rem">(${clip.chunks.length})</span>
        </div>`
    ).join("");
}

function selectPrevClip(idx) {
    _prevActiveClip = idx;
    renderPrevClipTabs();
    renderPrevSubtitles();
    _syncPrevVideoToClip();
}

/* ââ Subtitle editor list ââ */
function renderPrevSubtitles() {
    const list = $("#prevSubList");
    if (!_prevClips.length) { list.innerHTML = `<p class="dim" style="padding:1rem">No clips to preview.</p>`; return; }
    const clip = _prevClips[_prevActiveClip];
    if (!clip || !clip.chunks.length) { list.innerHTML = `<p class="dim" style="padding:1rem">No subtitle chunks.</p>`; return; }

    const showSpeaker = _prevSpeakers.length > 1;
    const rowClass = showSpeaker ? " sub-row-with-speaker" : "";

    let html = `<div class="sub-editor-row sub-editor-row-header${rowClass}">
        <span class="sub-col-num">#</span>
        <span class="sub-col-time">Start (s)</span>
        <span class="sub-col-time">End (s)</span>
        ${showSpeaker ? '<span class="sub-col-speaker">Speaker</span>' : ''}
        <span class="sub-col-text">Text</span>
        <span class="sub-col-del"></span>
    </div>`;

    clip.chunks.forEach((chunk, i) => {
        const safeText = escHtml(chunk.text).replace(/"/g, "&quot;");
        const spkColor = _prevSpeakerColors[chunk.speaker] || "#ffffff";
        let speakerCol = "";
        if (showSpeaker) {
            let spkOpts = _prevSpeakers.map(s =>
                `<option value="${escHtml(s).replace(/"/g,'&quot;')}"${s === chunk.speaker ? ' selected':''}>${escHtml(s)}</option>`
            ).join("");
            speakerCol = `<select class="sub-col-speaker sub-input sub-speaker-select" style="border-left:3px solid ${spkColor}" onchange="updatePrevChunk(${i},'speaker',this.value)" onclick="event.stopPropagation()">${spkOpts}</select>`;
        }

        html += `<div class="sub-editor-row sub-row-seek${rowClass}"${showSpeaker ? ` style="border-left:2px solid ${spkColor}"`:''}  onclick="_seekPrevToChunk(${i})">
            <span class="sub-col-num">${i + 1}</span>
            <input type="number" class="sub-col-time sub-input" value="${chunk.start}" step="0.01" min="0" max="${clip.duration}" onchange="_onPrevChunkEdit(${i},'start',this.value)" onclick="event.stopPropagation()" />
            <input type="number" class="sub-col-time sub-input" value="${chunk.end}"   step="0.01" min="0" max="${clip.duration}" onchange="_onPrevChunkEdit(${i},'end',this.value)"   onclick="event.stopPropagation()" />
            ${speakerCol}
            <input type="text" class="sub-col-text sub-input" value="${safeText}" oninput="_onPrevChunkEdit(${i},'text',this.value)" onclick="event.stopPropagation()" />
            <button class="sub-del-btn" onclick="event.stopPropagation();deletePrevChunk(${i})" title="Delete">ðŸ</button>
        </div>`;
    });

    html += `<div style="padding:.6rem;text-align:center">
        <button class="btn ghost sm" onclick="addPrevChunk()">+ Add Line</button>
    </div>`;

    list.innerHTML = html;
    _renderPrevTimeline();
}

function _onPrevChunkEdit(idx, field, value) {
    const clip = _prevClips[_prevActiveClip];
    if (!clip || idx < 0 || idx >= clip.chunks.length) return;
    if (field === "start" || field === "end") {
        clip.chunks[idx][field] = parseFloat(value) || 0;
    } else {
        clip.chunks[idx][field] = value;
    }
    _updatePrevOverlay();
    _renderPrevTimeline();
}

function updatePrevChunk(idx, field, value) {
    const clip = _prevClips[_prevActiveClip];
    if (!clip || idx < 0 || idx >= clip.chunks.length) return;
    if (field === "start" || field === "end") clip.chunks[idx][field] = parseFloat(value) || 0;
    else clip.chunks[idx][field] = value;
    _renderPrevTimeline();
    _updatePrevOverlay();
}

function deletePrevChunk(idx) {
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    clip.chunks.splice(idx, 1);
    renderPrevSubtitles();
}

function addPrevChunk() {
    const clip = _prevClips[_prevActiveClip];
    if (!clip) return;
    const lastEnd = clip.chunks.length > 0 ? clip.chunks[clip.chunks.length - 1].end : 0;
    clip.chunks.push({ start: Math.round((lastEnd + 0.1) * 100) / 100, end: Math.round((lastEnd + 1.5) * 100) / 100, text: "New subtitle", speaker: _prevSpeakers[0] || "Speaker 1" });
    renderPrevSubtitles();
    const list = $("#prevSubList");
    list.scrollTop = list.scrollHeight;
}

function renderPrevSpeakerPanel() {
    const panel = $("#prevSpeakerPanel"), list = $("#prevSpeakerList");
    if (!panel || !list) return;
    panel.style.display = "";
    list.innerHTML = _prevSpeakers.map(spk => {
        const color = _prevSpeakerColors[spk] || "#ffffff";
        const safe = escHtml(spk).replace(/"/g, "&quot;");
        return `<div class="prev-spk-row">
            <input type="color" value="${color}" onchange="_prevSpeakerColors['${safe}']=this.value;renderPrevSpeakerPanel();renderPrevSubtitles()" />
            <span style="color:${color}">${escHtml(spk)}</span>
        </div>`;
    }).join("");
}

// Send finalized subtitle/style payload and transition back to progress polling.
async function startRender() {
    const renderBtn = $("#renderBtn");
    if (renderBtn) renderBtn.disabled = true;

    const clips = _prevClips.map(clip => ({
        clip_index: clip.clip_index,
        chunks: clip.chunks.filter(c => c.text && c.text.trim() && c.end > c.start)
            .sort((a, b) => a.start - b.start),
    }));

    const body = {
        clips,
        sub_style: $("#prevSubStyle").value,
        sub_color: $("#prevFontColor").value !== "#ffffff" ? $("#prevFontColor").value : "",
        stroke_color: $("#prevStrokeColor").value !== "#000000" ? $("#prevStrokeColor").value : "",
        speaker_colors: _prevSpeakerColors,
    };

    hide($("#subtitlePreviewSection"));
    show($("#progressSection"));
    updateStage("clipping");
    $("#progressBar").style.animation = "none";
    $("#progressBar").style.opacity = "1";
    $("#progressBar").style.width = "5%";

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${currentJobId}/render`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
        const data = await res.json();
        if (data.error) throw new Error(data.error);

        startPolling();
    } catch (err) {
        showError(err.message);
        if (renderBtn) renderBtn.disabled = false;
    }
}

// ââ Results âââââââââââââââââââââââââââââââââââââââ
/**
 * Build final clip cards after rendering completes.
 * Each card includes preview/download, trim controls, SEO helpers, and sharing actions.
 */
function showResults(job) {
    const section = $("#resultsSection");
    const grid = $("#clipsGrid");

    if (job.video_info) {
        $("#videoTitle").textContent = job.video_info.title || "";
    }

    grid.innerHTML = "";
    const clips = job.clips || [];

    clips.forEach((clip, idx) => {
        const card = document.createElement("div");
        card.className = "clip-card";
        card.id = `clip-card-${clip.clip_index}`;

        const previewUrl = `${API}/api/clip/${job.id}/${encodeURIComponent(clip.filename)}/preview`;
        const downloadUrl = `${API}/api/clip/${job.id}/${encodeURIComponent(clip.filename)}`;
        const thumbUrl = clip.thumbnail
            ? `${API}/api/clip/${job.id}/${encodeURIComponent(clip.filename)}/thumbnail`
            : null;

        const social = clip.social_title || clip.title;
        const caption = clip.caption || "";
        const socialId = clip.social_title_id || "";
        const captionId = clip.caption_id || "";

        // Viral score badge
        const viralScore = clip.viral_score || clip.score || 0;
        const viralReason = clip.viral_reason || "";
        const sentiment = clip.sentiment || "";
        const hookText = clip.hook_text || "";
        const contextCard = clip.context_card || "";
        const seoDesc = clip.seo_description || "";
        const communityPost = clip.community_post || "";
        const nicheHashtags = (clip.niche_hashtags || []).join(" ");
        const titleVariants = clip.title_variants || [];
        const seoTags = (clip.seo_tags || []).join(", ");
        const seoFile = clip.seo_file || "";
        const engagePred = clip.engagement_prediction || {};
        const bestTime = clip.best_posting_time || {};

        let viralClass = "viral-low";
        if (viralScore >= 80) viralClass = "viral-fire";
        else if (viralScore >= 60) viralClass = "viral-high";
        else if (viralScore >= 40) viralClass = "viral-mid";

        // Determine video aspect class from job settings
        const ar = job.aspect_ratio || "9:16";
        let videoAspect = "9/16";
        let thumbClass = "";
        if (ar === "3:4") { videoAspect = "3/4"; thumbClass = ""; }
        else if (ar === "16:9") { videoAspect = "16/9"; thumbClass = "landscape"; }
        else if (ar === "1:1") { videoAspect = "1/1"; thumbClass = "square"; }

        // Build thumbnail section with A/B variants
        const variants = clip.thumbnail_variants || [];
        let thumbHtml = "";
        if (thumbUrl || variants.length > 0) {
            let allThumbs = [];
            // Default thumbnail
            if (thumbUrl) {
                allThumbs.push(`<img class="thumb-variant selected ${thumbClass}" src="${thumbUrl}" alt="default" title="Default thumbnail â Click to select" onclick="selectThumbnail('${job.id}', ${clip.clip_index}, '${clip.thumbnail}', this)" data-filename="${clip.thumbnail}" />`);
            }
            // Variant thumbnails
            variants.forEach(v => {
                const vUrl = `${API}/api/clip/${job.id}/thumb/${encodeURIComponent(v.filename)}`;
                allThumbs.push(`<img class="thumb-variant ${thumbClass}" src="${vUrl}" alt="t=${v.timestamp}s" title="At ${v.timestamp}s â Click to select" onclick="selectThumbnail('${job.id}', ${clip.clip_index}, '${v.filename}', this)" data-filename="${v.filename}" />`);
            });
            thumbHtml = `<div class="clip-thumbnail-section">
                <div class="thumb-section-label">Thumbnails <span class="text-dim">(click to select, click selected to download)</span></div>
                <div class="clip-thumbnail-row">${allThumbs.join("")}</div>
            </div>`;
        }

        card.innerHTML = `
            <video class="clip-video" style="aspect-ratio:${videoAspect}" controls preload="metadata">
                <source src="${previewUrl}" type="video/mp4">
            </video>
            <div class="clip-body">
                <div class="clip-header-row">
                    <h3>${escHtml(clip.title || `Clip ${clip.clip_index}`)}</h3>
                    <span class="viral-badge ${viralClass}" title="${escHtml(viralReason)}">ðŸ¥ ${viralScore}</span>
                    ${sentiment ? `<span class="sentiment-tag">${escHtml(sentiment)}</span>` : ""}
                </div>
                <p class="clip-caption">${escHtml(clip.description || "")}</p>
                ${hookText ? `<div class="hook-preview"><span class="hook-label">Hook:</span> ${escHtml(hookText)}</div>` : ""}
                ${contextCard ? `<div class="context-card-preview"><span class="hook-label">Context:</span> ${escHtml(contextCard)}</div>` : ""}

                ${(engagePred.comments_potential || bestTime.tiktok) ? `<div class="insight-row">
                    ${engagePred.comments_potential ? `<span class="insight-chip" title="${escHtml(engagePred.predicted_hook || '')}">ðŸ¬ ${engagePred.comments_potential}</span>` : ""}
                    ${engagePred.share_potential ? `<span class="insight-chip">ðŸ ${engagePred.share_potential}</span>` : ""}
                    ${engagePred.save_potential ? `<span class="insight-chip">ðŸŒ ${engagePred.save_potential}</span>` : ""}
                    ${bestTime.tiktok ? `<span class="insight-chip time-chip" title="TikTok: ${escHtml(bestTime.tiktok)}${bestTime.youtube ? ', YT: ' + escHtml(bestTime.youtube) : ''}">ðŸ ${escHtml(bestTime.tiktok)}</span>` : ""}
                </div>` : ""}

                ${thumbHtml}

                <!-- Trim Controls -->
                <div class="trim-controls">
                    <span class="trim-label">Trim:</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', -5)" title="-5s start">ââ</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', -1)" title="-1s start">â</button>
                    <span class="trim-time" id="trim-start-${clip.clip_index}">${fmtTime(clip.start)}</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', 1)" title="+1s start">â¸</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', 5)" title="+5s start">â¸â¸</button>
                    <span style="color:var(--text-dimmer);margin:0 .2rem">â</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', -5)" title="-5s end">ââ</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', -1)" title="-1s end">â</button>
                    <span class="trim-time" id="trim-end-${clip.clip_index}">${fmtTime(clip.end)}</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', 1)" title="+1s end">â¸</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', 5)" title="+5s end">â¸â¸</button>
                </div>

                <div class="clip-actions">
                    <a href="${downloadUrl}" class="btn-download-clip" style="text-decoration:none;display:inline-flex;align-items:center;gap:.4rem;padding:.5rem .9rem;border-radius:8px;font-size:.8rem;font-weight:500;">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                        Download
                    </a>
                    <button onclick="openSubtitleEditor('${job.id}', ${clip.clip_index})" title="Edit subtitle text and timing">âœï¸ Edit Subs</button>
                    ${seoFile ? `<a href="${API}/api/clip/${job.id}/${encodeURIComponent(seoFile)}/seo" class="btn ghost sm" download>ðŸ SEO File</a>` : ""}
                    ${social ? `<button onclick="copyText(\`${escJs(social)}\`, 'Title copied!', this)">ðŸ Title (EN)</button>` : ""}
                    ${caption ? `<button onclick="copyText(\`${escJs(caption)}\`, 'Caption copied!', this)">ðŸ Caption (EN)</button>` : ""}
                    ${socialId ? `<button onclick="copyText(\`${escJs(socialId)}\`, 'Judul disalin!', this)">ðŸ Judul (ID)</button>` : ""}
                    ${captionId ? `<button onclick="copyText(\`${escJs(captionId)}\`, 'Caption disalin!', this)">ðŸ Caption (ID)</button>` : ""}
                </div>

                <!-- SEO Copy Buttons -->
                <div class="clip-actions seo-actions">
                    ${seoDesc ? `<button onclick="copyText(\`${escJs(seoDesc)}\`, 'Description copied!', this)">ðŸ Description</button>` : ""}
                    ${seoTags ? `<button onclick="copyText(\`${escJs(seoTags)}\`, 'Tags copied!', this)">ðŸ· Tags</button>` : ""}
                    ${nicheHashtags ? `<button onclick="copyText(\`${escJs(nicheHashtags)}\`, 'Hashtags copied!', this)">ðŸ Hashtags</button>` : ""}
                    ${communityPost ? `<button onclick="copyText(\`${escJs(communityPost)}\`, 'Community post copied!', this)">ðŸ¬ Community Post</button>` : ""}
                    ${titleVariants.length > 0 ? `<button onclick="copyText(\`${escJs(titleVariants.join('\\n'))}\`, 'A/B titles copied!', this)">ðŸ A/B Titles</button>` : ""}
                </div>

                <!-- Share buttons -->
                <div class="share-row">
                    <button class="share-btn tiktok" onclick="shareTo('tiktok', ${clip.clip_index})">
                        <span>â¶</span> TikTok
                    </button>
                    <button class="share-btn youtube" onclick="shareTo('youtube', ${clip.clip_index})">
                        <span>â¶</span> YouTube
                    </button>
                    <button class="share-btn instagram" onclick="shareTo('instagram', ${clip.clip_index})">
                        <span>â¶</span> Instagram
                    </button>
                    <button class="share-btn twitter" onclick="shareTo('twitter', ${clip.clip_index})">
                        <span>â¶</span> X / Twitter
                    </button>
                </div>
            </div>
        `;

        grid.appendChild(card);
    });

    // Store clip data for trimming
    window._currentClips = clips;

    show(section);
    section.scrollIntoView({ behavior: "smooth", block: "start" });
    $("#clipBtn").disabled = false;
    $("#clipBtn").classList.remove("loading");
}

// ââ Trim ââââââââââââââââââââââââââââââââââââââââââ
let _trimPending = {};
// Adjust clip start/end from the result card and request backend to re-cut that clip only.
async function trimClip(clipIndex, which, delta) {
    // Debounce: prevent rapid fire on same clip
    if (_trimPending[clipIndex]) return;
    _trimPending[clipIndex] = true;

    const clip = window._currentClips?.find((c) => c.clip_index === clipIndex);
    if (!clip) return;

    let newStart = clip.start;
    let newEnd = clip.end;

    if (which === "start") newStart = Math.max(0, newStart + delta);
    else newEnd = Math.max(newStart + 1, newEnd + delta);

    // Validate
    if (newEnd <= newStart + 1) {
        showToast("Clip too short!");
        return;
    }

    // Update display immediately
    const startEl = $(`#trim-start-${clipIndex}`);
    const endEl = $(`#trim-end-${clipIndex}`);
    if (startEl) startEl.textContent = fmtTime(newStart);
    if (endEl) endEl.textContent = fmtTime(newEnd);

    // Disable trim buttons during processing
    const card = $(`#clip-card-${clipIndex}`);
    const trimBtns = card?.querySelectorAll(".trim-btn");
    trimBtns?.forEach((b) => (b.disabled = true));

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${currentJobId}/trim`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ clip_index: clipIndex, start: newStart, end: newEnd }),
        }, 120000);

        const data = await res.json();
        if (data.error) {
            showToast(`Trim failed: ${data.error}`);
            // Revert display
            if (startEl) startEl.textContent = fmtTime(clip.start);
            if (endEl) endEl.textContent = fmtTime(clip.end);
            return;
        }

        // Update stored clip data
        clip.start = data.clip.start;
        clip.end = data.clip.end;
        clip.duration = data.clip.duration;
        clip.filename = data.clip.filename;

        // Refresh video
        const video = card?.querySelector("video");
        if (video) {
            const previewUrl = `${API}/api/clip/${currentJobId}/${encodeURIComponent(clip.filename)}/preview?t=${Date.now()}`;
            video.src = previewUrl;
            video.load();
        }

        showToast("Clip trimmed!");
    } catch (err) {
        showToast("Trim error");
        if (startEl) startEl.textContent = fmtTime(clip.start);
        if (endEl) endEl.textContent = fmtTime(clip.end);
    } finally {
        trimBtns?.forEach((b) => (b.disabled = false));
        delete _trimPending[clipIndex];
    }
}

// ââ Share ââââââââââââââââââââââââââââââââââââââââââ
// Prepares bilingual share text, copies it to clipboard, then opens target platform uploader.
function shareTo(platform, clipIndex) {
    const clip = window._currentClips?.find((c) => c.clip_index === clipIndex);
    if (!clip) return;

    const title = clip.social_title || clip.title || "";
    const caption = clip.caption || "";
    const titleId = clip.social_title_id || "";
    const captionId = clip.caption_id || "";
    const text = `${title}\n\n${caption}${titleId ? `\n\n--- Bahasa Indonesia ---\n${titleId}\n\n${captionId}` : ''}`;

    // Copy caption to clipboard first
    navigator.clipboard.writeText(text).catch(() => {});

    // Open platform upload page
    const urls = {
        tiktok: "https://www.tiktok.com/upload",
        youtube: "https://studio.youtube.com/channel/UC/videos/upload",
        instagram: "https://www.instagram.com/",
        twitter: `https://twitter.com/intent/tweet?text=${encodeURIComponent(title)}`,
    };

    const url = urls[platform];
    if (url) {
        showToast(`Caption copied! Opening ${platform}...`);
        window.open(url, "_blank");
    }
}

// ââ Watermark âââââââââââââââââââââââââââââââââââââ
// Upload a logo image used as optional watermark overlay during final rendering.
async function uploadWatermark(input) {
    const file = input.files?.[0];
    if (!file) return;

    const formData = new FormData();
    formData.append("file", file);

    try {
        const res = await fetch(`${API}/api/watermark`, {
            method: "POST",
            body: formData,
        });
        const data = await res.json();
        if (data.error) {
            showToast(data.error);
            return;
        }
        hasWatermark = true;
        $("#watermarkLabel").textContent = file.name.slice(0, 16);
        $(".wm-btn")?.classList.add("has-file");
        show($("#watermarkRemoveBtn"));

        // Show preview
        const previewImg = $("#watermarkImg");
        previewImg.src = `${API}/api/watermark/preview?t=${Date.now()}`;
        show($("#watermarkPreview"));

        showToast("Watermark uploaded!");
    } catch (err) {
        showToast("Upload failed");
    }
}

function resetSubColor() {
    const el = $("#subColor");
    if (el) el.value = "#ffffff";
}

// Remove saved watermark from server and reset related UI state.
async function removeWatermark() {
    try {
        await fetch(`${API}/api/watermark`, { method: "DELETE" });
        hasWatermark = false;
        $("#watermarkLabel").textContent = "Upload Logo";
        $(".wm-btn")?.classList.remove("has-file");
        hide($("#watermarkRemoveBtn"));
        hide($("#watermarkPreview"));
        $("#watermarkFile").value = "";
        showToast("Watermark removed");
    } catch (err) {
        showToast("Remove failed");
    }
}

async function checkWatermark() {
    try {
        const res = await fetch(`${API}/api/watermark`);
        const data = await res.json();
        if (data.has_watermark) {
            hasWatermark = true;
            $("#watermarkLabel").textContent = data.filename?.slice(0, 16) || "Logo";
            $(".wm-btn")?.classList.add("has-file");
            show($("#watermarkRemoveBtn"));
            const previewImg = $("#watermarkImg");
            previewImg.src = `${API}/api/watermark/preview?t=${Date.now()}`;
            show($("#watermarkPreview"));
        }
    } catch (err) { /* ignore */ }
}

// ââ Thumbnail Download & Selection ââââââââââââââââ
function downloadThumb(url) {
    const a = document.createElement("a");
    a.href = url;
    a.download = "thumbnail.jpg";
    a.click();
    showToast("Thumbnail downloaded!");
}

// Persist selected thumbnail variant for a specific clip and update card selection state.
async function selectThumbnail(jobId, clipIndex, thumbFilename, imgEl) {
    // If already selected, download it instead
    if (imgEl.classList.contains("selected")) {
        const url = imgEl.src;
        downloadThumb(url);
        return;
    }

    // Update visual selection
    const row = imgEl.closest(".clip-thumbnail-row");
    row.querySelectorAll(".thumb-variant").forEach(i => i.classList.remove("selected"));
    imgEl.classList.add("selected");

    // Save selection to server
    try {
        await fetch(`${API}/api/job/${jobId}/clip/${clipIndex}/select-thumbnail`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ thumbnail: thumbFilename }),
        });
        showToast("Thumbnail selected!");
    } catch (err) {
        console.error("Thumbnail selection error:", err);
    }
}

// ââ Download All ââââââââââââââââââââââââââââââââââ
function downloadAll() {
    if (!currentJobId) return;
    window.location.href = `${API}/api/download-all/${currentJobId}`;
}

// ââ History âââââââââââââââââââââââââââââââââââââââ
function toggleHistory() {
    historyVisible = !historyVisible;
    const section = $("#historySection");
    const link = $("#historyToggle");

    if (historyVisible) {
        show(section);
        link.classList.add("active");
        loadHistory();
        section.scrollIntoView({ behavior: "smooth" });
    } else {
        hide(section);
        link.classList.remove("active");
    }
}

// Load previously completed jobs so user can reopen rendered outputs without rerunning pipeline.
async function loadHistory() {
    try {
        const res = await fetch(`${API}/api/history`);
        const history = await res.json();

        const list = $("#historyList");
        if (!history || history.length === 0) {
            list.innerHTML = '<p class="text-dim">No history yet.</p>';
            return;
        }

        list.innerHTML = "";
        history.forEach((item) => {
            const el = document.createElement("div");
            el.className = "history-item";
            el.style.cursor = "pointer";

            const title = item.video_title || "Unknown Video";
            const clipCount = item.clip_count || 0;
            const time = item.completed_at ? timeSince(item.completed_at) : "";

            el.innerHTML = `
                <div class="history-item-info">
                    <h4>${escHtml(title)}</h4>
                    <p>${escHtml(item.video_url || "")}</p>
                </div>
                <div class="history-item-meta">
                    <div class="clip-count">${clipCount} clip${clipCount !== 1 ? "s" : ""}</div>
                    <div>${time}</div>
                </div>
            `;

            // Click to restore completed job
            el.addEventListener("click", () => viewJobFromHistory(item.id));

            list.appendChild(el);
        });
    } catch (err) {
        console.error("History load error:", err);
    }
}

async function clearHistory() {
    try {
        await fetch(`${API}/api/history`, { method: "DELETE" });
        loadHistory();
        showToast("History cleared");
    } catch (err) {
        console.error("Clear history error:", err);
    }
}

// Restore one historical job into current UI context and show available outputs.
async function viewJobFromHistory(jobId) {
    try {
        const res = await fetchWithTimeout(`${API}/api/job/${jobId}`, {}, 10000);
        if (!res.ok) {
            showToast("Job no longer available on server");
            return;
        }
        const job = await res.json();
        if (job.error) {
            showToast("Job no longer available");
            return;
        }
        currentJobId = jobId;
        localStorage.setItem("clipper_currentJobId", jobId);

        // Hide other sections
        hide($("#progressSection"));
        hide($("#previewSection"));
        hide($("#errorSection"));

        if (job.status === "complete") {
            showResults(job);
        } else {
            showToast(`Job status: ${job.status}`);
        }
    } catch (err) {
        console.error("View job error:", err);
        showToast("Could not load job");
    }
}

// ââ Error âââââââââââââââââââââââââââââââââââââââââ
function showError(msg) {
    hide($("#progressSection"));
    hide($("#previewSection"));
    $("#errorMessage").textContent = msg;
    show($("#errorSection"));
    $("#clipBtn").disabled = false;
    $("#clipBtn").classList.remove("loading");
}

// ââ Reset âââââââââââââââââââââââââââââââââââââââââ
function resetUI() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = null;
    pollErrorCount = 0;
    currentJobId = null;
    localStorage.removeItem("clipper_currentJobId");

    hide($("#progressSection"));
    hide($("#previewSection"));
    hide($("#errorSection"));
    hide($("#resultsSection"));

    // Reset button state
    $("#clipBtn").disabled = false;
    $("#clipBtn").classList.remove("loading");

    // Reset progress
    $("#progressBar").style.width = "0%";
    $("#progressBar").style.animation = "none";
    $("#progressBar").style.opacity = "1";
    $("#progressStep").textContent = "Initializing...";
    $("#progressTitle").textContent = "Processing your video...";

    STAGE_ORDER.forEach((s) => {
        const el = $(`#stage-${s}`);
        el?.classList.remove("active", "done");
    });
}

// ââ Util ââââââââââââââââââââââââââââââââââââââââââ
function escHtml(str) {
    const div = document.createElement("div");
    div.textContent = str || "";
    return div.innerHTML;
}

function escJs(str) {
    return (str || "").replace(/\\/g, "\\\\").replace(/`/g, "\\`").replace(/\$/g, "\\$");
}

// ââ Keyboard shortcuts âââââââââââââââââââââââââââ
document.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.id === "videoUrl") {
        e.preventDefault();
        startClipping();
    }
    if (e.key === "Escape") {
        resetUI();
        $("#clipBtn").disabled = false;
    }
});

// ââ Init ââââââââââââââââââââââââââââââââââââââââââ
document.addEventListener("DOMContentLoaded", () => {
    const navViews = [
        ["workspaceToggle", "workspaceView", "Workspace", "Use a YouTube link or local video file to generate subbed clips automatically."],
        ["webhookToggle", "webhookSection", "Webhooks", "Configure webhook endpoints for pipeline notifications."],
        ["historyToggle", "historySection", "History", "View past generated clips and operations."],
    ];

    navViews.forEach(([btnId, sectionId, title, subtitle]) => {
        const btn = document.getElementById(btnId);
        if (!btn) return;
        btn.addEventListener("click", (e) => {
            e.preventDefault();
            switchView(sectionId, btnId, title, subtitle);
        });
    });

    // Delegated fallback in case inline handlers/listeners fail in some environments.
    const sidebar = document.querySelector(".sidebar");
    if (sidebar) {
        sidebar.addEventListener("click", (e) => {
            const btn = e.target.closest(".nav-btn");
            if (!btn?.id) return;
            const config = navViews.find(([btnId]) => btnId === btn.id);
            if (!config) return;
            e.preventDefault();
            switchView(config[1], config[0], config[2], config[3]);
        });
    }

    // Check URL params for auto-paste
    const params = new URLSearchParams(window.location.search);
    const url = params.get("url");
    if (url) {
        $("#videoUrl").value = url;
    }
    const localInput = $("#videoFile");
    if (localInput) onLocalVideoSelected(localInput);
    // Check if a watermark is already uploaded
    checkWatermark();
    // Load saved templates
    refreshTemplateList();

    // ââ Restore previous job on refresh ââââââââââââââ
    switchView('workspaceView', 'workspaceToggle', 'Workspace', 'Use a YouTube link or local video file to generate subbed clips automatically.'); restoreLastJob();
});

// Recover in-progress/completed jobs after page refresh using localStorage job id.
async function restoreLastJob() {
    const savedJobId = localStorage.getItem("clipper_currentJobId");
    if (!savedJobId) return;

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${savedJobId}`, {}, 10000);
        if (!res.ok) {
            // Job no longer exists on server, clean up
            localStorage.removeItem("clipper_currentJobId");
            return;
        }
        const job = await res.json();
        if (job.error && job.status === "error") {
            localStorage.removeItem("clipper_currentJobId");
            return;
        }

        currentJobId = savedJobId;

        switch (job.status) {
            case "complete":
                // Restore the completed results
                showResults(job);
                break;
            case "queued":
            case "analyzing":
            case "downloading":
            case "clipping":
                // Job still in progress â resume polling
                show($("#progressSection"));
                updateProgress(job);
                startPolling();
                break;
            case "preview":
                showPreview(job);
                break;
            case "subtitle_preview":
                showSubtitlePreview(job);
                break;
            default:
                // Unknown or terminal error state â clean up
                localStorage.removeItem("clipper_currentJobId");
                break;
        }
    } catch (err) {
        console.warn("Could not restore previous job:", err);
        localStorage.removeItem("clipper_currentJobId");
    }
}

// ââ Settings Templates (localStorage) âââââââââââââ
// Capture current form settings into a serializable object for template save/reuse.
function getSettingsSnapshot() {
    return {
        numClips: $("#numClips").value,
        clipDuration: $("#clipDuration").value,
        subStyle: $("#subStyle").value,
        aspectRatio: $("#aspectRatio").value,
        subLanguage: $("#subLanguage").value,
        sourceLang: $("#sourceLang")?.value || "auto",
        speechModel: $("#speechModel")?.value || "whisperx",
        cropStyle: $("#cropStyle").value,
        speakerDetect: $("#speakerDetect").value,
        speakerColors: getSpeakerColorsFromSettings(),
        subColor: $("#subColor").value,
        credits: $("#creditsToggle").value,
        customPrompt: $("#customPrompt").value,
    };
}

function applySettings(s) {
    if (s.numClips) $("#numClips").value = s.numClips;
    if (s.clipDuration) $("#clipDuration").value = s.clipDuration;
    if (s.subStyle) $("#subStyle").value = s.subStyle;
    if (s.aspectRatio) $("#aspectRatio").value = s.aspectRatio;
    if (s.subLanguage) $("#subLanguage").value = s.subLanguage;
    if (s.sourceLang && $("#sourceLang")) $("#sourceLang").value = s.sourceLang;
    if (s.speechModel && $("#speechModel")) $("#speechModel").value = s.speechModel;
    if (s.cropStyle) $("#cropStyle").value = s.cropStyle;
    if (s.speakerDetect) $("#speakerDetect").value = s.speakerDetect;
    toggleSpeakerColors();
    if (s.speakerColors) {
        const list = document.getElementById("speakerColorList");
        if (list) {
            list.innerHTML = "";
            Object.entries(s.speakerColors).forEach(([label, color], i) => {
                const row = document.createElement("div");
                row.className = "speaker-color-row";
                row.dataset.spk = i;
                row.innerHTML = `<span class="spk-label">${label}</span><input type="color" class="spk-color" value="${color}" onchange="onSpeakerColorChange()" /><button class="spk-remove" onclick="this.parentElement.remove()" title="Remove">âœ</button>`;
                list.appendChild(row);
            });
        }
    }
    if (s.subColor) $("#subColor").value = s.subColor;
    if (s.credits) $("#creditsToggle").value = s.credits;
    if (s.customPrompt !== undefined) $("#customPrompt").value = s.customPrompt;
}

// Save current settings snapshot under a user-defined template name in localStorage.
function saveTemplate() {
    const name = prompt("Template name:");
    if (!name || !name.trim()) return;
    const key = "clipper_templates";
    const templates = JSON.parse(localStorage.getItem(key) || "{}");
    templates[name.trim()] = getSettingsSnapshot();
    localStorage.setItem(key, JSON.stringify(templates));
    refreshTemplateList();
    showToast(`Template "${name}" saved!`);
}

function loadTemplate(name) {
    if (!name) return;
    const templates = JSON.parse(localStorage.getItem("clipper_templates") || "{}");
    const t = templates[name];
    if (t) {
        applySettings(t);
        showToast(`Template "${name}" loaded`);
    }
    // Reset select
    $("#templateSelect").value = "";
}

// Remove selected saved template from localStorage.
function deleteTemplate() {
    const sel = $("#templateSelect");
    const name = sel.value;
    if (!name) { showToast("Select a template first"); return; }
    const templates = JSON.parse(localStorage.getItem("clipper_templates") || "{}");
    delete templates[name];
    localStorage.setItem("clipper_templates", JSON.stringify(templates));
    refreshTemplateList();
    showToast(`Template "${name}" deleted`);
}

// Rebuild template dropdown options from localStorage.
function refreshTemplateList() {
    const sel = $("#templateSelect");
    if (!sel) return;
    const templates = JSON.parse(localStorage.getItem("clipper_templates") || "{}");
    sel.innerHTML = '<option value="">â Load template â</option>';
    Object.keys(templates).forEach(name => {
        const opt = document.createElement("option");
        opt.value = name;
        opt.textContent = name;
        sel.appendChild(opt);
    });
}

// ââ Trending Scanner ââââââââââââââââââââââââââââââ
let trendingVisible = false;

function toggleTrending() {
    trendingVisible = !trendingVisible;
    const section = $("#trendingSection");
    const btn = $("#trendingToggle");
    if (trendingVisible) {
        show(section);
        btn.classList.add("active");
        loadTrending();
        section.scrollIntoView({ behavior: "smooth" });
    } else {
        hide(section);
        btn.classList.remove("active");
    }
}

// Fetch trending seed videos to help users discover source content ideas quickly.
async function loadTrending() {
    const grid = $("#trendingGrid");
    grid.innerHTML = '<p class="dim">Loading trending videos...</p>';
    try {
        const res = await fetch(`${API}/api/trending?region=ID&count=15`);
        const data = await res.json();
        const videos = data.videos || [];
        if (videos.length === 0) {
            grid.innerHTML = '<p class="dim">No trending videos found.</p>';
            return;
        }
        grid.innerHTML = "";
        videos.forEach(v => {
            const el = document.createElement("div");
            el.className = "trending-item";
            const viewsStr = v.views ? `${(v.views / 1000).toFixed(0)}K views` : "";
            el.innerHTML = `
                <div class="trending-info">
                    <h4>${escHtml(v.title || "")}</h4>
                    <p class="dim">${escHtml(v.channel || "")} ${viewsStr ? `Â· ${viewsStr}` : ""}</p>
                </div>
                <button class="btn ghost sm" onclick="useTrendingUrl('${escJs(v.url || "")}')">Clip it</button>
            `;
            grid.appendChild(el);
        });
    } catch (err) {
        grid.innerHTML = `<p class="dim">Error loading trending: ${escHtml(err.message)}</p>`;
    }
}

function useTrendingUrl(url) {
    if (!url) return;
    $("#videoUrl").value = url;
    window.scrollTo({ top: 0, behavior: "smooth" });
    showToast("URL pasted â click Clip it!");
}

// ââ Branding Kit ââââââââââââââââââââââââââââââââââ
let brandingVisible = false;

function toggleBranding() {
    brandingVisible = !brandingVisible;
    const section = $("#brandingSection");
    const btn = $("#brandingToggle");
    if (brandingVisible) {
        show(section);
        btn.classList.add("active");
        loadBranding();
        section.scrollIntoView({ behavior: "smooth" });
    } else {
        hide(section);
        btn.classList.remove("active");
    }
}

async function loadBranding() {
    try {
        const res = await fetch(`${API}/api/branding`);
        const data = await res.json();
        if (data.channel_name !== undefined) {
            $("#brandChannelName").value = data.channel_name || "";
            $("#brandAccentColor").value = data.accent_color || "#8b5cf6";
            $("#brandSubColor").value = data.sub_color || "#ffffff";
            $("#brandSubStyle").value = data.sub_style || "bold";
            $("#brandAspectRatio").value = data.aspect_ratio || "9:16";
            $("#brandCropStyle").value = data.crop_style || "blur";
        }
    } catch (err) {
        console.error("Branding load error:", err);
    }
}

// Persist channel branding defaults used to prefill clip settings.
async function saveBranding() {
    const branding = {
        channel_name: $("#brandChannelName").value.trim(),
        accent_color: $("#brandAccentColor").value,
        sub_color: $("#brandSubColor").value,
        sub_style: $("#brandSubStyle").value,
        aspect_ratio: $("#brandAspectRatio").value,
        crop_style: $("#brandCropStyle").value,
    };
    try {
        await fetch(`${API}/api/branding`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(branding),
        });
        showToast("Branding saved!");
    } catch (err) {
        showToast("Save failed");
    }
}

// Apply saved branding defaults into active workspace controls.
function applyBrandingToSettings() {
    const subColor = $("#brandSubColor")?.value;
    const subStyle = $("#brandSubStyle")?.value;
    const aspectRatio = $("#brandAspectRatio")?.value;
    const cropStyle = $("#brandCropStyle")?.value;

    if (subColor && subColor !== "#ffffff") $("#subColor").value = subColor;
    if (subStyle) $("#subStyle").value = subStyle;
    if (aspectRatio) $("#aspectRatio").value = aspectRatio;
    if (cropStyle) $("#cropStyle").value = cropStyle;

    showToast("Branding applied to settings!");
}

// ââ #105 Webhook Notifications ââââââââââââââââââââ
let webhookVisible = false;

function toggleWebhooks() {
    webhookVisible = !webhookVisible;
    const section = $("#webhookSection");
    const btn = $("#webhookToggle");
    if (webhookVisible) {
        show(section);
        btn.classList.add("active");
        loadWebhooks();
        section.scrollIntoView({ behavior: "smooth" });
    } else {
        hide(section);
        btn.classList.remove("active");
    }
}

// Pull webhook config values from backend and populate settings form fields.
async function loadWebhooks() {
    try {
        const res = await fetch(`${API}/api/webhooks`);
        const data = await res.json();
        $("#webhookEnabled").value = data.enabled ? "on" : "off";
        $("#webhookDiscord").value = data.discord_url || "";
        $("#webhookTgToken").value = data.telegram_bot_token || "";
        $("#webhookTgChat").value = data.telegram_chat_id || "";
        $("#webhookCustom").value = data.custom_url || "";
    } catch (err) {
        console.error("Webhook load error:", err);
    }
}

// Save webhook destinations and enable flags for job notifications.
async function saveWebhooks() {
    const config = {
        enabled: $("#webhookEnabled").value === "on",
        discord_url: $("#webhookDiscord").value.trim(),
        telegram_bot_token: $("#webhookTgToken").value.trim(),
        telegram_chat_id: $("#webhookTgChat").value.trim(),
        custom_url: $("#webhookCustom").value.trim(),
    };
    try {
        await fetch(`${API}/api/webhooks`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(config),
        });
        showToast("Webhooks saved!");
    } catch (err) {
        showToast("Save failed");
    }
}

// Trigger a synthetic webhook event so users can verify endpoint delivery.
async function testWebhook() {
    try {
        showToast("Sending testâ¦");
        const res = await fetch(`${API}/api/webhooks/test`, { method: "POST" });
        const data = await res.json();
        if (data.error) throw new Error(data.error);
        showToast("Test notification sent!");
    } catch (err) {
        showToast("Test failed: " + err.message);
    }
}

// ââ #92 Smart Recap Generator âââââââââââââââââââââ
// Request an AI-generated short recap based on current job transcript and metadata.
async function generateRecap() {
    if (!currentJobId) return showToast("No active job");

    const container = $("#recapContainer");
    container.innerHTML = `<div class="card recap-card"><div class="spinner" style="margin:1rem auto"></div><p class="dim" style="text-align:center">Generating 60s recap scriptâ¦</p></div>`;
    show(container);
    container.scrollIntoView({ behavior: "smooth" });

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${currentJobId}/recap`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
        }, 60000);
        const data = await res.json();
        if (data.error) throw new Error(data.error);

        const r = data.recap;
        const keyMoments = (r.key_moments || []).map(km => `<li><strong>[${Math.round(km.timestamp)}s]</strong> ${escHtml(km.label)}</li>`).join("");
        const bullets = (r.summary_bullets || []).map(b => `<li>${escHtml(b)}</li>`).join("");

        container.innerHTML = `
            <div class="card recap-card">
                <div class="card-head">
                    <h3>ðŸ Smart Recap</h3>
                    <div class="head-actions">
                        <button class="btn ghost sm" onclick="copyText(\`${escJs(r.recap_script || '')}\`, 'Script copied!', this)">ðŸ Copy Script</button>
                        <button class="btn ghost sm" onclick="hide($('#recapContainer'))">âœ</button>
                    </div>
                </div>
                <div class="recap-meta">
                    <span class="insight-chip">ðŸ ${r.word_count || '?'} words</span>
                    <span class="insight-chip">â± ~${r.estimated_duration_seconds || '?'}s</span>
                    <span class="insight-chip">ðŸŒ ${r.language || '?'}</span>
                </div>
                <div class="recap-hook"><strong>Hook:</strong> ${escHtml(r.hook_line || '')}</div>
                <div class="recap-script">${escHtml(r.recap_script || '')}</div>
                ${keyMoments ? `<div class="recap-moments"><strong>Key Moments:</strong><ul>${keyMoments}</ul></div>` : ''}
                ${bullets ? `<div class="recap-bullets"><strong>Summary:</strong><ul>${bullets}</ul></div>` : ''}
            </div>
        `;
    } catch (err) {
        container.innerHTML = `<div class="card recap-card"><p class="dim">Recap failed: ${escHtml(err.message)}</p></div>`;
    }
}

// ââ #103 Viral Pattern Analyzer âââââââââââââââââââ
let viralVisible = false;

function toggleViralPatterns() {
    viralVisible = !viralVisible;
    const section = $("#viralSection");
    const btn = $("#viralToggle");
    if (viralVisible) {
        show(section);
        btn.classList.add("active");
        section.scrollIntoView({ behavior: "smooth" });
    } else {
        hide(section);
        btn.classList.remove("active");
    }
}

// Analyze external trend samples and summarize reusable title/hook/theme patterns.
async function analyzeViralPatterns() {
    const loading = $("#viralLoading");
    const results = $("#viralResults");
    results.innerHTML = "";
    show(loading);

    // Also show the viral section if not visible
    if (!viralVisible) toggleViralPatterns();

    try {
        const res = await fetchWithTimeout(`${API}/api/viral-patterns`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ region: "ID", count: 15 }),
        }, 120000);
        const data = await res.json();
        if (data.error) throw new Error(data.error);

        const a = data.analysis;

        // Title patterns
        const titlePatterns = (a.title_patterns || []).map(p => `
            <div class="pattern-item">
                <strong>${escHtml(p.pattern)}</strong>
                <span class="insight-chip">${escHtml(p.frequency || '')}</span>
                <p class="dim small">${escHtml(p.tip || '')}</p>
                <p class="dim small" style="font-style:italic">e.g. "${escHtml(p.example || '')}"</p>
            </div>
        `).join("");

        // Hook strategies
        const hooks = (a.hook_strategies || []).map(h => `
            <div class="pattern-item">
                <strong>${escHtml(h.strategy)}</strong>
                <span class="insight-chip">${escHtml(h.effectiveness || '')}</span>
                <p class="dim small">Template: "${escHtml(h.template || '')}"</p>
            </div>
        `).join("");

        // Content themes
        const themes = (a.content_themes || []).map(t => `
            <div class="pattern-item">
                <strong>${escHtml(t.theme)}</strong>
                <span class="insight-chip">Prevalence: ${escHtml(t.prevalence || '')}</span>
                <span class="insight-chip">Saturation: ${escHtml(t.saturation || '')}</span>
                <p class="dim small">${escHtml(t.opportunity || '')}</p>
            </div>
        `).join("");

        // Format breakdown
        const formats = (a.format_breakdown || []).map(f =>
            `<span class="insight-chip">${escHtml(f.format)} ${f.percentage || '?'}% ${f.trending_direction === 'up' ? 'ðŸˆ' : f.trending_direction === 'down' ? 'ðŸ' : 'âž¡ï¸'}</span>`
        ).join(" ");

        // Recommendations
        const recs = (a.actionable_recommendations || []).map(r => `<li>${escHtml(r)}</li>`).join("");

        // Duration
        const dur = a.duration_insights || {};

        results.innerHTML = `
            <div class="viral-analysis">
                <div class="viral-summary">${escHtml(a.overall_trend_summary || '')}</div>

                <div class="viral-section">
                    <h4>â± Duration Sweet Spot</h4>
                    <p>Target: <strong>${escHtml(dur.sweet_spot || 'N/A')}</strong></p>
                    <p class="dim small">${escHtml(dur.recommendation || '')}</p>
                </div>

                <div class="viral-section">
                    <h4>ðŸŠ Format Breakdown</h4>
                    <div class="insight-row">${formats}</div>
                </div>

                <div class="viral-section">
                    <h4>ðŸ Title Patterns</h4>
                    ${titlePatterns}
                </div>

                <div class="viral-section">
                    <h4>ðŸŽ£ Hook Strategies</h4>
                    ${hooks}
                </div>

                <div class="viral-section">
                    <h4>ðŸŽ¯ Content Themes</h4>
                    ${themes}
                </div>

                <div class="viral-section">
                    <h4>ðŸš Actionable Recommendations</h4>
                    <ul>${recs}</ul>
                </div>
            </div>
        `;
    } catch (err) {
        results.innerHTML = `<p class="dim">Analysis failed: ${escHtml(err.message)}</p>`;
    } finally {
        hide(loading);
    }
}

// ââ #102 Niche Gap Finder âââââââââââââââââââââââââ
let nicheVisible = false;

function toggleNicheGap() {
    nicheVisible = !nicheVisible;
    const section = $("#nicheSection");
    const btn = $("#nicheToggle");
    if (nicheVisible) {
        show(section);
        btn.classList.add("active");
        section.scrollIntoView({ behavior: "smooth" });
    } else {
        hide(section);
        btn.classList.remove("active");
    }
}

// Generate market-gap suggestions (topics, angles, keywords) for a chosen niche.
async function findNicheGaps() {
    const niche = $("#nicheInput").value.trim();
    if (!niche) return showToast("Enter a niche first!");

    const competitors = $("#nicheCompetitors").value.trim();
    const loading = $("#nicheLoading");
    const results = $("#nicheResults");
    results.innerHTML = "";
    show(loading);

    try {
        const res = await fetchWithTimeout(`${API}/api/niche-gaps`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                niche,
                competitors: competitors ? competitors.split(",").map(c => c.trim()) : [],
            }),
        }, 120000);
        const data = await res.json();
        if (data.error) throw new Error(data.error);

        const a = data.analysis;

        // Content gaps
        const gaps = (a.content_gaps || []).map(g => `
            <div class="pattern-item">
                <div class="gap-header">
                    <strong>${escHtml(g.topic)}</strong>
                    <span class="viral-badge ${g.opportunity_score >= 80 ? 'viral-fire' : g.opportunity_score >= 60 ? 'viral-high' : 'viral-mid'}">ðŸŽ¯ ${g.opportunity_score}</span>
                </div>
                <p class="dim small">${escHtml(g.reasoning || '')}</p>
                ${(g.suggested_titles || []).map(t => `<p class="dim small" style="font-style:italic">"${escHtml(t)}"</p>`).join("")}
            </div>
        `).join("");

        // Viral angles
        const angles = (a.viral_angles || []).map(v => `
            <div class="pattern-item">
                <strong>${escHtml(v.angle)}</strong>
                <span class="insight-chip">${escHtml(v.viral_potential || '')}</span>
                <span class="insight-chip">${escHtml(v.format || '')}</span>
                <p class="dim small" style="font-style:italic">"${escHtml(v.example_title || '')}"</p>
            </div>
        `).join("");

        // Keywords
        const keywords = (a.low_competition_keywords || []).map(k => `
            <div class="pattern-item">
                <strong>"${escHtml(k.keyword)}"</strong>
                <span class="insight-chip">Demand: ${escHtml(k.estimated_demand || '')}</span>
                <span class="insight-chip">Competition: ${escHtml(k.competition || '')}</span>
                <p class="dim small">${escHtml(k.suggested_video || '')}</p>
            </div>
        `).join("");

        // Underserved audiences
        const audiences = (a.underserved_audiences || []).map(u => `
            <div class="pattern-item">
                <strong>${escHtml(u.segment)}</strong>
                <span class="insight-chip">${escHtml(u.size_estimate || '')}</span>
                <p class="dim small">${escHtml(u.content_idea || '')}</p>
            </div>
        `).join("");

        // Trending subtopics
        const subtopics = (a.trending_subtopics || []).map(s => `
            <span class="insight-chip">${escHtml(s.subtopic)} ${s.growth_direction === 'rising' ? 'ðŸˆ' : s.growth_direction === 'declining' ? 'ðŸ' : 'âž¡ï¸'}</span>
        `).join(" ");

        results.innerHTML = `
            <div class="niche-analysis">
                <div class="viral-summary">${escHtml(a.overall_assessment || '')}</div>

                <div class="viral-section">
                    <h4>ðŸˆ Trending Subtopics</h4>
                    <div class="insight-row">${subtopics}</div>
                </div>

                <div class="viral-section">
                    <h4>ðŸŽ¯ Content Gaps (High Opportunity)</h4>
                    ${gaps}
                </div>

                <div class="viral-section">
                    <h4>ðŸš Viral Angles</h4>
                    ${angles}
                </div>

                <div class="viral-section">
                    <h4>ðŸ Low-Competition Keywords</h4>
                    ${keywords}
                </div>

                <div class="viral-section">
                    <h4>ðŸ¥ Underserved Audiences</h4>
                    ${audiences}
                </div>
            </div>
        `;
    } catch (err) {
        results.innerHTML = `<p class="dim">Analysis failed: ${escHtml(err.message)}</p>`;
    } finally {
        hide(loading);
    }
}

// ââ Subtitle Editor ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

let _subEditorJobId = null;
let _subEditorClipIndex = null;
let _subEditorChunks = [];
let _subEditorDuration = 60;
let _subEditorSelected = -1;
let _subEditorRAF = null;
let _subEditorDragging = null; // { idx, field, startX, origVal }
let _subEditorSpeakers = [];        // ["Speaker 1", "Speaker 2", ...]
let _subEditorSpeakerColors = {};   // { "Speaker 1": "#00ffff", ... }
let _subEditorSpeakerDetect = false;

/**
 * Open per-clip subtitle editor modal.
 * Loads editable chunks from backend and wires timeline/list interactions.
 */
async function openSubtitleEditor(jobId, clipIndex) {
    _subEditorJobId = jobId;
    _subEditorClipIndex = clipIndex;
    _subEditorSelected = -1;

    // Remove existing modal if any
    let modal = document.getElementById("subEditorModal");
    if (modal) modal.remove();

    // Get video preview URL from existing clip card
    const card = document.getElementById(`clip-card-${clipIndex}`);
    const existingVideo = card?.querySelector("video source");
    const videoSrc = existingVideo ? existingVideo.src : "";

    // Create modal
    modal = document.createElement("div");
    modal.id = "subEditorModal";
    modal.className = "sub-editor-modal";
    modal.innerHTML = `
        <div class="sub-editor-backdrop" onclick="closeSubtitleEditor()"></div>
        <div class="sub-editor-panel">
            <div class="sub-editor-header">
                <h3>âœï¸ Edit Subtitles â Clip ${clipIndex}</h3>
                <div class="sub-editor-head-actions">
                    <button class="btn ghost sm" onclick="addSubtitleChunk()" title="Add a new subtitle line">+ Add Line</button>
                    <button class="btn ghost sm" onclick="closeSubtitleEditor()">âœ Close</button>
                </div>
            </div>

            <!-- Video preview + Timeline -->
            <div class="sub-editor-preview">
                <video id="subEditorVideo" class="sub-editor-video" controls preload="auto">
                    ${videoSrc ? `<source src="${videoSrc}" type="video/mp4">` : ""}
                </video>
                <div class="sub-timeline-wrap">
                    <div class="sub-timeline-time sub-timeline-time-left" id="subTimelineCurrent">0:00</div>
                    <div class="sub-timeline" id="subTimeline" onmousedown="onTimelineMouseDown(event)">
                        <div class="sub-timeline-bg"></div>
                        <div id="subTimelineBlocks"></div>
                        <div class="sub-playhead" id="subPlayhead"></div>
                    </div>
                    <div class="sub-timeline-time sub-timeline-time-right" id="subTimelineTotal">0:00</div>
                </div>
                <div class="sub-timeline-legend">
                    <span>ðŸŽ¯ Click timeline to seek â¢ Click block to select â¢ Drag edges to adjust timing</span>
                </div>
            </div>

            <!-- Speaker color config (shown when multi-speaker detected) -->
            <div id="subEditorSpeakerPanel" class="sub-speaker-panel" style="display:none">
                <div class="sub-speaker-panel-header">
                    <span>ðŸŽ¤ Speaker Colors</span>
                    <button class="btn ghost sm" onclick="addEditorSpeaker()">+ Speaker</button>
                </div>
                <div id="subEditorSpeakerList" class="sub-speaker-list"></div>
            </div>

            <p class="sub-editor-hint">Edit text, adjust timing, assign speaker, or delete wrong lines.</p>
            <div id="subEditorList" class="sub-editor-list">
                <div class="sub-editor-loading"><div class="spinner"></div><span>Loading subtitlesâ¦</span></div>
            </div>
            <div class="sub-editor-footer">
                <span class="sub-editor-status" id="subEditorStatus"></span>
                <button class="btn solid" id="subEditorSaveBtn" onclick="saveSubtitleEdits()" disabled>Save & Re-render</button>
            </div>
        </div>
    `;
    document.body.appendChild(modal);

    // Setup video time tracking
    const video = document.getElementById("subEditorVideo");
    if (video) {
        video.addEventListener("loadedmetadata", () => {
            const total = document.getElementById("subTimelineTotal");
            if (total) total.textContent = fmtTimeSub(video.duration);
        });
        video.addEventListener("play", startPlayheadLoop);
        video.addEventListener("pause", stopPlayheadLoop);
        video.addEventListener("seeked", updatePlayhead);
        video.addEventListener("ended", stopPlayheadLoop);
    }

    // Fetch subtitle data
    try {
        const res = await fetchWithTimeout(`${API}/api/job/${jobId}/clip/${clipIndex}/subtitles`, {}, 15000);
        const data = await res.json();
        if (data.error) {
            document.getElementById("subEditorList").innerHTML = `<p class="dim" style="padding:1rem">${escHtml(data.error)}</p>`;
            return;
        }
        _subEditorChunks = data.chunks || [];
        _subEditorDuration = data.duration || 60;
        _subEditorSpeakers = data.speakers || [];
        _subEditorSpeakerColors = data.speaker_colors || {};
        _subEditorSpeakerDetect = data.speaker_detect || false;

        // Ensure all chunks have a speaker field
        _subEditorChunks.forEach(c => {
            if (!c.speaker) c.speaker = _subEditorSpeakers[0] || "Speaker 1";
        });

        // If multiple speakers or speaker detect is on, show speaker panel
        if (_subEditorSpeakers.length > 1 || _subEditorSpeakerDetect) {
            renderEditorSpeakerPanel();
        }

        const totalEl = document.getElementById("subTimelineTotal");
        if (totalEl) totalEl.textContent = fmtTimeSub(_subEditorDuration);
        renderSubtitleEditor();
        renderTimelineBlocks();
    } catch (err) {
        document.getElementById("subEditorList").innerHTML = `<p class="dim" style="padding:1rem">Failed to load subtitles: ${escHtml(err.message)}</p>`;
    }
}

function fmtTimeSub(s) {
    if (!s || isNaN(s)) return "0:00";
    const m = Math.floor(s / 60);
    const sec = Math.floor(s % 60);
    const cs = Math.floor((s % 1) * 10);
    return `${m}:${sec.toString().padStart(2, "0")}.${cs}`;
}

// ââ Speaker panel in editor ââââââââââââââââââââââââââââââââââââââââââââââââââ

// Render per-speaker color controls used by timeline blocks and subtitle rows.
function renderEditorSpeakerPanel() {
    const panel = document.getElementById("subEditorSpeakerPanel");
    const list = document.getElementById("subEditorSpeakerList");
    if (!panel || !list) return;
    panel.style.display = "";

    let html = "";
    _subEditorSpeakers.forEach((spk) => {
        const color = _subEditorSpeakerColors[spk] || "#ffffff";
        const safeSpk = escHtml(spk).replace(/"/g, "&quot;");
        html += `<div class="sub-speaker-row">
            <input type="color" class="spk-color" value="${color}" onchange="onEditorSpeakerColorChange('${safeSpk}', this.value)" />
            <span class="spk-label" style="color:${color}">${escHtml(spk)}</span>
        </div>`;
    });
    list.innerHTML = html;
}

function onEditorSpeakerColorChange(speaker, color) {
    _subEditorSpeakerColors[speaker] = color;
    renderEditorSpeakerPanel();
    renderTimelineBlocks();
    renderSubtitleEditor();
}

function addEditorSpeaker() {
    const nextIdx = _subEditorSpeakers.length + 1;
    const name = `Speaker ${nextIdx}`;
    if (_subEditorSpeakers.includes(name)) return;
    const defaultColors = ["#00ffff", "#ffff00", "#ff88ff", "#00ff88", "#ff8800", "#0088ff", "#ff0000", "#ff0088"];
    _subEditorSpeakers.push(name);
    _subEditorSpeakerColors[name] = defaultColors[(nextIdx - 1) % defaultColors.length];
    renderEditorSpeakerPanel();
    renderSubtitleEditor();
}

function getSpeakerColor(speaker) {
    return _subEditorSpeakerColors[speaker] || "#ffffff";
}

// ââ Timeline rendering âââââââââââââââââââââââââââââââââââââââââââââââââââââââ

// Render draggable subtitle blocks on timeline based on chunk start/end values.
function renderTimelineBlocks() {
    const container = document.getElementById("subTimelineBlocks");
    if (!container) return;

    // Fallback colors for non-speaker mode
    const fallbackColors = [
        "rgba(139,92,246,.55)", "rgba(34,197,94,.50)",
        "rgba(59,130,246,.50)", "rgba(245,158,11,.50)",
        "rgba(236,72,153,.50)", "rgba(20,184,166,.50)",
    ];

    let html = "";
    _subEditorChunks.forEach((chunk, i) => {
        const left = (chunk.start / _subEditorDuration) * 100;
        const width = ((chunk.end - chunk.start) / _subEditorDuration) * 100;

        // Use speaker color if available, else cycle fallback
        let bgColor;
        if (chunk.speaker && _subEditorSpeakerColors[chunk.speaker]) {
            bgColor = hexToRgba(_subEditorSpeakerColors[chunk.speaker], 0.55);
        } else {
            bgColor = fallbackColors[i % fallbackColors.length];
        }

        const isSelected = i === _subEditorSelected;
        const selectedClass = isSelected ? " sub-block-selected" : "";
        const borderColor = isSelected ? "var(--accent)" : "rgba(255,255,255,.15)";

        html += `<div class="sub-timeline-block${selectedClass}" data-idx="${i}"
            style="left:${left}%;width:${Math.max(width, 0.3)}%;background:${bgColor};border-color:${borderColor}"
            onclick="selectSubChunk(${i})" title="#${i + 1} [${escHtml(chunk.speaker || '')}]: ${escHtml(chunk.text).replace(/"/g, '&quot;')}">
            <div class="sub-block-handle sub-block-handle-left" onmousedown="startBlockDrag(event, ${i}, 'start')"></div>
            <div class="sub-block-handle sub-block-handle-right" onmousedown="startBlockDrag(event, ${i}, 'end')"></div>
        </div>`;
    });
    container.innerHTML = html;
}

function hexToRgba(hex, alpha) {
    hex = hex.replace("#", "");
    if (hex.length === 3) hex = hex.split("").map(c => c + c).join("");
    const r = parseInt(hex.substring(0, 2), 16);
    const g = parseInt(hex.substring(2, 4), 16);
    const b = parseInt(hex.substring(4, 6), 16);
    return `rgba(${r},${g},${b},${alpha})`;
}

// Sync list highlight and video seek position when user selects a subtitle chunk.
function selectSubChunk(idx) {
    _subEditorSelected = idx;
    renderTimelineBlocks();

    // Highlight the row in the list
    document.querySelectorAll(".sub-editor-row").forEach(row => row.classList.remove("sub-row-active"));
    const row = document.querySelector(`.sub-editor-row[data-idx="${idx}"]`);
    if (row) {
        row.classList.add("sub-row-active");
        row.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    // Seek video to this subtitle's start
    const video = document.getElementById("subEditorVideo");
    if (video && _subEditorChunks[idx]) {
        video.currentTime = _subEditorChunks[idx].start;
    }
}

// ââ Playhead tracking ââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

function startPlayheadLoop() {
    stopPlayheadLoop();
    function tick() {
        updatePlayhead();
        _subEditorRAF = requestAnimationFrame(tick);
    }
    _subEditorRAF = requestAnimationFrame(tick);
}

function stopPlayheadLoop() {
    if (_subEditorRAF) {
        cancelAnimationFrame(_subEditorRAF);
        _subEditorRAF = null;
    }
}

// Keep playhead position and currently playing subtitle row in sync with video time.
function updatePlayhead() {
    const video = document.getElementById("subEditorVideo");
    const playhead = document.getElementById("subPlayhead");
    const currentEl = document.getElementById("subTimelineCurrent");
    if (!video || !playhead) return;

    const t = video.currentTime;
    const pct = (_subEditorDuration > 0) ? (t / _subEditorDuration) * 100 : 0;
    playhead.style.left = `${Math.min(pct, 100)}%`;
    if (currentEl) currentEl.textContent = fmtTimeSub(t);

    // Highlight active subtitle row
    let activeIdx = -1;
    for (let i = 0; i < _subEditorChunks.length; i++) {
        if (t >= _subEditorChunks[i].start && t <= _subEditorChunks[i].end) {
            activeIdx = i;
            break;
        }
    }
    document.querySelectorAll(".sub-editor-row[data-idx]").forEach(row => {
        const ri = parseInt(row.dataset.idx);
        row.classList.toggle("sub-row-playing", ri === activeIdx);
    });
}

// ââ Timeline click to seek ââââââââââââââââââââââââââââââââââââââââââââââââââ

// Seek preview video by clicking empty timeline area; block clicks are handled separately.
function onTimelineMouseDown(e) {
    // If it's a block handle drag, don't seek
    if (e.target.classList.contains("sub-block-handle")) return;
    if (e.target.closest(".sub-timeline-block")) {
        // Block click is handled by selectSubChunk
        return;
    }

    const timeline = document.getElementById("subTimeline");
    if (!timeline) return;
    const rect = timeline.getBoundingClientRect();
    const pct = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const t = pct * _subEditorDuration;

    const video = document.getElementById("subEditorVideo");
    if (video) video.currentTime = t;
    updatePlayhead();
}

// ââ Block drag to adjust timing âââââââââââââââââââââââââââââââââââââââââââââ

// Begin drag state for left/right handles used to retime subtitle boundaries.
function startBlockDrag(e, idx, field) {
    e.preventDefault();
    e.stopPropagation();

    const timeline = document.getElementById("subTimeline");
    if (!timeline) return;
    const rect = timeline.getBoundingClientRect();

    _subEditorDragging = {
        idx, field,
        timelineLeft: rect.left,
        timelineWidth: rect.width,
    };

    document.addEventListener("mousemove", onBlockDrag);
    document.addEventListener("mouseup", stopBlockDrag);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
}

function onBlockDrag(e) {
    if (!_subEditorDragging) return;
    const { idx, field, timelineLeft, timelineWidth } = _subEditorDragging;
    const pct = Math.max(0, Math.min(1, (e.clientX - timelineLeft) / timelineWidth));
    const newTime = Math.round(pct * _subEditorDuration * 100) / 100;

    const chunk = _subEditorChunks[idx];
    if (!chunk) return;

    if (field === "start") {
        chunk.start = Math.max(0, Math.min(newTime, chunk.end - 0.1));
    } else {
        chunk.end = Math.min(_subEditorDuration, Math.max(newTime, chunk.start + 0.1));
    }

    renderTimelineBlocks();
    // Update corresponding input in the list
    const row = document.querySelector(`.sub-editor-row[data-idx="${idx}"]`);
    if (row) {
        const inputs = row.querySelectorAll("input[type=number]");
        if (inputs[0]) inputs[0].value = chunk.start;
        if (inputs[1]) inputs[1].value = chunk.end;
    }
}

function stopBlockDrag() {
    _subEditorDragging = null;
    document.removeEventListener("mousemove", onBlockDrag);
    document.removeEventListener("mouseup", stopBlockDrag);
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
}

// ââ Subtitle list rendering âââââââââââââââââââââââââââââââââââââââââââââââââ

// Render editable subtitle rows (time, speaker, text) from in-memory chunk model.
function renderSubtitleEditor() {
    const list = document.getElementById("subEditorList");
    if (!_subEditorChunks.length) {
        list.innerHTML = `<p class="dim" style="padding:1rem">No subtitle chunks found.</p>`;
        return;
    }

    const showSpeaker = _subEditorSpeakers.length > 1 || _subEditorSpeakerDetect;

    let html = `<div class="sub-editor-row sub-editor-row-header${showSpeaker ? ' sub-row-with-speaker' : ''}">
        <span class="sub-col-num">#</span>
        <span class="sub-col-time">Start (s)</span>
        <span class="sub-col-time">End (s)</span>
        ${showSpeaker ? '<span class="sub-col-speaker">Speaker</span>' : ''}
        <span class="sub-col-text">Text</span>
        <span class="sub-col-del"></span>
    </div>`;

    _subEditorChunks.forEach((chunk, i) => {
        const safeText = escHtml(chunk.text).replace(/"/g, "&quot;");
        const activeClass = i === _subEditorSelected ? " sub-row-active" : "";
        const spkColor = getSpeakerColor(chunk.speaker);
        const rowClass = showSpeaker ? " sub-row-with-speaker" : "";

        let speakerCol = "";
        if (showSpeaker) {
            let spkOptions = _subEditorSpeakers.map(s =>
                `<option value="${escHtml(s).replace(/"/g, '&quot;')}"${s === chunk.speaker ? ' selected' : ''}>${escHtml(s)}</option>`
            ).join("");
            speakerCol = `<select class="sub-col-speaker sub-input sub-speaker-select" style="border-left:3px solid ${spkColor}" onchange="updateSubChunk(${i}, 'speaker', this.value)" onclick="event.stopPropagation()">${spkOptions}</select>`;
        }

        html += `<div class="sub-editor-row${activeClass}${rowClass}" data-idx="${i}" onclick="selectSubChunk(${i})"${showSpeaker ? ` style="border-left:2px solid ${spkColor}"` : ''}>
            <span class="sub-col-num">${i + 1}</span>
            <input type="number" class="sub-col-time sub-input" value="${chunk.start}" step="0.1" min="0" max="${_subEditorDuration}" onchange="updateSubChunk(${i}, 'start', this.value)" onclick="event.stopPropagation()" />
            <input type="number" class="sub-col-time sub-input" value="${chunk.end}" step="0.1" min="0" max="${_subEditorDuration}" onchange="updateSubChunk(${i}, 'end', this.value)" onclick="event.stopPropagation()" />
            ${speakerCol}
            <input type="text" class="sub-col-text sub-input" value="${safeText}" onchange="updateSubChunk(${i}, 'text', this.value)" onclick="event.stopPropagation()" />
            <button class="sub-del-btn" onclick="event.stopPropagation();deleteSubChunk(${i})" title="Delete this line">ðŸ</button>
        </div>`;
    });

    list.innerHTML = html;
    document.getElementById("subEditorSaveBtn").disabled = false;
}

function updateSubChunk(idx, field, value) {
    if (idx < 0 || idx >= _subEditorChunks.length) return;
    if (field === "start" || field === "end") {
        _subEditorChunks[idx][field] = parseFloat(value) || 0;
    } else {
        _subEditorChunks[idx][field] = value;
    }
    renderTimelineBlocks();
}

function deleteSubChunk(idx) {
    _subEditorChunks.splice(idx, 1);
    if (_subEditorSelected >= _subEditorChunks.length) _subEditorSelected = -1;
    renderSubtitleEditor();
    renderTimelineBlocks();
}

// Append a starter subtitle line after the last known timestamp.
function addSubtitleChunk() {
    const lastEnd = _subEditorChunks.length > 0
        ? _subEditorChunks[_subEditorChunks.length - 1].end
        : 0;
    const defaultSpeaker = _subEditorSpeakers[0] || "Speaker 1";
    _subEditorChunks.push({
        start: Math.round((lastEnd + 0.1) * 100) / 100,
        end: Math.round((lastEnd + 1.5) * 100) / 100,
        text: "New subtitle",
        speaker: defaultSpeaker,
    });
    renderSubtitleEditor();
    renderTimelineBlocks();
    // Scroll to bottom
    const list = document.getElementById("subEditorList");
    list.scrollTop = list.scrollHeight;
}

function closeSubtitleEditor() {
    stopPlayheadLoop();
    const modal = document.getElementById("subEditorModal");
    if (modal) modal.remove();
    _subEditorChunks = [];
    _subEditorSelected = -1;
    _subEditorSpeakers = [];
    _subEditorSpeakerColors = {};
}

// Persist edited subtitle chunks and trigger backend re-render for the selected clip.
async function saveSubtitleEdits() {
    const saveBtn = document.getElementById("subEditorSaveBtn");
    const status = document.getElementById("subEditorStatus");
    saveBtn.disabled = true;
    status.textContent = "Re-rendering clip with edited subtitlesâ¦";
    status.className = "sub-editor-status active";

    // Filter out empty text and sort by start time
    const chunks = _subEditorChunks
        .filter(c => c.text && c.text.trim() && c.end > c.start)
        .sort((a, b) => a.start - b.start);

    if (!chunks.length) {
        status.textContent = "No valid subtitle lines to save.";
        status.className = "sub-editor-status error";
        saveBtn.disabled = false;
        return;
    }

    try {
        const res = await fetchWithTimeout(`${API}/api/job/${_subEditorJobId}/clip/${_subEditorClipIndex}/subtitles`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                chunks,
                speaker_colors: _subEditorSpeakerColors,
            }),
        }, 180000);

        const data = await res.json();
        if (data.error) {
            status.textContent = `Error: ${data.error}`;
            status.className = "sub-editor-status error";
            saveBtn.disabled = false;
            return;
        }

        status.textContent = "âœ Subtitles saved & clip re-rendered!";
        status.className = "sub-editor-status success";

        // Refresh video in the clip card
        const clip = data.clip;
        if (clip) {
            const card = document.getElementById(`clip-card-${_subEditorClipIndex}`);
            if (card) {
                const video = card.querySelector("video");
                if (video) {
                    const previewUrl = `${API}/api/clip/${_subEditorJobId}/${encodeURIComponent(clip.filename)}/preview?t=${Date.now()}`;
                    video.src = previewUrl;
                    video.load();
                }
            }
            const stored = window._currentClips?.find(c => c.clip_index === _subEditorClipIndex);
            if (stored) stored.filename = clip.filename;
        }

        showToast("Subtitles updated!");
        setTimeout(() => closeSubtitleEditor(), 1500);
    } catch (err) {
        status.textContent = `Error: ${err.message}`;
        status.className = "sub-editor-status error";
        saveBtn.disabled = false;
    }
}

// ââ Settings: Speaker Color Panel ââââââââââââââââââââââââââââââââââââââââââââ

function toggleSpeakerColors() {
    const sel = document.getElementById("speakerDetect");
    const panel = document.getElementById("speakerColorPanel");
    if (!sel || !panel) return;
    panel.style.display = sel.value === "on" ? "" : "none";
}

function addSpeakerSlot() {
    const list = document.getElementById("speakerColorList");
    if (!list) return;
    const count = list.querySelectorAll(".speaker-color-row").length;
    if (count >= 8) return; // max 8 speakers
    const defaultColors = ["#00ffff", "#ffff00", "#ff88ff", "#00ff88", "#ff8800", "#0088ff", "#ff0000", "#ff0088"];
    const color = defaultColors[count % defaultColors.length];
    const row = document.createElement("div");
    row.className = "speaker-color-row";
    row.dataset.spk = count;
    row.innerHTML = `
        <span class="spk-label">Speaker ${count + 1}</span>
        <input type="color" class="spk-color" value="${color}" onchange="onSpeakerColorChange()" />
        <button class="spk-remove" onclick="this.parentElement.remove()" title="Remove">âœ</button>
    `;
    list.appendChild(row);
}

function onSpeakerColorChange() {
    // Settings panel color change â just updates the inputs, collected at submit time
}

function getSpeakerColorsFromSettings() {
    const rows = document.querySelectorAll("#speakerColorList .speaker-color-row");
    const colors = {};
    rows.forEach((row, i) => {
        const label = row.querySelector(".spk-label")?.textContent?.trim() || `Speaker ${i + 1}`;
        const color = row.querySelector(".spk-color")?.value || "#ffffff";
        colors[label] = color;
    });
    return colors;
}

// ââ Initialization & UX ââââââââââââââââââââââââââââââââââââââââââ
document.addEventListener("DOMContentLoaded", () => {
    const urlInput = document.getElementById("videoUrl");
    const clearBtn = document.getElementById("clearUrlBtn");

    if (urlInput) {
        // Auto-focus the URL input on load
        urlInput.focus();

        // Show/hide clear button
        urlInput.addEventListener("input", () => {
            if (clearBtn) {
                clearBtn.style.display = urlInput.value.length > 0 ? "flex" : "none";
            }
        });
    }

    if (clearBtn) {
        clearBtn.addEventListener("click", () => {
            if (urlInput) {
                urlInput.value = "";
                urlInput.focus();
                clearBtn.style.display = "none";
            }
        });
    }
});

