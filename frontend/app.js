// ── State ──────────────────────────────────────────
const API = "";
let currentJobId = null;
let pollTimer = null;
let historyVisible = false;
let hasWatermark = false;

// ── DOM Helpers ───────────────────────────────────
const $ = (sel) => document.querySelector(sel);
const show = (el) => el?.classList.remove("hidden");
const hide = (el) => el?.classList.add("hidden");

// ── Format helpers ────────────────────────────────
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

// ── Toast ─────────────────────────────────────────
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

function copyText(text, label = "Copied!") {
    navigator.clipboard.writeText(text).then(() => showToast(label));
}

// ── Phase 1: Start clipping ──────────────────────
async function startClipping() {
    const url = $("#videoUrl").value.trim();
    if (!url) { $("#videoUrl").focus(); return; }

    const numClips = parseInt($("#numClips").value);
    const clipDuration = $("#clipDuration").value;

    resetUI();
    show($("#progressSection"));
    updateStage("analyzing");
    $("#clipBtn").disabled = true;

    try {
        const customPrompt = $("#customPrompt").value.trim();
        const res = await fetch(`${API}/api/clip`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url, num_clips: numClips, clip_duration: clipDuration, custom_prompt: customPrompt }),
        });

        const data = await res.json();
        if (data.error) throw new Error(data.error);

        currentJobId = data.job_id;
        startPolling();
    } catch (err) {
        showError(err.message);
    }
}

// ── Polling ───────────────────────────────────────
function startPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollJob, 1200);
    pollJob();
}

async function pollJob() {
    if (!currentJobId) return;

    try {
        const res = await fetch(`${API}/api/job/${currentJobId}`);
        const job = await res.json();

        if (job.error && job.status === "error") {
            clearInterval(pollTimer);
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
                break;
        }
    } catch (err) {
        console.error("Polling error:", err);
    }
}

// ── Progress ──────────────────────────────────────
function updateProgress(job) {
    const step = job.step || "";
    const prog = job.progress || {};

    $("#progressStep").textContent = step;

    if (job.status === "analyzing") {
        $("#progressTitle").textContent = "Analyzing your video...";
        // Indeterminate animation for analysis
        const bar = $("#progressBar");
        bar.style.width = "100%";
        bar.style.opacity = "0.3";
        bar.style.animation = "pulse 1.5s ease-in-out infinite";
    } else if (prog.total > 0) {
        const bar = $("#progressBar");
        bar.style.animation = "none";
        bar.style.opacity = "1";
        bar.style.width = `${Math.max(prog.percent, 5)}%`;
        $("#progressTitle").textContent = `Processing clip ${prog.current}/${prog.total}`;
    }
}

const STAGE_ORDER = ["analyzing", "preview", "downloading", "clipping", "complete"];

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

