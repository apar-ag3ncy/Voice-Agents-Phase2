/* =====================================================================
   Voice Agent V2 — app.js
   Features: WebSocket, VAD, barge-in, saved agents, conversation export
   ===================================================================== */

const WS_URL = `ws://${location.host}/ws`;
let clientId = localStorage.getItem("clientId");
let API_HEADERS = { 'X-User-ID': clientId };

const SAMPLE_RATE = 16000;
const SILENCE_RMS = 0.012;
const SILENCE_TTL = 1600;
const BARGE_RMS = 0.020;   // threshold to trigger barge-in while agent speaks

// ── DOM: Setup ────────────────────────────────────────────────────────────
const setupScreen = document.getElementById("setupScreen");
const mainApp = document.getElementById("mainApp");
const setupError = document.getElementById("setupError");
const createAgentBtn = document.getElementById("createAgentBtn");
const setupFileTags = document.getElementById("setupFileTags");
const setupDropZone = document.getElementById("setupDropZone");
const setupFileInput = document.getElementById("setupFileInput");
const savedSection = document.getElementById("savedAgentsSection");
const agentGallery = document.getElementById("agentGallery");

// ── DOM: Main ─────────────────────────────────────────────────────────────
const micBtn = document.getElementById("micBtn");
const micLabel = document.getElementById("micLabel");
const micHint = document.getElementById("micHint");
const statusDot = document.getElementById("statusDot");
const statusText = document.getElementById("statusText");
const conversation = document.getElementById("conversation");
const resetBtn = document.getElementById("resetBtn");
const reconfigBtn = document.getElementById("reconfigBtn");
const downloadBtn = document.getElementById("downloadBtn");
const canvas = document.getElementById("visualizer");
const ctx2d = canvas.getContext("2d");
const bargeHint = document.getElementById("bargeHint");
const headerAgentName = document.getElementById("headerAgentName");

// ── DOM: Cost ─────────────────────────────────────────────────────────────
const costSttProvider = document.getElementById("costSttProvider");
const costStt = document.getElementById("costStt");
const costLlmTokens = document.getElementById("costLlmTokens");
const costLlm = document.getElementById("costLlm");
const costTtsChars = document.getElementById("costTtsChars");
const costTts = document.getElementById("costTts");
const costTurnTotal = document.getElementById("costTurnTotal");
const costSessionTotal = document.getElementById("costSessionTotal");

// ── DOM: Knowledge ─────────────────────────────────────────────────────────
const mainDropZone = document.getElementById("mainDropZone");
const mainFileInput = document.getElementById("mainFileInput");
const uploadToast = document.getElementById("uploadToast");
const sourceList = document.getElementById("sourceList");

// ── State ─────────────────────────────────────────────────────────────────
let ws = null;

// appState: 'idle' | 'recording' | 'processing' | 'speaking'
let appState = 'idle';

let sharedCtx = null;  // one persistent AudioContext (recording + playback)
let micStream = null;
let vadProcessor = null;
let analyserNode = null;
let silenceTimer = null;
let animFrame = null;
let micActive = false;

let audioQueue = [];
let isPlaying = false;
let currentSourceNode = null;  // currently playing node — stopped instantly on barge-in

let pendingFiles = [];
let conversationLog = [];  // [{role, text, lang, time}]

// ═══════════════════════════════════════════════════════════════
// SETUP SCREEN
// ═══════════════════════════════════════════════════════════════

function switchTab(t) {
    ["Quick", "Prompt"].forEach(n => {
        document.getElementById(`tab${n}`).classList.toggle("active", n.toLowerCase() === t);
        document.getElementById(`panel${n}`).classList.toggle("active", n.toLowerCase() === t);
    });
}

async function init() {
    if (!clientId) {
        document.getElementById("loginOverlay").classList.remove("hidden");
        return;
    }
    
    // Hide administrative features for clients
    document.querySelector(".tab-bar")?.classList.add("hidden");
    document.getElementById("panelQuick")?.classList.add("hidden");
    document.getElementById("createAgentBtn")?.classList.add("hidden");
    document.getElementById("reconfigBtn")?.classList.add("hidden");
    
    await loadAgents();
    await checkActiveAgent();
    startAudioVisualizer();
}

