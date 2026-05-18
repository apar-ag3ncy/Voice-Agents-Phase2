let currentTab = 'clients';
let currentChatUserId = null;
const API_HEADERS = { 'X-User-ID': 'admin', 'Content-Type': 'application/json' };

async function init() {
    loadClients();
}

function showTab(tab) {
    document.querySelectorAll('.tab-content').forEach(t => t.classList.add('hidden'));
    document.getElementById(`tab-${tab}`).classList.remove('hidden');
    document.querySelectorAll('.nav-item').forEach(i => i.classList.remove('active'));
    event.target.classList.add('active');
    currentTab = tab;
    if (tab === 'chats') loadChatList();
}

// ─── CLIENTS ─────────────────────────────────────────────────────────────────
async function loadClients() {
    const res = await fetch('/admin/users', { headers: API_HEADERS });
    const users = await res.json();
    const tbody = document.getElementById('clientTableBody');
    tbody.innerHTML = users.map(u => `
        <tr>
            <td><code>${u.id}</code></td>
            <td>${u.username} ${u.is_admin ? '👑' : ''}</td>
            <td><span class="badge badge-${u.package}">${u.package}</span></td>
            <td>${u.is_admin ? '∞' : 'Loading...'}</td>
            <td>
                <button class="btn-action btn-sm" onclick="viewAgents('${u.id}')">View Agents</button>
                <button class="btn-action btn-sm btn-call" onclick="createNewAgent('${u.id}')">+ New Agent</button>
            </td>
        </tr>
    `).join('');
}

function openNewClientModal() {
    document.getElementById('modalOverlay').classList.remove('hidden');
}

function closeModal() {
    document.getElementById('modalOverlay').classList.add('hidden');
}

async function saveClient() {
    const id = document.getElementById('newUserId').value;
    const username = document.getElementById('newUserName').value;
    const package = document.getElementById('newUserPackage').value;
    
    const res = await fetch('/admin/users', {
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify({ id, username, package })
    });
    if (res.ok) {
        closeModal();
        loadClients();
    } else {
        const err = await res.json();
        alert(err.detail);
    }
}

// ─── CHATS ───────────────────────────────────────────────────────────────────
async function loadChatList() {
    const res = await fetch('/admin/chats', { headers: API_HEADERS });
    const chats = await res.json();
    const list = document.getElementById('chatList');
    list.innerHTML = chats.map(c => `
        <div class="chat-user ${currentChatUserId === c.user_id ? 'active' : ''}" onclick="selectChat('${c.user_id}')">
            <div style="font-weight:700;">${c.username}</div>
            <div style="font-size:12px; color:var(--muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
                ${c.last_msg ? c.last_msg.text : 'No messages'}
            </div>
        </div>
    `).join('');
}

async function selectChat(userId) {
    currentChatUserId = userId;
    document.getElementById('chatHeader').textContent = `Chatting with ${userId}`;
    loadChatList(); // refresh active state
    const res = await fetch(`/chats`, { headers: { 'X-User-ID': userId } }); // Hack to get client chat
    const msgs = await res.json();
    const box = document.getElementById('chatMsgs');
    box.innerHTML = msgs.map(m => `
        <div class="msg ${m.is_admin ? 'msg-admin' : 'msg-client'}">
            ${m.text}
            <div style="font-size:9px; opacity:0.5; margin-top:4px;">${m.timestamp.substring(11,16)}</div>
        </div>
    `).join('');
    box.scrollTop = box.scrollHeight;
}

async function sendAdminMessage() {
    if (!currentChatUserId) return;
    const input = document.getElementById('adminChatInput');
    const text = input.value.trim();
    if (!text) return;

    const res = await fetch('/chats', {
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify({ text, user_id: currentChatUserId }) 
    });
    if (res.ok) {
        input.value = '';
        selectChat(currentChatUserId);
    }
}

// ─── AGENTS ──────────────────────────────────────────────────────────────────
async function viewAgents(userId) {
    const res = await fetch('/agents', { headers: { 'X-User-ID': userId } });
    const agents = await res.json();
    const list = document.getElementById('agentListContent');
    
    if (agents.length === 0) {
        list.innerHTML = `<p style="color:var(--muted)">This user has no agents.</p>`;
    } else {
        list.innerHTML = agents.map(a => `
            <div class="card" style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; padding:1rem;">
                <div>
                    <div style="font-weight:700;">${a.name}</div>
                    <div style="font-size:12px; color:var(--muted);">${a.persona}</div>
                </div>
                <div>
                    <button class="btn-action btn-sm" onclick="openEditAgent('${a.id}')">Edit</button>
                    <button class="btn-action btn-sm btn-delete" onclick="deleteAgent('${a.id}', '${userId}')">Delete</button>
                </div>
            </div>
        `).join('');
    }
    document.getElementById('agentListOverlay').classList.remove('hidden');
}

function closeAgentList() { document.getElementById('agentListOverlay').classList.add('hidden'); }

function createNewAgent(userId) {
    document.getElementById('editAgentId').value = "";
    document.getElementById('editAgentUserId').value = userId;
    document.getElementById('editAgentName').value = "";
    document.getElementById('editAgentPersona').value = "";
    document.getElementById('editAgentVoice').value = "";
    document.getElementById('editAgentVoiceHi').value = "";
    document.getElementById('editAgentPrompt').value = "";
    document.getElementById('agentModalTitle').textContent = `New Agent for ${userId}`;
    document.getElementById('agentModalOverlay').classList.remove('hidden');
}

async function openEditAgent(agentId) {
    const res = await fetch(`/agents/${agentId}`, { headers: API_HEADERS });
    const a = await res.json();
    
    document.getElementById('editAgentId').value = a.id;
    document.getElementById('editAgentUserId').value = a.user_id;
    document.getElementById('editAgentName').value = a.name;
    document.getElementById('editAgentPersona').value = a.persona;
    document.getElementById('editAgentVoice').value = a.voice_id || "";
    document.getElementById('editAgentVoiceHi').value = a.hindi_voice_id || "";
    document.getElementById('editAgentPrompt').value = a.custom_prompt || "";
    document.getElementById('agentModalTitle').textContent = `Edit Agent: ${a.name}`;
    
    document.getElementById('agentModalOverlay').classList.remove('hidden');
}

function closeAgentModal() { document.getElementById('agentModalOverlay').classList.add('hidden'); }

async function saveAgent() {
    const config = {
        id:            document.getElementById('editAgentId').value,
        user_id:       document.getElementById('editAgentUserId').value,
        name:          document.getElementById('editAgentName').value,
        persona:       document.getElementById('editAgentPersona').value,
        voice_id:      document.getElementById('editAgentVoice').value,
        hindi_voice_id: document.getElementById('editAgentVoiceHi').value,
        custom_prompt: document.getElementById('editAgentPrompt').value,
    };
    
    const res = await fetch('/configure', {
        method: 'POST',
        headers: API_HEADERS,
        body: JSON.stringify(config)
    });
    
    if (res.ok) {
        closeAgentModal();
        viewAgents(config.user_id);
    } else {
        const err = await res.json();
        alert(err.detail);
    }
}

async function deleteAgent(id, userId) {
    if (!confirm("Are you sure?")) return;
    await fetch(`/agents/${id}`, { method: 'DELETE', headers: API_HEADERS });
    viewAgents(userId);
}


init();