// ── Preview (Phase 1 → Phase 2) ──────────────────
function showPreview(job) {
    const section = $("#previewSection");
    const grid = $("#previewGrid");

    if (job.video_info) {
        $("#previewVideoTitle").textContent = job.video_info.title || "";
    }

    grid.innerHTML = "";
    const clips = job.clip_suggestions || [];

    clips.forEach((clip) => {
        const item = document.createElement("div");
        item.className = "preview-item selected";
        item.dataset.clipId = clip.clip_id;

        const scorePercent = clip.viral_score ? `${Math.round(clip.viral_score * 10)}%` : "";
        const duration = fmtDuration(clip.end - clip.start);

        item.innerHTML = `
            <div class="preview-check">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>
            </div>
            <div class="preview-info">
                <h4>${escHtml(clip.title || `Clip ${clip.clip_id}`)}</h4>
                <p>${escHtml(clip.description || "")}</p>
                <div class="preview-meta">
                    <span class="preview-tag time">${fmtTime(clip.start)} – ${fmtTime(clip.end)} (${duration})</span>
                    ${scorePercent ? `<span class="preview-tag score">🔥 ${scorePercent} viral</span>` : ""}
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

// ── Phase 2: Confirm & Process ───────────────────
async function confirmClips() {
    const items = document.querySelectorAll(".preview-item.selected");
    const selectedIds = Array.from(items).map((el) => parseInt(el.dataset.clipId));
    const subStyle = $("#subStyle").value;
    const aspectRatio = $("#aspectRatio").value;
    const subLanguage = $("#subLanguage").value;
    const cropStyle = $("#cropStyle")?.value || "blur";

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
        const res = await fetch(`${API}/api/job/${currentJobId}/confirm`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                selected_ids: selectedIds,
                sub_style: subStyle,
                aspect_ratio: aspectRatio,
                sub_language: subLanguage,
                watermark: hasWatermark,
                crop_style: cropStyle,
            }),
        });

        const data = await res.json();
        if (data.error) throw new Error(data.error);

        startPolling();
    } catch (err) {
        showError(err.message);
    }
}

// ── Results ───────────────────────────────────────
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

        // Determine video aspect class from job settings
        const ar = job.aspect_ratio || "9:16";
        let videoAspect = "9/16";
        let thumbClass = "";
        if (ar === "16:9") { videoAspect = "16/9"; thumbClass = "landscape"; }
        else if (ar === "1:1") { videoAspect = "1/1"; thumbClass = "square"; }

        // Build thumbnail section with A/B variants
        const variants = clip.thumbnail_variants || [];
        let thumbHtml = "";
        if (thumbUrl || variants.length > 0) {
            let allThumbs = [];
            // Default thumbnail
            if (thumbUrl) {
                allThumbs.push(`<img class="thumb-variant selected ${thumbClass}" src="${thumbUrl}" alt="default" title="Default thumbnail — Click to select" onclick="selectThumbnail('${job.id}', ${clip.clip_index}, '${clip.thumbnail}', this)" data-filename="${clip.thumbnail}" />`);
            }
            // Variant thumbnails
            variants.forEach(v => {
                const vUrl = `${API}/api/clip/${job.id}/thumb/${encodeURIComponent(v.filename)}`;
                allThumbs.push(`<img class="thumb-variant ${thumbClass}" src="${vUrl}" alt="t=${v.timestamp}s" title="At ${v.timestamp}s — Click to select" onclick="selectThumbnail('${job.id}', ${clip.clip_index}, '${v.filename}', this)" data-filename="${v.filename}" />`);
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
                <h3>${escHtml(clip.title || `Clip ${clip.clip_index}`)}</h3>
                <p class="clip-caption">${escHtml(clip.description || "")}</p>

                ${thumbHtml}

                <!-- Trim Controls -->
                <div class="trim-controls">
                    <span class="trim-label">Trim:</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', -5)" title="-5s start">◂◂</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', -1)" title="-1s start">◂</button>
                    <span class="trim-time" id="trim-start-${clip.clip_index}">${fmtTime(clip.start)}</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', 1)" title="+1s start">▸</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'start', 5)" title="+5s start">▸▸</button>
                    <span style="color:var(--text-dimmer);margin:0 .2rem">—</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', -5)" title="-5s end">◂◂</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', -1)" title="-1s end">◂</button>
                    <span class="trim-time" id="trim-end-${clip.clip_index}">${fmtTime(clip.end)}</span>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', 1)" title="+1s end">▸</button>
                    <button class="trim-btn" onclick="trimClip(${clip.clip_index}, 'end', 5)" title="+5s end">▸▸</button>
                </div>

                <div class="clip-actions">
                    <a href="${downloadUrl}" class="btn-download-clip" style="text-decoration:none;display:inline-flex;align-items:center;gap:.4rem;padding:.5rem .9rem;border-radius:8px;font-size:.8rem;font-weight:500;">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                        Download
                    </a>
                    ${social ? `<button onclick="copyText(\`${escJs(social)}\`, 'Title copied!')">📋 Title</button>` : ""}
                    ${caption ? `<button onclick="copyText(\`${escJs(caption)}\`, 'Caption copied!')">📝 Caption</button>` : ""}
                </div>

                <!-- Share buttons -->
                <div class="share-row">
                    <button class="share-btn tiktok" onclick="shareTo('tiktok', ${clip.clip_index})">
                        <span>▶</span> TikTok
                    </button>
                    <button class="share-btn youtube" onclick="shareTo('youtube', ${clip.clip_index})">
                        <span>▶</span> YouTube
                    </button>
                    <button class="share-btn instagram" onclick="shareTo('instagram', ${clip.clip_index})">
                        <span>▶</span> Instagram
                    </button>
                    <button class="share-btn twitter" onclick="shareTo('twitter', ${clip.clip_index})">
                        <span>▶</span> X / Twitter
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
}

// ── Trim ──────────────────────────────────────────
async function trimClip(clipIndex, which, delta) {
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
        const res = await fetch(`${API}/api/job/${currentJobId}/trim`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ clip_index: clipIndex, start: newStart, end: newEnd }),
        });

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
    }
}

// ── Share ──────────────────────────────────────────
function shareTo(platform, clipIndex) {
    const clip = window._currentClips?.find((c) => c.clip_index === clipIndex);
    if (!clip) return;

    const title = clip.social_title || clip.title || "";
    const caption = clip.caption || "";
    const text = `${title}\n\n${caption}`;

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

// ── Watermark ─────────────────────────────────────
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
        $(".watermark-upload-btn")?.classList.add("has-file");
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

async function removeWatermark() {
    try {
        await fetch(`${API}/api/watermark`, { method: "DELETE" });
        hasWatermark = false;
        $("#watermarkLabel").textContent = "Upload Logo";
        $(".watermark-upload-btn")?.classList.remove("has-file");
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
            $(".watermark-upload-btn")?.classList.add("has-file");
            show($("#watermarkRemoveBtn"));
            const previewImg = $("#watermarkImg");
            previewImg.src = `${API}/api/watermark/preview?t=${Date.now()}`;
            show($("#watermarkPreview"));
        }
    } catch (err) { /* ignore */ }
}

// ── Thumbnail Download & Selection ────────────────
function downloadThumb(url) {
    const a = document.createElement("a");
    a.href = url;
    a.download = "thumbnail.jpg";
    a.click();
    showToast("Thumbnail downloaded!");
}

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

// ── Download All ──────────────────────────────────
function downloadAll() {
    if (!currentJobId) return;
    window.location.href = `${API}/api/download-all/${currentJobId}`;
}

// ── History ───────────────────────────────────────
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

// ── Error ─────────────────────────────────────────
function showError(msg) {
    hide($("#progressSection"));
    hide($("#previewSection"));
    $("#errorMessage").textContent = msg;
    show($("#errorSection"));
    $("#clipBtn").disabled = false;
}

// ── Reset ─────────────────────────────────────────
function resetUI() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = null;

    hide($("#progressSection"));
    hide($("#previewSection"));
    hide($("#errorSection"));
    hide($("#resultsSection"));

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

// ── Util ──────────────────────────────────────────
function escHtml(str) {
    const div = document.createElement("div");
    div.textContent = str || "";
    return div.innerHTML;
}

function escJs(str) {
    return (str || "").replace(/\\/g, "\\\\").replace(/`/g, "\\`").replace(/\$/g, "\\$");
}

// ── Keyboard shortcuts ───────────────────────────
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

// ── Init ──────────────────────────────────────────
document.addEventListener("DOMContentLoaded", () => {
    // Check URL params for auto-paste
    const params = new URLSearchParams(window.location.search);
    const url = params.get("url");
    if (url) {
        $("#videoUrl").value = url;
    }
    // Check if a watermark is already uploaded
    checkWatermark();
});