async function clientLogin() {
    const code = document.getElementById("loginCode").value.trim();
    if (!code) return;
    
    // Validate by trying to list agents
    const res = await fetch("/agents", { headers: { "X-User-ID": code } });
    if (res.ok) {
        localStorage.setItem("clientId", code);
        location.reload();
    } else {
        document.getElementById("loginError").textContent = "Invalid Client Code. Contact Admin.";
    }
}

async function loadAgents() {
    const res = await fetch("/agents", { headers: API_HEADERS });
    const agents = await res.json();
    
    if (agents.length === 0) {
        agentGallery.innerHTML = "<p style='color:var(--muted)'>No agents assigned to you yet. Please chat with Admin.</p>";
        savedSection.classList.remove("hidden");
        return;
    }

    savedSection.classList.remove("hidden");
    agentGallery.innerHTML = agents.map(a => `
        <div class="agent-card ${a.id === activeAgentId ? 'active' : ''}" onclick="activateAgent('${a.id}')">
            <div class="agent-avatar">${a.name[0]}</div>
            <div class="agent-info">
                <div class="agent-name">${a.name}</div>
                <div class="agent-persona">${a.persona}</div>
            </div>
            <div class="agent-actions">
                <button class="agent-btn chat" onclick="event.stopPropagation(); startInteractionMode('${a.id}', 'chat')">💬 Chat</button>
                <button class="agent-btn call" onclick="event.stopPropagation(); startInteractionMode('${a.id}', 'call')">📞 Call</button>
            </div>
        </div>
    `).join('');
}

function startInteractionMode(id, mode) {
    activateAgent(id).then(() => {
        // Switch to the appropriate UI
        const dialPad = document.getElementById("dialPad");
        const chatInput = document.querySelector(".dial-chat-input");
        
        if (mode === 'chat') {
            dialPad.classList.add("hidden");
            chatInput.classList.remove("hidden");
        } else {
            dialPad.classList.remove("hidden");
            chatInput.classList.add("hidden");
        }
    });
}
setupFileInput.addEventListener("change", () => addSetupFiles([...setupFileInput.files]));
setupDropZone.addEventListener("dragover", e => { e.preventDefault(); setupDropZone.classList.add("drag-over"); });
setupDropZone.addEventListener("dragleave", () => setupDropZone.classList.remove("drag-over"));
setupDropZone.addEventListener("drop", e => {
    e.preventDefault(); setupDropZone.classList.remove("drag-over");
    addSetupFiles([...e.dataTransfer.files]);
});

function addSetupFiles(files) {
    files.forEach(f => { if (!pendingFiles.find(x => x.name === f.name)) pendingFiles.push(f); });
    renderSetupTags();
}
function removeSetupFile(i) { pendingFiles.splice(i, 1); renderSetupTags(); }
function renderSetupTags() {
    setupFileTags.innerHTML = pendingFiles.map((f, i) =>
        `<div class="file-tag">📄 ${f.name}<span class="file-tag-remove" onclick="removeSetupFile(${i})">✕</span></div>`
    ).join("");
}

// ── Agent gallery ─────────────────────────────────────────────────────────
async function loadSavedAgents() {
    try {
        const agents = await fetch("/agents").then(r => r.json());
        if (!agents.length) return;
        savedSection.classList.remove("hidden");
        agentGallery.innerHTML = agents.map(a => `
      <div class="agent-card">
        <button class="agent-card-del" onclick="deleteAgent('${a.id}', this)">🗑</button>
        <div class="agent-card-name">${a.name}</div>
        <div class="agent-card-meta">${a.persona}${a.company ? ` · ${a.company}` : ""}</div>
        <div class="card-actions">
          <button class="btn-action btn-chat" onclick="activateAgent('${a.id}', 'chat')">💬 Chat</button>
          <button class="btn-action btn-call" onclick="activateAgent('${a.id}', 'call')">📞 Call</button>
        </div>
      </div>`).join("");
    } catch { }
}

async function activateAgent(id, mode = 'call') {
    try {
        const res = await fetch(`/agents/${id}/activate`, { 
            method: "POST", 
            headers: API_HEADERS 
        });
        if (!res.ok) throw new Error("Failed to activate agent");
        const d = await res.json();
        activeAgentId = d.agent.id;
        headerAgentName.textContent = d.agent.name;
        
        // Reset state for new agent
        conversation.innerHTML = "";
        conversationLog = [];
        // Assuming updateSessionCost is defined elsewhere
        // updateSessionCost(0); 
        
        initWebSocket();
        // Assuming updateAgentStatus and renderAgents are defined elsewhere
        // await updateAgentStatus();
        // renderAgents();
        enterMainApp(d.agent, mode);
    } catch (e) {
        console.error(e);
        setupError.textContent = `Error: ${e.message}`;
    }
}

async function deleteAgent(id, btn) {
    btn.closest(".agent-card").style.opacity = "0.4";
    await fetch(`/agents/${id}`, { method: "DELETE", headers: API_HEADERS });
    await loadSavedAgents();
}

// ── Create agent ──────────────────────────────────────────────────────────
async function createAgent() {
    setupError.textContent = "";
    const name = document.getElementById("agentName").value.trim();
    const persona = document.getElementById("agentPersona").value.trim();
    if (!name || !persona) { setupError.textContent = "Agent Name and Role are required."; return; }

    createAgentBtn.disabled = true;
    createAgentBtn.textContent = "Creating…";

    try {
        const config = {
            name, persona,
            company: document.getElementById("agentCompany").value.trim(),
            location: document.getElementById("agentLocation").value.trim(),
            offer: document.getElementById("agentOffer").value.trim(),
            custom_prompt: document.getElementById("agentCustomPrompt").value.trim(),
        };
        const res = await fetch("/configure", { 
            method: "POST", 
            headers: { ...API_HEADERS, "Content-Type": "application/json" }, 
            body: JSON.stringify(config) 
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();

        for (const f of pendingFiles) await uploadFile(f, false);
        enterMainApp(data.agent);
    } catch (err) {
        setupError.textContent = `Error: ${err.message}`;
        createAgentBtn.disabled = false;
        createAgentBtn.textContent = "Create Agent →";
    }
}

function enterMainApp(agent, mode = 'call') {
    headerAgentName.textContent = agent.name || "Agent";
    setupScreen.style.animation = "fade-out 0.35s ease forwards";
    setTimeout(() => {
        setupScreen.classList.add("hidden");
        mainApp.classList.remove("hidden");
        initWebSocket(); // Changed from connectWS()
        refreshSources();
        loadTwilioStatus();
        
        // Handle mode preference
        if (mode === 'chat') {
            deactivateMic();
            micHint.innerHTML = `<span style="color:var(--green)">⚡ Savings Mode: Chatting Only</span>`;
            // Assuming chatInput is defined globally or accessible
            // chatInput.placeholder = "Type your message here...";
            // chatInput.focus();
        } else {
            micHint.innerHTML = `Click the mic and start speaking.`;
        }
    }, 350);
}

reconfigBtn.addEventListener("click", async () => {
    if (ws) { ws.close(); ws = null; }
    deactivateMic();
    clearAudioQueue();
    mainApp.classList.add("hidden");
    setupScreen.classList.remove("hidden");
    setupScreen.style.animation = "fade-in 0.35s ease";
    createAgentBtn.disabled = false;
    createAgentBtn.textContent = "Update Agent →";
    await loadSavedAgents();
});

// ═══════════════════════════════════════════════════════════════
// WEBSOCKET
// ═══════════════════════════════════════════════════════════════

function initWebSocket() {
    if (ws) ws.close();
    ws = new WebSocket(`${WS_URL}?agent_id=${activeAgentId}&user_id=${clientId}`);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => setStatus("idle", "Ready");
    ws.onmessage = e => {
        if (e.data instanceof ArrayBuffer) { enqueueAudio(new Int16Array(e.data)); return; }
        handleMessage(JSON.parse(e.data));
    };
    ws.onclose = () => {
        if (!mainApp.classList.contains("hidden")) {
            setStatus("connecting", "Reconnecting…");
            setTimeout(connectWS, 2000);
        }
    };
    ws.onerror = () => ws.close();
}

function send(obj) { if (ws?.readyState === 1) ws.send(JSON.stringify(obj)); }
function sendBin(ab) { if (ws?.readyState === 1) ws.send(ab); }

function handleMessage(msg) {
    switch (msg.type) {
        case "status":
            // Only update visible status text; don't clobber appState managed by frontend
            if (msg.status === "transcribing" || msg.status === "thinking" || msg.status === "processing") {
                appState = "processing";
                micBtn.classList.remove("recording");
            }
            if (msg.status === "idle" && !isPlaying && appState !== "recording") {
                appState = "idle";
                bargeHint.classList.add("hidden");
                if (micActive) setStatus("idle", "Listening — speak to start…");
                else setStatus("idle", msg.message);
                micLabel.textContent = micActive ? "Always Listening" : "Click to Activate";
                return;
            }
            setStatus(msg.status, msg.message);
            break;
        case "transcript":
            addBubble("user", msg.text, msg.lang);
            conversationLog.push({ role: "user", text: msg.text, lang: msg.lang, time: timestamp() });
            break;
        case "response":
            addBubble("agent", msg.text);
            conversationLog.push({ role: "agent", text: msg.text, time: timestamp() });
            break;
        case "cost": updateCost(msg); break;
        case "barge_in": clearAudioQueue(); break;
        case "error": setStatus("idle", `⚠ ${msg.message}`); break;
    }
}

// ═══════════════════════════════════════════════════════════════
// STATUS + CONVERSATION
// ═══════════════════════════════════════════════════════════════

function setStatus(status, message) {
    statusDot.className = `status-dot ${status}`;
    statusText.textContent = message || status;
    const hints = {
        idle: "Click the mic and start speaking.",
        recording: "Listening… pause 1.5s to send.",
        transcribing: "Transcribing your speech…",
        thinking: "Thinking…", speaking: "Speaking…", processing: "Processing…",
    };
    micHint.textContent = hints[status] || "";
    micBtn.classList.toggle("recording", status === "recording");
    micLabel.textContent = status === "recording" ? "Listening…" : "Click to Talk";
}

function addBubble(role, text, lang) {
    document.getElementById("convPlaceholder")?.remove();
    const wrap = document.createElement("div"); wrap.className = `bubble ${role}`;
    const label = document.createElement("div"); label.className = "bubble-label";
    label.textContent = role === "user"
        ? (lang ? `You · ${lang}` : "You")
        : headerAgentName.textContent;
    const body = document.createElement("div"); body.className = "bubble-body";
    body.textContent = text;
    wrap.append(label, body);
    conversation.appendChild(wrap);
    wrap.scrollIntoView({ behavior: "smooth", block: "end" });
}

function updateCost(c) {
    costSttProvider.textContent = `${c.stt_provider.toUpperCase()} · ${c.detected_lang || ""}`;
    costStt.textContent = `$${c.stt_cost.toFixed(5)}`;
    costLlmTokens.textContent = `${c.llm_tokens.prompt}p + ${c.llm_tokens.completion}c`;
    costLlm.textContent = `$${c.llm_cost.toFixed(5)}`;
    costTtsChars.textContent = `${c.tts_provider || "TTS"} · ${c.tts_chars} chars`;
    costTts.textContent = `$${c.tts_cost.toFixed(5)}`;
    costTurnTotal.textContent = `$${c.turn_total.toFixed(5)}`;
    costSessionTotal.textContent = `$${c.session_total.toFixed(5)}`;
}

// ═══════════════════════════════════════════════════════════════
// CHAT / MIC / RECORDING
// ═══════════════════════════════════════════════════════════════

const chatInput = document.getElementById("chatInput");
const chatSendBtn = document.getElementById("chatSendBtn");

function sendChatMessage() {
    const text = chatInput.value.trim();
    if (!text) return;
    
    send({ command: "chat_message", text: text });
    chatInput.value = "";
    
    // Stop any currently playing audio immediately
    clearAudioQueue();
    if (source) {
        source.stop();
        isPlaying = false;
    }
}

chatSendBtn.addEventListener("click", sendChatMessage);
chatInput.addEventListener("keypress", (e) => {
    if (e.key === "Enter") sendChatMessage();
});

micBtn.addEventListener("click", async () => {
    if (!micActive) await activateMic();
    else deactivateMic();
});

resetBtn.addEventListener("click", () => {
    send({ command: "reset" });
    clearAudioQueue();
    appState = micActive ? "idle" : "idle";
    conversation.innerHTML = `<div class="conv-placeholder" id="convPlaceholder"><span>Your conversation will appear here</span></div>`;
    conversationLog = [];
    if (micActive) setStatus("idle", "Listening — speak to start…");
});

downloadBtn.addEventListener("click", downloadConversation);

// ── Always-on mic activation ───────────────────────────────────────────────

async function activateMic() {
    try {
        micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
        alert("Microphone access denied.");
        return;
    }
    sharedCtx = new AudioContext({ sampleRate: SAMPLE_RATE });
    await sharedCtx.resume();
    micActive = true;
    micBtn.classList.add("active");
    micLabel.textContent = "Always Listening";
    startVAD();
}

function deactivateMic() {
    micActive = false;
    appState = "idle";
    clearTimeout(silenceTimer); silenceTimer = null;
    vadProcessor?.disconnect();
    analyserNode?.disconnect();
    micStream?.getTracks().forEach(t => t.stop());
    // Don't close sharedCtx — still needed for any remaining playback
    vadProcessor = analyserNode = micStream = null;
    cancelAnimationFrame(animFrame); clearCanvas();
    micBtn.classList.remove("active", "recording");
    micLabel.textContent = "Click to Activate";
    setStatus("idle", "Microphone deactivated");
}

// ── Unified VAD loop (recording + barge-in detection) ─────────────────────

function startVAD() {
    const src = sharedCtx.createMediaStreamSource(micStream);
    analyserNode = sharedCtx.createAnalyser();
    analyserNode.fftSize = 512;
    src.connect(analyserNode);

    vadProcessor = sharedCtx.createScriptProcessor(2048, 1, 1);
    src.connect(vadProcessor);
    vadProcessor.connect(sharedCtx.destination);

    vadProcessor.onaudioprocess = e => {
        if (!micActive) return;
        const f32 = e.inputBuffer.getChannelData(0);
        const rms = Math.sqrt(f32.reduce((s, v) => s + v * v, 0) / f32.length);

        if (appState === "speaking") {
            // Instant barge-in: user spoke while agent is talking
            if (rms > BARGE_RMS) triggerBargeIn();
            return;
        }

        if (appState === "recording") {
            sendBin(f32ToI16(f32).buffer);
            if (rms < SILENCE_RMS) {
                if (!silenceTimer) {
                    silenceTimer = setTimeout(() => {
                        if (appState === "recording") stopRecordingAuto();
                    }, SILENCE_TTL);
                }
            } else {
                clearTimeout(silenceTimer); silenceTimer = null;
            }
            return;
        }

        // appState === 'idle' — detect voice to auto-start
        if (rms > SILENCE_RMS * 1.5) startRecordingAuto();
    };

    drawVisualizer();
    setStatus("idle", "Listening — speak to start…");
}

function startRecordingAuto() {
    if (appState !== "idle") return;
    appState = "recording";
    send({ command: "start_recording" });
    micBtn.classList.add("recording");
    micLabel.textContent = "Recording…";
    setStatus("recording", "Listening…");
}

function stopRecordingAuto() {
    if (appState !== "recording") return;
    clearTimeout(silenceTimer); silenceTimer = null;
    appState = "processing";
    micBtn.classList.remove("recording");
    micLabel.textContent = "Processing…";
    setStatus("processing", "Processing…");
    send({ command: "stop_recording" });
}

// ═══════════════════════════════════════════════════════════════
// BARGE-IN
// ═══════════════════════════════════════════════════════════════

function triggerBargeIn() {
    // Stop current audio immediately — no waiting for LLM/TTS
    stopCurrentAudio();
    audioQueue = [];
    isPlaying = false;
    appState = "recording";
    bargeHint.classList.add("hidden");
    send({ command: "barge_in" });
    send({ command: "start_recording" });
    micBtn.classList.add("recording");
    micLabel.textContent = "Recording…";
    setStatus("recording", "Listening…");
}

// ═══════════════════════════════════════════════════════════════
// AUDIO PLAYBACK
// ═══════════════════════════════════════════════════════════════

function f32ToI16(f32) {
    const i16 = new Int16Array(f32.length);
    for (let i = 0; i < f32.length; i++) { const c = Math.max(-1, Math.min(1, f32[i])); i16[i] = c < 0 ? c * 0x8000 : c * 0x7FFF; }
    return i16;
}

function enqueueAudio(i16) {
    audioQueue.push(i16);
    appState = "speaking";
    bargeHint.classList.remove("hidden");
    micLabel.textContent = "Agent Speaking";
    if (!isPlaying) drainQueue();
}

function stopCurrentAudio() {
    try { currentSourceNode?.stop(); } catch { }
    currentSourceNode = null;
}

function clearAudioQueue() {
    stopCurrentAudio();
    audioQueue = [];
    isPlaying = false;
    bargeHint.classList.add("hidden");
}

function drainQueue() {
    if (!audioQueue.length) {
        isPlaying = false;
        currentSourceNode = null;
        // Agent finished speaking — return to listening
        if (appState === "speaking") {
            appState = "idle";
            bargeHint.classList.add("hidden");
            micLabel.textContent = micActive ? "Always Listening" : "Click to Activate";
            if (micActive) setStatus("idle", "Listening — speak to start…");
        }
        return;
    }

    // Ensure we have a live AudioContext for playback
    if (!sharedCtx || sharedCtx.state === "closed") {
        // Fallback: create a one-off context if sharedCtx is unavailable
        sharedCtx = new AudioContext({ sampleRate: SAMPLE_RATE });
    }
    if (sharedCtx.state === "suspended") sharedCtx.resume();

    isPlaying = true;
    const i16 = audioQueue.shift();
    const buf = sharedCtx.createBuffer(1, i16.length, SAMPLE_RATE);
    const ch = buf.getChannelData(0);
    for (let k = 0; k < i16.length; k++) ch[k] = i16[k] / 32768;
    currentSourceNode = sharedCtx.createBufferSource();
    currentSourceNode.buffer = buf;
    currentSourceNode.connect(sharedCtx.destination);
    currentSourceNode.start();
    currentSourceNode.onended = () => { currentSourceNode = null; drainQueue(); };
}

// ═══════════════════════════════════════════════════════════════
// VISUALIZER
// ═══════════════════════════════════════════════════════════════

function drawVisualizer() {
    if (!analyserNode) return;
    const W = canvas.width, H = canvas.height, cx = W / 2, cy = H / 2, r = 80;
    const data = new Uint8Array(analyserNode.frequencyBinCount);
    function draw() {
        animFrame = requestAnimationFrame(draw);
        if (!analyserNode) { ctx2d.clearRect(0, 0, W, H); return; }
        analyserNode.getByteFrequencyData(data);
        ctx2d.clearRect(0, 0, W, H);
        for (let i = 0; i < 64; i++) {
            const angle = (i / 64) * Math.PI * 2 - Math.PI / 2;
            const v = data[Math.floor((i / 64) * data.length)] / 255;
            const len = 8 + v * 42;
            const x1 = cx + Math.cos(angle) * r, y1 = cy + Math.sin(angle) * r;
            const x2 = cx + Math.cos(angle) * (r + len), y2 = cy + Math.sin(angle) * (r + len);
            const g = ctx2d.createLinearGradient(x1, y1, x2, y2);
            g.addColorStop(0, "rgba(124,106,255,0.7)"); g.addColorStop(1, "rgba(167,139,250,0)");
            ctx2d.beginPath(); ctx2d.strokeStyle = g; ctx2d.lineWidth = 2.5;
            ctx2d.moveTo(x1, y1); ctx2d.lineTo(x2, y2); ctx2d.stroke();
        }
        const avg = data.slice(0, 16).reduce((a, b) => a + b, 0) / 16 / 255;
        ctx2d.beginPath(); ctx2d.arc(cx, cy, r - 1 + avg * 6, 0, Math.PI * 2);
        ctx2d.strokeStyle = `rgba(124,106,255,${0.2 + avg * 0.5})`; ctx2d.lineWidth = 1.5; ctx2d.stroke();
    }
    draw();
}
function clearCanvas() { ctx2d.clearRect(0, 0, canvas.width, canvas.height); }

// ═══════════════════════════════════════════════════════════════
// KNOWLEDGE PANEL
// ═══════════════════════════════════════════════════════════════

mainDropZone.addEventListener("dragover", e => { e.preventDefault(); mainDropZone.classList.add("drag-over"); });
mainDropZone.addEventListener("dragleave", () => mainDropZone.classList.remove("drag-over"));
mainDropZone.addEventListener("drop", async e => {
    e.preventDefault(); mainDropZone.classList.remove("drag-over");
    for (const f of e.dataTransfer.files) await uploadFile(f);
});
mainFileInput.addEventListener("change", async () => {
    for (const f of mainFileInput.files) await uploadFile(f);
    mainFileInput.value = "";
});

async function uploadFile(file, toast = true) {
    const fd = new FormData(); fd.append("file", file);
    try {
        const res = await fetch("/upload", { 
            method: "POST", 
            headers: { "X-User-ID": clientId }, // FormData doesn't like Content-Type header manually set
            body: fd 
        });
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || JSON.stringify(d));
        if (toast) showToast(`✓ ${file.name} — ${d.chunks_added} chunks`);
        renderSourceList(d.all_sources);
    } catch (err) { if (toast) showToast(`✗ ${err.message}`, true); }
}

async function deleteSource(name) {
    const res = await fetch(`/source/${encodeURIComponent(name)}`, { 
        method: "DELETE",
        headers: API_HEADERS
    });
    const d = await res.json();
    showToast(`🗑 "${name}" removed`);
    renderSourceList(d.all_sources);
}

async function refreshSources() {
    const d = await fetch("/agent-status", { headers: API_HEADERS }).then(r => r.json());
    renderSourceList(d.rag_sources || []);
}

function renderSourceList(sources) {
    if (!sources.length) { sourceList.innerHTML = `<div class="source-empty">No documents indexed yet</div>`; return; }
    sourceList.innerHTML = sources.map(s => `
    <div class="source-item">
      <span class="source-name" title="${s}">📄 ${s}</span>
      <button class="source-del" onclick="deleteSource('${s.replace(/'/g, "\\'")}')">🗑</button>
    </div>`).join("");
}

function showToast(msg, err = false) {
    uploadToast.textContent = msg;
    uploadToast.className = `upload-toast${err ? " error" : ""}`;
    uploadToast.classList.remove("hidden");
    setTimeout(() => uploadToast.classList.add("hidden"), 4000);
}

// ═══════════════════════════════════════════════════════════════
// TWILIO PHONE PANEL
// ═══════════════════════════════════════════════════════════════

async function loadTwilioStatus() {
    const badge   = document.getElementById("twilioBadge");
    const phone   = document.getElementById("twilioPhone");
    const webhook = document.getElementById("twilioWebhook");
    try {
        const d = await fetch("/twilio/status", { headers: API_HEADERS }).then(r => r.json());
        if (d.twilio_configured) {
            badge.textContent = "✓ Connected";
            badge.className   = "twilio-badge connected";
        } else {
            badge.textContent = "⚠ Not configured";
            badge.className   = "twilio-badge disconnected";
        }
        phone.textContent   = d.phone_number || "—";
        webhook.textContent = d.webhook_url  || "";
        webhook.title       = `Webhook: ${d.webhook_url || ""}`;
    } catch {
        badge.textContent = "✗ Unreachable";
        badge.className   = "twilio-badge disconnected";
    }
}

async function dialNumber() {
    const ccInput = document.getElementById("dialCountryCode");
    const input   = document.getElementById("dialInput");
    const btn     = document.getElementById("dialBtn");
    const result  = document.getElementById("dialResult");
    
    let toStr = input.value.trim();
    if (!toStr) { input.focus(); return; }
    
    // Auto-strip leading 0 or + from the local number if they typed it
    if (toStr.startsWith("+")) toStr = toStr.substring(1);
    // Combine with country code
    const to = ccInput.value + toStr;

    btn.disabled = true;
    btn.textContent = "Calling…";
    result.className = "dial-result hidden";

    try {
        const res = await fetch("/twilio/call", {
            method:  "POST",
            headers: { ...API_HEADERS, "Content-Type": "application/json" },
            body:    JSON.stringify({ to }),
        });
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || JSON.stringify(d));
        result.textContent = `✓ Calling ${to}… SID: ${d.call_sid}`;
        result.className   = "dial-result success";
        input.value        = "";
    } catch (err) {
        result.textContent = `✗ ${err.message}`;
        result.className   = "dial-result error";
    } finally {
        btn.disabled = false;
        btn.textContent = "Call";
    }
}

// ═══════════════════════════════════════════════════════════════
// CONVERSATION DOWNLOAD
// ═══════════════════════════════════════════════════════════════

function timestamp() { return new Date().toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" }); }

function downloadConversation() {
    if (!conversationLog.length) { alert("No conversation to download yet."); return; }
    const agentName = headerAgentName.textContent;
    const lines = [
        `Voice Agent V2 — Conversation Export`,
        `Agent: ${agentName}`,
        `Date: ${new Date().toLocaleString("en-IN")}`,
        `${"─".repeat(50)}`,
        "",
        ...conversationLog.map(m => {
            const who = m.role === "user"
                ? `You${m.lang ? ` (${m.lang})` : ""}  [${m.time}]`
                : `${agentName}  [${m.time}]`;
            return `${who}\n${m.text}\n`;
        }),
        `${"─".repeat(50)}`,
        `Exported at ${new Date().toISOString()}`,
    ];
    const blob = new Blob([lines.join("\n")], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `conversation-${agentName.toLowerCase().replace(/\s+/g, "-")}-${Date.now()}.txt`;
    a.click();
    URL.revokeObjectURL(url);
}

// ═══════════════════════════════════════════════════════════════
// BOOT
// ═══════════════════════════════════════════════════════════════

(async () => {
    await loadSavedAgents();
    try {
        const d = await fetch("/agent-status").then(r => r.json());
        if (d.configured) {
            // Pre-fill form for reconfigure
            document.getElementById("agentName").value = d.name || "";
            document.getElementById("agentPersona").value = d.persona || "";
            document.getElementById("agentCompany").value = d.company || "";
            document.getElementById("agentLocation").value = d.location || "";
            document.getElementById("agentOffer").value = d.offer || "";
            // Skip setup → go to main app
            enterMainApp(d);
            refreshSources();
        }
    } catch { }
})();
